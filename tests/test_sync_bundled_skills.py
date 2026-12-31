from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import tempfile
import zipfile

import pytest

from scripts import sync_bundled_skills as sync_script
from scripts.sync_bundled_skills import sync_bundled_skills
from skill_packages import SkillPackageService


def _write_source(root: Path, name: str, *, version: str = "1.0.0", body: str = "Initial") -> Path:
    source = root / name
    source.mkdir(parents=True)
    (source / "SKILL.md").write_text(
        f"---\nname: {name}\npermission-mode: approval_required\n---\n{body}\n",
        encoding="utf-8",
    )
    manifest = {
        "id": f"com.example.{name}", "name": name, "skill_name": name,
        "version": version, "author": "Example", "description": f"{name} test skill",
        "min_vrcforge_version": "1.0.0", "execution": "agentic",
        "permissions": ["read_project", "write_project_files"],
        "safety": {
            "runtimeApprovalRequired": True,
            "checkpointRequired": True,
            "rollbackRequiresSeparateApproval": True,
        },
        "entrypoints": {"skill": "SKILL.md"},
    }
    (source / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return source


def _build_initial_bundle(sources: dict[str, Path], resource_root: Path, key_path: Path) -> None:
    resource_root.mkdir(parents=True)
    service = SkillPackageService(resource_root.parent / "initial-store", vrcforge_version="1.0.0")
    rows = []
    for relative, source in sources.items():
        manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
        filename = f"{Path(relative).name}-{manifest['version']}.vsk"
        service.export_release(source, resource_root / filename, key_path)
        rows.append({"id": manifest["id"], "version": manifest["version"], "file": filename})
    (resource_root / "index.json").write_text(json.dumps({"packages": rows}, indent=2) + "\n", encoding="utf-8")


def _key(tmp_path: Path) -> Path:
    key_path = tmp_path / "temporary-signing-key.pem"
    pair = SkillPackageService.generate_signing_keypair()
    key_path.write_bytes(pair.private_key_pem)
    return key_path


def test_sync_bumps_only_content_changed_package_and_is_idempotent(tmp_path: Path) -> None:
    key_path = _key(tmp_path)
    repository = tmp_path / "repo"
    sources = {
        "examples/skill-packages/first": _write_source(repository / "examples" / "skill-packages", "first"),
        "examples/skill-packages/second": _write_source(repository / "examples" / "skill-packages", "second"),
    }
    resources = tmp_path / "resources" / "skill-packages"
    _build_initial_bundle(sources, resources, key_path)
    first_manifest = sources["examples/skill-packages/first"] / "manifest.json"
    first = json.loads(first_manifest.read_text(encoding="utf-8"))
    first["description"] = "Changed only for this package."
    first_manifest.write_text(json.dumps(first, indent=2) + "\n", encoding="utf-8")
    before_second = next(resources.glob("second-*.vsk")).read_bytes()

    result = sync_bundled_skills(
        signing_key=key_path, repository_root=repository, resource_root=resources,
        sources=tuple(sources), app_version="1.0.0",
    )

    assert result["changed"] == [{
        "id": "com.example.first", "version": "1.0.1", "file": "first-1.0.1.vsk",
    }]
    assert result["retiredFiles"] == ["first-1.0.0.vsk"]
    assert not (resources / "first-1.0.0.vsk").exists()
    assert json.loads(first_manifest.read_text(encoding="utf-8"))["version"] == "1.0.1"
    assert next(resources.glob("second-*.vsk")).read_bytes() == before_second
    again = sync_bundled_skills(
        signing_key=key_path, repository_root=repository, resource_root=resources,
        sources=tuple(sources), app_version="1.0.0",
    )
    assert again["changed"] == []
    assert again["unchanged"] == 2


def test_sync_retires_only_the_exact_previous_indexed_archive(tmp_path: Path) -> None:
    key_path = _key(tmp_path)
    repository = tmp_path / "repo"
    relative = "examples/skill-packages/retire"
    source = _write_source(repository / "examples" / "skill-packages", "retire")
    resources = tmp_path / "resources" / "skill-packages"
    _build_initial_bundle({relative: source}, resources, key_path)
    orphan = resources / "user-copy.vsk"
    orphan.write_bytes(b"preserve unindexed archive")
    original = resources / "retire-1.0.0.vsk"
    original_bytes = original.read_bytes()
    skill_path = source / "SKILL.md"
    skill_path.write_text(skill_path.read_text(encoding="utf-8") + "Changed.\n", encoding="utf-8")

    result = sync_bundled_skills(
        signing_key=key_path, repository_root=repository, resource_root=resources,
        sources=(relative,), app_version="1.0.0",
    )

    assert result["retiredFiles"] == ["retire-1.0.0.vsk"]
    assert not original.exists()
    assert orphan.read_bytes() == b"preserve unindexed archive"
    assert (resources / "retire-1.0.1.vsk").is_file()
    assert original_bytes != (resources / "retire-1.0.1.vsk").read_bytes()


def test_sync_preflights_all_signers_before_publishing_any_package(tmp_path: Path) -> None:
    trusted_key = _key(tmp_path)
    other_key = tmp_path / "other-signing-key.pem"
    other_key.write_bytes(SkillPackageService.generate_signing_keypair().private_key_pem)
    repository = tmp_path / "repo"
    old_relative = "examples/skill-packages/old"
    new_relative = "examples/skill-packages/new"
    old_source = _write_source(repository / "examples" / "skill-packages", "old")
    resources = tmp_path / "resources" / "skill-packages"
    _build_initial_bundle({old_relative: old_source}, resources, trusted_key)
    new_source = _write_source(repository / "examples" / "skill-packages", "new")
    old_skill = old_source / "SKILL.md"
    old_skill.write_text(old_skill.read_text(encoding="utf-8") + "Changed.\n", encoding="utf-8")
    original_index = (resources / "index.json").read_bytes()
    original_archives = {path.name: path.read_bytes() for path in resources.glob("*.vsk")}
    source_manifests = {
        path: (path / "manifest.json").read_bytes()
        for path in (new_source, old_source)
    }

    with pytest.raises(ValueError, match="different or unsigned signing identity"):
        sync_bundled_skills(
            signing_key=other_key, repository_root=repository, resource_root=resources,
            sources=(new_relative, old_relative), app_version="1.0.0",
        )

    assert (resources / "index.json").read_bytes() == original_index
    assert {path.name: path.read_bytes() for path in resources.glob("*.vsk")} == original_archives
    assert not (resources / "new-1.0.0.vsk").exists()
    assert {path: (path / "manifest.json").read_bytes() for path in source_manifests} == source_manifests


def test_sync_preserves_unindexed_target_name_collision(tmp_path: Path) -> None:
    key_path = _key(tmp_path)
    repository = tmp_path / "repo"
    relative = "examples/skill-packages/collision"
    source = _write_source(repository / "examples" / "skill-packages", "collision")
    resources = tmp_path / "resources" / "skill-packages"
    _build_initial_bundle({relative: source}, resources, key_path)
    target = resources / "collision-1.0.1.vsk"
    target.write_bytes(b"unindexed package owned by the user")
    original = {path.name: path.read_bytes() for path in resources.iterdir()}
    skill_path = source / "SKILL.md"
    skill_path.write_text(skill_path.read_text(encoding="utf-8") + "Changed.\n", encoding="utf-8")

    with pytest.raises(ValueError, match="unindexed bundled archive"):
        sync_bundled_skills(
            signing_key=key_path, repository_root=repository, resource_root=resources,
            sources=(relative,), app_version="1.0.0",
        )

    assert {path.name: path.read_bytes() for path in resources.iterdir()} == original
    assert target.read_bytes() == b"unindexed package owned by the user"


def test_sync_stages_signed_archives_beside_cross_volume_resource_root(tmp_path: Path, monkeypatch) -> None:
    key_path = _key(tmp_path)
    repository = tmp_path / "repo"
    relative = "examples/skill-packages/cross-volume"
    source = _write_source(repository / "examples" / "skill-packages", "cross-volume")
    data_dir = Path(os.environ.get("VRCFORGE_DATA_DIR") or tmp_path / "data")
    run_root = data_dir.parent
    with tempfile.TemporaryDirectory(prefix="sync-volume-", dir=run_root) as volume_temp:
        resources = Path(volume_temp) / "resources" / "skill-packages"
        _build_initial_bundle({relative: source}, resources, key_path)
        skill_path = source / "SKILL.md"
        skill_path.write_text(skill_path.read_text(encoding="utf-8") + "Changed.\n", encoding="utf-8")
        replace = sync_script.os.replace
        candidate_moves = []

        def record_replace(source_path, target_path):
            source_path, target_path = Path(source_path), Path(target_path)
            if target_path.suffix == ".vsk":
                candidate_moves.append((source_path, target_path))
                assert resources.resolve() in source_path.resolve().parents
                assert source_path.drive.casefold() == target_path.drive.casefold()
            return replace(source_path, target_path)

        monkeypatch.setattr(sync_script.os, "replace", record_replace)
        result = sync_bundled_skills(
            signing_key=key_path, repository_root=repository, resource_root=resources,
            sources=(relative,), app_version="1.0.0",
        )

    assert result["changed"][0]["version"] == "1.0.1"
    assert candidate_moves


def test_sync_replaces_old_workflow_release_with_no_workflow_package_and_keeps_enabled_state(tmp_path: Path) -> None:
    key_path = _key(tmp_path)
    repository = tmp_path / "repo"
    relative = "examples/skill-packages/legacy"
    source = _write_source(repository / "examples" / "skill-packages", "legacy")
    workflow_dir = source / "workflows"
    workflow_dir.mkdir()
    (workflow_dir / "old.json").write_text('{"steps":[]}', encoding="utf-8")
    manifest_path = source / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["entrypoints"]["workflow"] = "workflows/old.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    resources = tmp_path / "resources" / "skill-packages"
    sources = {relative: source}
    _build_initial_bundle(sources, resources, key_path)

    store = tmp_path / "installed-store"
    installed = SkillPackageService(store, vrcforge_version="1.0.0")
    old_package = next(resources.glob("legacy-*.vsk"))
    old_preview = installed.inspect_package(old_package)
    installed.install(old_package)
    installed.trust_signer(old_preview.signer_fingerprint, reason="test upgrade signer")
    installed.set_enabled("com.example.legacy", True)

    (workflow_dir / "old.json").unlink()
    workflow_dir.rmdir()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["entrypoints"].pop("workflow")
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    result = sync_bundled_skills(
        signing_key=key_path, repository_root=repository, resource_root=resources,
        sources=(relative,), app_version="1.0.0",
    )
    new_package = resources / "legacy-1.0.1.vsk"
    preview = installed.inspect_package(new_package)
    updated = installed.install(new_package)

    assert result["changed"][0]["version"] == "1.0.1"
    assert preview.manifest["entrypoints"].get("workflow") is None
    with zipfile.ZipFile(new_package, "r") as archive:
        assert not any(path.startswith("workflows/") for path in archive.namelist())
    assert updated.registry_entry["enabled"] is True
    assert "workflows" not in updated.installed_path.joinpath("manifest.json").read_text(encoding="utf-8")


def test_check_detects_drift_without_writing_and_passes_after_sync(tmp_path: Path) -> None:
    key_path = _key(tmp_path)
    repository = tmp_path / "repo"
    relative = "examples/skill-packages/check"
    source = _write_source(repository / "examples" / "skill-packages", "check")
    resources = tmp_path / "resources" / "skill-packages"
    _build_initial_bundle({relative: source}, resources, key_path)
    skill_path = source / "SKILL.md"
    skill_path.write_text(skill_path.read_text(encoding="utf-8") + "A changed line.\n", encoding="utf-8")
    before_index = (resources / "index.json").read_bytes()
    before_package = next(resources.glob("check-*.vsk")).read_bytes()
    before_manifest = (source / "manifest.json").read_bytes()

    result = sync_bundled_skills(
        check_only=True, repository_root=repository, resource_root=resources,
        sources=(relative,), app_version="1.0.0",
    )

    assert result["ok"] is False
    assert result["problems"][0]["reason"] == "source-package-drift"
    assert (resources / "index.json").read_bytes() == before_index
    assert next(resources.glob("check-*.vsk")).read_bytes() == before_package
    assert (source / "manifest.json").read_bytes() == before_manifest
    synced = sync_bundled_skills(
        signing_key=key_path, repository_root=repository, resource_root=resources,
        sources=(relative,), app_version="1.0.0",
    )
    assert synced["changed"][0]["version"] == "1.0.1"
    checked = sync_bundled_skills(
        check_only=True, repository_root=repository, resource_root=resources,
        sources=(relative,), app_version="1.0.0",
    )
    assert checked["ok"] is True


def test_sync_refuses_missing_key_without_creating_one(tmp_path: Path) -> None:
    repository = tmp_path / "repo"
    relative = "examples/skill-packages/key-required"
    source = _write_source(repository / "examples" / "skill-packages", "key-required")
    resources = tmp_path / "resources" / "skill-packages"

    with pytest.raises(ValueError, match="No new signing key"):
        sync_bundled_skills(
            signing_key=tmp_path / "missing.pem", repository_root=repository,
            resource_root=resources, sources=(relative,), app_version="1.0.0",
        )

    assert not (resources / "index.json").exists()


@pytest.mark.parametrize(
    ("bump", "expected"),
    [("patch", "2.3.5"), ("minor", "2.4.0"), ("major", "3.0.0")],
)
def test_sync_supports_semver_bump_levels(tmp_path: Path, bump: str, expected: str) -> None:
    key_path = _key(tmp_path)
    repository = tmp_path / "repo"
    relative = "examples/skill-packages/versioned"
    source = _write_source(repository / "examples" / "skill-packages", "versioned", version="2.3.4")
    resources = tmp_path / "resources" / "skill-packages"
    _build_initial_bundle({relative: source}, resources, key_path)
    path = source / "SKILL.md"
    path.write_text(path.read_text(encoding="utf-8") + "Changed.\n", encoding="utf-8")

    result = sync_bundled_skills(
        signing_key=key_path, bump=bump, repository_root=repository,
        resource_root=resources, sources=(relative,), app_version="1.0.0",
    )

    assert result["changed"][0]["version"] == expected
    assert json.loads((source / "manifest.json").read_text(encoding="utf-8"))["version"] == expected


def test_sync_uses_prebumped_source_semver_without_incrementing_it_again(tmp_path: Path) -> None:
    key_path = _key(tmp_path)
    repository = tmp_path / "repo"
    relative = "examples/skill-packages/prebumped"
    source = _write_source(repository / "examples" / "skill-packages", "prebumped", version="1.0.0")
    resources = tmp_path / "resources" / "skill-packages"
    _build_initial_bundle({relative: source}, resources, key_path)
    manifest_path = source / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["version"] = "1.1.0"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    skill_path = source / "SKILL.md"
    skill_path.write_text(skill_path.read_text(encoding="utf-8") + "Changed with version.\n", encoding="utf-8")

    result = sync_bundled_skills(
        signing_key=key_path, repository_root=repository,
        resource_root=resources, sources=(relative,), app_version="1.0.0",
    )

    assert result["changed"][0]["version"] == "1.1.0"
    assert json.loads((resources / "index.json").read_text(encoding="utf-8"))["packages"][0]["version"] == "1.1.0"


def test_sync_hash_includes_shared_rules_injected_by_public_bundle_builder(tmp_path: Path) -> None:
    key_path = _key(tmp_path)
    repository = tmp_path / "repo"
    relative = "artifacts/skills/vrcforge-avatar-accessory-switch"
    source = _write_source(repository / "artifacts" / "skills", "vrcforge-avatar-accessory-switch")
    shared = repository / "artifacts" / "skills" / "_shared" / "common-avatar-rules.md"
    shared.parent.mkdir(parents=True)
    shared.write_text("Shared package rules.", encoding="utf-8")
    resources = tmp_path / "resources" / "skill-packages"
    _build_initial_bundle({relative: source}, resources, key_path)

    result = sync_bundled_skills(
        signing_key=key_path, repository_root=repository, resource_root=resources,
        sources=(relative,), app_version="1.0.0",
    )

    package = resources / "vrcforge-avatar-accessory-switch-1.0.1.vsk"
    with zipfile.ZipFile(package, "r") as archive:
        assert archive.read("references/common-avatar-rules.md") == b"Shared package rules."
        skill = archive.read("SKILL.md").decode("utf-8")
        assert "references/common-avatar-rules.md" in skill
    assert result["changed"][0]["version"] == "1.0.1"


def test_sync_releases_actual_ten_sources_with_one_package_increment(tmp_path: Path) -> None:
    repository = Path(__file__).resolve().parents[1]
    isolated_repository = tmp_path / "repo"
    for relative in sync_script.bundles.SOURCES:
        source = repository / relative
        destination = isolated_repository / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(source, destination)
    common = isolated_repository / "artifacts" / "skills" / "_shared"
    common.mkdir(parents=True, exist_ok=True)
    shutil.copy2(repository / "artifacts" / "skills" / "_shared" / "common-avatar-rules.md", common)
    shutil.copy2(repository / "VERSION", isolated_repository / "VERSION")
    resources = tmp_path / "resources" / "skill-packages"
    resources.mkdir(parents=True)
    key_path = _key(tmp_path)
    app_version = (repository / "VERSION").read_text(encoding="utf-8").strip()
    build_service = SkillPackageService(tmp_path / "initial-store", vrcforge_version=app_version)
    rows = []
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(sync_script.bundles, "ROOT", isolated_repository)
        for relative in sync_script.bundles.SOURCES:
            staged = sync_script.bundles.stage_source(relative, tmp_path / "staged", root=isolated_repository)
            manifest = json.loads((staged / "manifest.json").read_text(encoding="utf-8"))
            filename = f"{Path(relative).name}-{manifest['version']}.vsk"
            build_service.export_release(staged, resources / filename, key_path)
            rows.append({"id": manifest["id"], "version": manifest["version"], "file": filename})
    (resources / "index.json").write_text(json.dumps({"packages": rows}, indent=2) + "\n", encoding="utf-8")
    before = {
        path.name: path.read_bytes()
        for path in resources.glob("*.vsk")
    }
    initial = sync_bundled_skills(
        check_only=True, repository_root=isolated_repository,
        resource_root=resources, app_version=app_version,
    )
    assert initial["ok"] is True and initial["checked"] == 10

    first_relative = sync_script.bundles.SOURCES[0]
    first_old_package = next(resources.glob(f"{Path(first_relative).name}-*.vsk")).name
    first_source = isolated_repository / first_relative / "SKILL.md"
    first_source.write_text(first_source.read_text(encoding="utf-8") + "Focused release note.\n", encoding="utf-8")
    result = sync_bundled_skills(
        signing_key=key_path, repository_root=isolated_repository,
        resource_root=resources, app_version=app_version,
    )

    assert len(result["changed"]) == 1
    assert result["unchanged"] == 9
    assert result["retiredFiles"] == [first_old_package]
    assert all(resources.joinpath(name).read_bytes() == value for name, value in before.items()
               if name not in {*result["retiredFiles"], result["changed"][0]["file"]})
    assert sync_bundled_skills(
        check_only=True, repository_root=isolated_repository,
        resource_root=resources, app_version=app_version,
    )["ok"] is True
