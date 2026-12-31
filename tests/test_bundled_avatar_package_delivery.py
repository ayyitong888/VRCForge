from __future__ import annotations

from backend.host.settings import configure_paths
import json
import importlib.util
import os
import shutil
import zipfile
from dataclasses import replace
from functools import partial
from pathlib import Path

import pytest

import bundled_skill_delivery as delivery
from backend.skills.catalog import PROJECTED_SKILL_STATE_NAME, parse_skill_markdown, runtime_skill_package_audit_context
from backend.external.config import AgentGatewayConfig
from external_installed_skill_registry import ExternalInstalledSkillRegistryService
from skill_packages import SkillPackageService


ROOT = Path(__file__).resolve().parents[1]
SOURCES = [*sorted(path for path in (ROOT / "artifacts/skills").glob("vrcforge-avatar-*") if path.is_dir()),
           ROOT / "examples/skill-packages/vrcforge-avatar-head-transplant",
           ROOT / "examples/skill-packages/vrcforge-avatar-part-transplant"]


@pytest.fixture
def profile(tmp_path, monkeypatch):
    from backend.host import composition as app

    gateway = app.AGENT_GATEWAY
    previous = gateway.external_config.path, gateway.audit_dir
    configure_paths(gateway, tmp_path / "config/agent_gateway.json", tmp_path / "audit")
    gateway.external_config.save_config(AgentGatewayConfig(enabled=True))
    service = SkillPackageService(tmp_path / "skill-packages", vrcforge_version="1.10.3")
    ports = app.SKILL_PACKAGES.projection._ports
    monkeypatch.setattr(app.SKILL_PACKAGES.projection, "_ports", replace(ports, installed_package_candidates=service.projection_candidates))
    resources = tmp_path / "application-resources"
    resources.mkdir()
    monkeypatch.setattr(delivery, "bundled_packages_dir", lambda: resources)
    try:
        yield app, gateway, service, resources
    finally:
        configure_paths(gateway, *previous)


def publish(service, resources, sources, key=None):
    rows = []
    for source in sources:
        manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
        filename = manifest["id"] + "-" + manifest["version"] + ".vsk"
        if key:
            service.export_release(source, resources / filename, key.private_key_pem)
        else:
            service.export_dev(source, resources / filename)
        rows.append({"id": manifest["id"], "version": manifest["version"], "file": filename})
    (resources / "index.json").write_text(json.dumps({"packages": rows}), encoding="utf-8")
    return rows


def deliver(app, gateway, service):
    with app.SKILL_PACKAGE_WRITE_LOCK, gateway.skills.write_lock:
        return delivery.deliver_bundled_packages(service, app.SKILL_PACKAGES.projection)


def test_ten_real_packages_start_disabled_and_share_internal_external_activation(profile):
    app, gateway, service, resources = profile
    assert len(SOURCES) == 10
    rows = publish(service, resources, SOURCES)
    assert all(
        service.inspect_package(resources / row["file"]).manifest.get("author_display_name") == "ayyitong888"
        for row in rows
    )
    assert_ten_package_activation(app, gateway, service, rows)


@pytest.fixture
def avatar_builder():
    path = ROOT / "packaging" / "build_avatar_skill_bundles.py"
    spec = importlib.util.spec_from_file_location("avatar_skill_builder", path)
    assert spec and spec.loader
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    return builder


