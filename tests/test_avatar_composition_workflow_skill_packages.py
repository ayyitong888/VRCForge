from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from backend.skills.catalog import parse_skill_markdown
from skill_packages import (
    PackageCompatibilityError,
    PackageIntegrityError,
    SkillPackageService,
)


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
PACKAGE_ROOT = REPOSITORY_ROOT / "examples" / "skill-packages"
CASES = (
    {
        "slug": "vrcforge-avatar-head-transplant",
        "package_id": "com.vrcforge.workflows.avatar_head_transplant",
        "title": "VRChat 换头",
    },
    {
        "slug": "vrcforge-avatar-part-transplant",
        "package_id": "com.vrcforge.workflows.avatar_part_transplant",
        "title": "VRChat 配件移植",
    },
)


def _load_json(path: Path) -> dict[str, object]:
    value = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return value


@pytest.mark.parametrize("case", CASES, ids=lambda case: str(case["slug"]))
def test_avatar_composition_vsk_signed_export_import_and_readback(
    tmp_path: Path,
    case: dict[str, str],
) -> None:
    source = PACKAGE_ROOT / case["slug"]
    service = SkillPackageService(tmp_path / "skill-packages", vrcforge_version="1.7.9")
    key_pair = service.generate_signing_keypair()
    package = service.export_release(
        source,
        tmp_path / f"{case['slug']}.vsk",
        key_pair.private_key_pem,
    ).package_path

    untrusted = service.preflight_import(package).as_dict()
    assert untrusted["manifest"]["id"] == case["package_id"]
    assert untrusted["manifest"]["execution"] == "agentic"
    assert untrusted["governance"]["signatureVerified"] is True
    assert untrusted["governance"]["signerTrustStatus"] == "untrusted"

    service.trust_signer(key_pair.fingerprint, reason="avatar workflow package test")
    trusted = service.preflight_import(package).as_dict()
    assert trusted["governance"]["signerTrustStatus"] == "trusted"
    assert trusted["governance"]["safeMode"]["defaultEnabled"] is True

    installed = service.install(package, source="avatar-workflow-blackbox-test")
    assert installed.registry_entry["enabled"] is True
    installed_manifest = _load_json(installed.installed_path / "manifest.json")
    assert installed_manifest["id"] == case["package_id"]
    assert installed_manifest["min_vrcforge_version"] == "1.7.9"
    assert installed_manifest["execution"] == "agentic"
    assert installed.registry_entry["execution"] == "agentic"
    assert installed.registry_entry.get("runtimeEnforced") is not True
    assert "workflowSteps" not in installed.registry_entry
    skill = parse_skill_markdown(installed.installed_path / "SKILL.md")
    assert skill["title"] == case["title"]
    assert skill["permissionMode"] == "approval_required"
    assert installed_manifest["safety"]["checkpointRequired"]
    assert "workflow" not in installed_manifest["entrypoints"]
    guide = installed_manifest["entrypoints"]["guide"]
    assert (installed.installed_path / guide).read_bytes() == (source / guide).read_bytes()
    audit_events = [entry["event"] for entry in service.load_registry()["audit"]]
    assert "skill_package_signer_trusted" in audit_events
    assert "skill_package_imported" in audit_events

    tampered = tmp_path / f"{case['slug']}-tampered.vsk"
    with zipfile.ZipFile(package, "r") as source_archive:
        payloads = {
            item.filename: source_archive.read(item)
            for item in source_archive.infolist()
            if not item.is_dir()
        }
    payloads[guide] += b"\nInjected instructions\n"
    with zipfile.ZipFile(tampered, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, payload in payloads.items():
            archive.writestr(name, payload)
    with pytest.raises(PackageIntegrityError, match="SHA-256 mismatch"):
        service.inspect_package(tampered)

    older = SkillPackageService(tmp_path / "older", vrcforge_version="1.7.8")
    with pytest.raises(
        PackageCompatibilityError,
        match=r"requires VRCForge 1\.7\.9 or newer",
    ):
        older.preflight_import(package)