def test_builder_projects_shared_rules_and_external_read_can_load_them(profile, tmp_path, avatar_builder, monkeypatch):
    app, gateway, service, resources = profile
    builder = avatar_builder
    key = service.generate_signing_keypair()
    key_path = tmp_path / "test-signer.pem"
    key_path.write_bytes(key.private_key_pem)
    index = builder.build(resources, key_path, "1.12.0")
    assert len(index["packages"]) == 10
    assert all(row["version"] for row in index["packages"])

    result = deliver(app, gateway, service)
    assert all(item["status"] == "imported" for item in result), result
    external = ExternalInstalledSkillRegistryService(gateway.skills)
    common_rules = (ROOT / "artifacts/skills/_shared/common-avatar-rules.md").read_text(encoding="utf-8")
    for row in index["packages"]:
        skill_name = next(item["name"] for item in external.list_installed_skills({"includeDisabled": True})["skills"]
                          if item.get("packageId") == row["id"])
        app.SKILL_PACKAGES.controller.set_enabled({"id": row["id"], "enabled": True})
        listed = external.read_installed_skill({"name": skill_name})
        if row["id"] == "community.vrcforge-avatar-slime":
            assert "references/common-avatar-rules.md" not in listed["supportFiles"]
        else:
            assert "references/common-avatar-rules.md" in listed["supportFiles"]
            shared = external.read_installed_skill({"name": skill_name, "file": "references/common-avatar-rules.md"})
            assert shared["content"].replace("\r\n", "\n") == common_rules

    executor = gateway.runtime_skills
    invoke = executor._ports.invoke_tool
    dispatched = []

    def observe_entrypoint(tool, *args):
        if tool.name == "vrcforge_read_installed_skill":
            return invoke(tool, *args)
        dispatched.append(tool.name)
        return {"ok": True, "avatars": []}

    monkeypatch.setattr(executor, "_ports", replace(executor._ports, invoke_tool=observe_entrypoint))
    wardrobe = "vrcforge-avatar-wardrobe"
    read = executor.execute("vrcforge_read_installed_skill", {"name": wardrobe}, "test")
    assert read["status"] == "executed" and "allowedTools" not in read["result"]
    assert "vrcforge_add_outfit" in read["result"]["recommendedTools"]
    assert read["result"]["instructions"] == parse_skill_markdown(ROOT / "artifacts/skills" / wardrobe / "SKILL.md")["body"]
    active = executor.execute("vrcforge-avatar-head-transplant", {"activate": True}, "test")
    assert active["status"] == "loaded" and active["result"]["recommendedTools"]
    assert dispatched == []
    direct = executor.execute(wardrobe, {}, "test")
    assert direct["status"] == "executed"
    assert dispatched == [direct["entrypointTool"]] == ["vrcforge_list_avatars"]


COMMON_SUPPORT = "references/common-avatar-rules.md"


@pytest.mark.parametrize(("header", "expected"), [
    ("support-files:\n  - a\n  - a\n  - b\n", [COMMON_SUPPORT, "a", "a", "b"]),
    ("support-files: [a, b]\n", [COMMON_SUPPORT, "a", "b"]),
    ("support_files: ['a']\n", [COMMON_SUPPORT, "a"]),
    ("supportFiles: []\n", [COMMON_SUPPORT]),
    (f"support-files: [{COMMON_SUPPORT}]\nsupportFiles: [a]\n", [COMMON_SUPPORT, "a"]),
    ("", [COMMON_SUPPORT]),   # Header with no support field.
    (None, [COMMON_SUPPORT]), # No frontmatter.
    (f"supportFiles: [{COMMON_SUPPORT}]\n", [COMMON_SUPPORT]),
])
def test_builder_adds_support_using_effective_frontmatter(tmp_path, avatar_builder, header, expected):
    body = "\r\nMarkdown body.\r\n```yaml\r\n---\r\n```\r\n"
    source = body
    metadata = "name: example\r\ncustom-key: keep-me\r\n# keep this comment\r\n"
    if header is not None:
        source = "---\r\n" + metadata + header.replace("\n", "\r\n") + "---\r\n" + body
    updated = avatar_builder.add_support_file(source, COMMON_SUPPORT)
    skill = tmp_path / "SKILL.md"
    skill.write_bytes(updated.encode("utf-8"))
    parsed = parse_skill_markdown(skill)
    assert parsed["supportFiles"] == expected
    assert updated.endswith(body)
    if header is not None:
        assert metadata in updated and parsed["customKey"] == "keep-me"
    if header == f"supportFiles: [{COMMON_SUPPORT}]\n":
        assert updated == source
    assert avatar_builder.add_support_file(updated, COMMON_SUPPORT) == updated


def test_builder_stages_inline_support_metadata_with_common_file_and_manifest(tmp_path, avatar_builder):
    builder = avatar_builder
    staged_root = tmp_path / "repo"
    source = staged_root / "source"
    shutil.copytree(ROOT / "artifacts/skills/vrcforge-avatar-audit", source)
    skill_path = source / "SKILL.md"
    skill_text = skill_path.read_text(encoding="utf-8")
    skill_text = skill_text.replace(
        "support-files:\n  - references/workflow.md\n",
        "support_files: [references/workflow.md]\n",
    )
    skill_path.write_text(skill_text, encoding="utf-8", newline="")
    common_rules = staged_root / "shared/common-avatar-rules.md"
    common_rules.parent.mkdir(parents=True)
    common_rules.write_text("shared rules\n", encoding="utf-8")

    builder.ROOT = staged_root
    builder.SOURCES = ("source",)
    builder.COMMON_RULES = common_rules
    builder.COMMON_RULES_SOURCES = frozenset({"source"})
    output = tmp_path / "packages"
    service = SkillPackageService(tmp_path / "package-store", vrcforge_version="1.12.0")
    key_path = tmp_path / "signer.pem"
    key_path.write_bytes(service.generate_signing_keypair().private_key_pem)
    index = builder.build(output, key_path, "1.12.0")

    package_path = output / index["packages"][0]["file"]
    with zipfile.ZipFile(package_path) as package:
        manifest = json.loads(package.read("manifest.json"))
        assert manifest["entrypoints"]["common_rules"] == "references/common-avatar-rules.md"
        assert package.read("references/common-avatar-rules.md").replace(b"\r\n", b"\n") == b"shared rules\n"
        packaged_skill = package.read(manifest["entrypoints"]["skill"]).decode("utf-8")
    skill_copy = tmp_path / "packaged-SKILL.md"
    skill_copy.write_text(packaged_skill, encoding="utf-8", newline="")
    assert parse_skill_markdown(skill_copy)["supportFiles"] == [
        COMMON_SUPPORT, "references/workflow.md",
    ]


def test_final_signed_release_packages_activate_in_fresh_profile(profile):
    source_value = os.environ.get("VRCFORGE_TEST_SKILL_BUNDLE")
    if not source_value:
        pytest.skip("Set VRCFORGE_TEST_SKILL_BUNDLE to replay the actual release packages.")
    source = Path(source_value)
    app, gateway, service, resources = profile
    rows = json.loads((source / "index.json").read_text(encoding="utf-8"))["packages"]
    assert len(rows) == 10
    shutil.copyfile(source / "index.json", resources / "index.json")
    for row in rows:
        shutil.copyfile(source / row["file"], resources / row["file"])
    assert_ten_package_activation(app, gateway, service, rows)
    registry = service.load_registry()
    assert sum(item["signature_status"] == "signed" for item in registry["skills"].values()) == 10
    assert registry["skills"]["community.vrcforge-avatar-slime"]["signature_status"] == "signed"
    assert not registry["governance"]["trusted_signers"]
    assert not registry["governance"]["official_signers"]


def assert_ten_package_activation(app, gateway, service, rows):
    result = deliver(app, gateway, service)
    assert all(item["status"] == "imported" and not item["enabled"] for item in result), result
    assert len(service.load_registry()["skills"]) == 10
    assert all(not item["enabled"] for item in service.load_registry()["skills"].values())
    external = ExternalInstalledSkillRegistryService(gateway.skills)
    listed = external.list_installed_skills({"includeDisabled": True})["skills"]
    for row in rows:
        skill = next(item for item in listed if item.get("packageId") == row["id"])
        assert not skill["enabled"] and skill["source"] == "user"
        assert skill["name"] not in {item["name"] for item in external.list_installed_skills()["skills"]}
        with pytest.raises(Exception, match="unavailable or disabled"):
            external.read_installed_skill({"name": skill["name"]})
        # The existing UI toggle path owns activation and governance checks.
        app.SKILL_PACKAGES.controller.set_enabled({"id": row["id"], "enabled": True})
        read = external.read_installed_skill({"name": skill["name"]})
        assert read["instructions"]
        for relative in read["supportFiles"]:
            assert external.read_installed_skill({"name": skill["name"], "file": relative})["ok"]
        runtime = gateway.skills.prepare_runtime_skill(
            skill["name"], gateway.external_config.ensure_config(),
            partial(
                runtime_skill_package_audit_context, user_skills_dir=gateway.skills.user_skills_dir,
                package_store=gateway.instructions.path.parent / "skill-packages",
            ),
        )
        assert runtime is not None and runtime.loaded, runtime
        assert runtime.skill["instructions"] == read["instructions"]
    before = service.registry_path.read_bytes()
    assert all(item["status"] == "retained" for item in deliver(app, gateway, service))
    assert service.registry_path.read_bytes() == before


@pytest.mark.parametrize("enabled", [False, True])
def test_signed_upgrade_keeps_switch_and_existing_signer(profile, tmp_path, enabled):
    app, gateway, service, resources = profile
    source = tmp_path / "source"
    shutil.copytree(ROOT / "artifacts/skills/vrcforge-avatar-audit", source)
    key = service.generate_signing_keypair()
    service.trust_signer(key.fingerprint, reason="temporary replay signer")
    manifest_path = source / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    guide = source / "SKILL.md"
    current = guide.read_text(encoding="utf-8")
    legacy = "workflows/audit.json"
    (source / "workflows").mkdir(exist_ok=True)
    (source / legacy).write_text('{"steps":[]}', encoding="utf-8")
    manifest["entrypoints"]["workflow"] = legacy
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    guide.write_text(current.replace("recommended-tools:", "allowed-tools:").replace(
        "support-files:", f"support-files:\n  - {legacy}"
    ), encoding="utf-8")
    row = publish(service, resources, [source], key)[0]
    assert deliver(app, gateway, service)[0]["status"] == "imported"
    app.SKILL_PACKAGES.controller.set_enabled({"id": row["id"], "enabled": enabled})
    projected = gateway.skills.user_skills_dir / manifest["skill_name"]
    assert (projected / legacy).is_file()

    guide.write_text(current, encoding="utf-8")
    (source / legacy).unlink()
    del manifest["entrypoints"]["workflow"]
    manifest["version"] = "1.1.99"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    publish(service, resources, [source], key)
    result = deliver(app, gateway, service)
    assert result == [{"id": row["id"], "status": "updated", "version": "1.1.99", "enabled": enabled}]
    installed = service.load_registry()["skills"][row["id"]]
    assert installed["signature_status"] == "signed" and installed["signer_fingerprint"] == key.fingerprint
    skill = gateway.skills.find_user_skill("vrcforge-avatar-audit")
    assert skill["enabled"] == enabled
    assert not (projected / legacy).exists()
    assert (projected / "SKILL.md").read_text(encoding="utf-8") == current


@pytest.mark.parametrize("source_path", [path for path in SOURCES if path.name != "vrcforge-avatar-slime"])
def test_upgrade_read_installed_skill_exposes_new_package_body(profile, tmp_path, source_path):
    """An actual package upgrade exposes the newly packaged body."""
    app, gateway, service, resources = profile
    source = tmp_path / "source"
    shutil.copytree(source_path, source)
    manifest_path = source / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["version"] = "1.0.4"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    skill_path = source / "SKILL.md"
    skill_path.write_text(skill_path.read_text(encoding="utf-8") + "\nOLD-BODY\n", encoding="utf-8")
    key = service.generate_signing_keypair()
    service.trust_signer(key.fingerprint, reason="temporary upgrade replay signer")
    old_row = publish(service, resources, [source], key)[0]
    assert deliver(app, gateway, service)[0]["status"] == "imported"
    app.SKILL_PACKAGES.controller.set_enabled({"id": old_row["id"], "enabled": True})

    manifest["version"] = "1.0.5"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    new_body = skill_path.read_text(encoding="utf-8").replace("OLD-BODY", "NEW-BODY")
    skill_path.write_text(new_body, encoding="utf-8")
    publish(service, resources, [source], key)
    assert deliver(app, gateway, service)[0]["status"] == "updated"

    external = ExternalInstalledSkillRegistryService(gateway.skills)
    read_after_upgrade = external.read_installed_skill({"name": manifest["skill_name"]})
    expected_body = parse_skill_markdown(skill_path)["body"]
    assert read_after_upgrade["instructions"].replace("\r\n", "\n") == expected_body
    assert "NEW-BODY" in read_after_upgrade["instructions"]
    assert "OLD-BODY" not in read_after_upgrade["instructions"]


@pytest.mark.parametrize(("edited_tree", "designated"), [
    ("projection", True), ("projection", False), ("package", True),
])
def test_edited_old_package_or_projection_stays_untouched(profile, tmp_path, edited_tree, designated):
    app, gateway, service, resources = profile
    source = tmp_path / "source"
    shutil.copytree(ROOT / "artifacts/skills/vrcforge-avatar-slime", source)
    key = service.generate_signing_keypair()
    if designated:
        service.designate_official_signer(key.fingerprint)
    row = publish(service, resources, [source], key)[0]
    assert deliver(app, gateway, service)[0]["status"] == "imported"
    edited = (gateway.skills.user_skills_dir / "vrcforge-avatar-slime/SKILL.md" if edited_tree == "projection"
              else service.skill_store / row["id"] / "versions" / row["version"] / "SKILL.md")
    if edited_tree == "projection":
        state_path = edited.parent / PROJECTED_SKILL_STATE_NAME
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state.pop("packageVersion", None)
        state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    edited.write_bytes(edited.read_bytes() + b"\nUser edit stays.\n")
    before = edited.read_bytes()
    registry_before = service.registry_path.read_bytes()
    manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
    manifest["version"] = "1.1.99"
    (source / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    publish(service, resources, [source], key)
    result = deliver(app, gateway, service)
    assert result[0]["status"] == "conflict", result
    if edited_tree == "projection":
        assert result[0].get("packageInstalled") is True, result
        assert result[0]["projectionPreserved"] is True
        assert service.load_registry()["skills"][row["id"]]["version"] == "1.1.99"
        assert (service.skill_store / row["id"] / "versions/1.1.99").is_dir()
    if edited_tree == "projection":
        previous, local, incoming = result[0]["conflictSources"]
        source_type = "official" if designated else "package"
        assert previous == {"source": f"previous_{source_type}", "origin": "application-package",
                            "version": row["version"]}
        assert local["source"] == "user_modified_projection"
        assert local["version"] is None and local["baseVersion"] == row["version"]
        assert local["projectionDigest"] == app.SKILL_PACKAGES.projection._projection_digest(edited.parent)
        assert incoming == {"source": f"new_{source_type}", "origin": "application-package", "version": "1.1.99"}
        state = json.loads((edited.parent / PROJECTED_SKILL_STATE_NAME).read_text(encoding="utf-8"))
        assert state["packageVersion"] == row["version"]
        manifest["version"] = "1.2.0"
        (source / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        publish(service, resources, [source], key)
        second_update = deliver(app, gateway, service)[0]
        assert second_update["packageInstalled"] is True
        assert second_update["version"] == "1.2.0"
        assert second_update["conflictSources"][0]["version"] == row["version"]
        assert second_update["conflictSources"][2]["version"] == "1.2.0"
        assert edited.read_bytes() == before
    else:
        assert "conflictSources" not in result[0]
    assert edited.read_bytes() == before
    if edited_tree == "projection":
        assert service.registry_path.read_bytes() != registry_before
    else:
        assert service.registry_path.read_bytes() == registry_before
        assert not (service.skill_store / row["id"] / "versions/1.1.99").exists()


def test_dev_does_not_replace_signed_package(profile, tmp_path):
    app, gateway, service, resources = profile
    source = tmp_path / "source"
    shutil.copytree(ROOT / "artifacts/skills/vrcforge-avatar-audit", source)
    row = publish(service, resources, [source], service.generate_signing_keypair())[0]
    deliver(app, gateway, service)
    manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
    manifest["version"] = "1.1.99"
    (source / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    publish(service, resources, [source])
    result = deliver(app, gateway, service)
    assert result[0]["status"] == "conflict" and "cannot overwrite a signed" in result[0]["error"]
    assert service.load_registry()["skills"][row["id"]]["version"] == row["version"]
