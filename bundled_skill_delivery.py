"""Deliver the application-owned guide through the existing package projection.

Only the fixed application data below is a delivery source. Files are opened
for the duration of each read; writes belong to the existing locked, atomic
projection into this user's Skill directory. No network, credentials, package
signer trust, or Unity permissions are introduced by bundled distribution.
"""

from __future__ import annotations

import hashlib
import json
import os
from functools import cached_property
from pathlib import Path
from typing import Any

from backend.diagnostics.dispatch_timing import included_cost
from backend.skills.catalog import PROJECTED_SKILL_STATE_NAME
from backend.skills.package_projection import (
    PROJECTION_DIGEST_DOMAIN, PROJECTION_MAX_ENTRIES, PROJECTION_MAX_FILE_BYTES,
    PROJECTION_MAX_TOTAL_BYTES, ModifiedSkillProjection, SkillPackageProjectionService,
)
from backend.skills.projection_conflict import bundled_update_conflict_result
from skill_packages import (
    SkillPackageError, SkillPackageService, _compare_semver,
    _path_contains_symlink_like,
)


SKILL_NAME = "vrcforge-first-run-guide"
PACKAGE_ID = "com.vrcforge.workflows.first_run_guide"
DOCS_SKILL_NAME = "vrcforge-docs"
DOCS_PACKAGE_ID = "com.vrcforge.workflows.docs"


def bundled_packages_dir() -> Path:
    return Path(__file__).resolve().parent / "resources" / "skill-packages"


def deliver_bundled_packages(
    service: SkillPackageService,
    projection: SkillPackageProjectionService,
) -> list[dict[str, Any]]:
    """Import the release's optional packages under the caller's package/Skill locks.

    New packages remain disabled until the user enables them. Updates retain the
    user's switch and the existing package signer, governance and edited-projection
    checks. The ordinary install transaction also rolls back a failed projection.
    Only the packaged index is read; this is not a user-folder import or a scan.
    """
    root = bundled_packages_dir()
    index = root / "index.json"
    if not index.is_file():
        return []  # Source development need not have built release resources.
    packages = json.loads(index.read_text(encoding="utf-8"))["packages"]
    registry = service.load_registry()["skills"]
    results = []
    for package in packages:
        package_id = str(package["id"])
        existing = registry.get(package_id)
        try:
            filename = str(package["file"])
            if Path(filename).name != filename or Path(filename).suffix != ".vsk":
                raise SkillPackageError("Bundled package must name a .vsk file in its resource directory.")
            if existing and _compare_semver(str(existing["version"]), str(package["version"])) >= 0:
                results.append({"id": package_id, "status": "retained", "version": existing["version"], "enabled": bool(existing.get("enabled", False))})
                continue
            enabled = bool(existing.get("enabled", False)) if existing else False
            projection_conflict = None
            with service.install_transaction(root / filename, source="application-package") as installed:
                # Reuse the service's verified manifest, rather than a second
                # package reader or a new trust/identity mechanism.
                manifest = installed.preview.manifest
                if bool(installed.registry_entry.get("enabled")) != enabled:
                    service.set_enabled(manifest["id"], enabled)
                try:
                    projection.project_installed(installed.installed_path, manifest, enabled=enabled)
                except Exception as exc:
                    if not existing or not isinstance(exc.__cause__, ModifiedSkillProjection):
                        raise
                    projection_conflict = exc
            if projection_conflict is not None:
                results.append(bundled_update_conflict_result(
                    projection_conflict,
                    projection=projection,
                    package_id=package_id,
                    manifest=manifest,
                    previous=existing,
                    installed=installed,
                    enabled=enabled,
                ))
            else:
                results.append({"id": manifest["id"], "status": "updated" if existing else "imported", "version": manifest["version"], "enabled": enabled})
        except Exception as exc:  # One edited/conflicting package must not hide the others.
            result = {"id": package_id, "status": "conflict", "error": str(exc)}
            if existing and isinstance(exc.__cause__, ModifiedSkillProjection):
                incoming = (installed.preview.governance or {}).get("official") is True
                previous = incoming and existing.get("signer_fingerprint") == installed.preview.signer_fingerprint
                result["conflictSources"] = [
                    {"source": "previous_official" if previous else "previous_package",
                     "origin": existing.get("source"), "version": existing["version"]},
                    {
                        "source": "user_modified_projection",
                        "version": None, "baseVersion": existing["version"],
                        "projectionDigest": exc.__cause__.digest,
                    },
                    {"source": "new_official" if incoming else "new_package",
                     "origin": "application-package", "version": manifest["version"]},
                ]
            results.append(result)
    return results


def bundled_source_dir() -> Path:
    # PyInstaller collects these same files at the same relative path.
    return Path(__file__).resolve().parent / "examples" / "skill-packages" / SKILL_NAME


def _manifest(source: Path, version: str, *, name: str = SKILL_NAME, package_id: str = PACKAGE_ID) -> dict[str, Any]:
    service = SkillPackageService(source.parent, vrcforge_version=version)
    manifest = service.validate_manifest(
        json.loads((source / "manifest.json").read_text(encoding="utf-8")),
        package_root=source,
    )
    if (
        manifest["id"] != package_id
        or manifest.get("skill_name") != name
        or manifest.get("execution", "agentic") != "agentic"
    ):
        raise SkillPackageError("Bundled guide identity or execution mode is invalid.")
    if _compare_semver(version, manifest["min_vrcforge_version"]) < 0:
        raise SkillPackageError("Bundled guide requires a newer VRCForge version.")
    return manifest


def deliver_bundled_guide(
    projection: SkillPackageProjectionService,
    skills_root: Path,
    *,
    version: str,
) -> dict[str, Any]:
    """Validate the application-owned source; no runtime copy is needed."""
    _manifest(bundled_source_dir(), version, name=SKILL_NAME, package_id=PACKAGE_ID)
    return {"status": "application-owned", "name": SKILL_NAME}


def bundled_docs_source_dir() -> Path:
    return Path(__file__).resolve().parent / "examples" / "skill-packages" / DOCS_SKILL_NAME


def _runtime_version() -> str:
    from dashboard_foundation import read_vrcforge_version

    return read_vrcforge_version()


def deliver_bundled_docs(
    projection: SkillPackageProjectionService, skills_root: Path, *, version: str,
) -> dict[str, Any]:
    """Validate the application-owned source; no runtime copy is needed."""
    _manifest(bundled_docs_source_dir(), version, name=DOCS_SKILL_NAME, package_id=DOCS_PACKAGE_ID)
    return {"status": "application-owned", "name": DOCS_SKILL_NAME}


def application_skill_manifests(version: str | None = None, *, names=None):
    for source, name, package_id in (
        (bundled_source_dir(), SKILL_NAME, PACKAGE_ID),
        (bundled_docs_source_dir(), DOCS_SKILL_NAME, DOCS_PACKAGE_ID),
    ):
        if names is None or name in names:
            yield source, _manifest(source, version or _runtime_version(), name=name, package_id=package_id)


def application_skills(version: str | None = None) -> list[dict[str, Any]]:
    """Return the two fixed bundled agentic sources after manifest validation."""
    result = []
    for source, manifest in application_skill_manifests(version):
        file_hashes = {
            relative: hashlib.sha256((source / relative).read_bytes()).hexdigest()
            for relative in manifest["entrypoints"].values()
        }
        content_digest = hashlib.sha256(json.dumps(
            {"manifest": manifest, "files": file_hashes}, sort_keys=True,
            separators=(",", ":"), ensure_ascii=False,
        ).encode("utf-8")).hexdigest()
        result.append({
            "packageId": manifest["id"], "packageVersion": manifest["version"],
            "bundleRoot": str(source.resolve()), "storagePath": str((source / "SKILL.md").resolve()),
            "supportFiles": [value for key, value in manifest["entrypoints"].items() if key != "skill"],
            "contentDigest": content_digest,
        })
    return result


def validate_application_skill_source(skill: dict[str, Any]) -> Path:
    """Revalidate fixed application identity and the complete manifest before reads."""
    for item in application_skills():
        if (
            item["packageId"] == skill.get("packageId")
            and item["storagePath"] == str(Path(str(skill.get("storagePath") or "")).resolve())
            and item["bundleRoot"] == str(Path(str(skill.get("bundleRoot") or "")).resolve())
            and item["contentDigest"] == skill.get("contentDigest")
        ):
            return Path(item["bundleRoot"])
    raise SkillPackageError("Application Skill identity or source path is invalid.")


class LegacyProjectionCheck:
    """Share verified package identities only within one Skill registry build."""

    def __init__(self, package_store: Path, sources: list[dict[str, Any]]):
        self.package_store = package_store
        self.sources = {item["packageId"]: item for item in sources}

    @cached_property
    def installed(self) -> dict[str, dict[str, Any]]:
        with included_cost("registryPackages"):
            service = SkillPackageService(self.package_store, vrcforge_version=_runtime_version())
            return {item["id"]: item for item in service.list_installed(package_ids=set(self.sources))}

    def matches(self, skill: dict[str, Any]) -> bool:
        try:
            source = self.sources[skill["packageId"]]
            target = Path(str(skill.get("storagePath") or "")).parent
            if skill["name"] != source["name"] or target.name != Path(source["storagePath"]).parent.name:
                return False
            state_path = target / PROJECTED_SKILL_STATE_NAME
            if _path_contains_symlink_like(state_path, target) or state_path.stat(follow_symlinks=False).st_size > 4096:
                return False
            state = json.loads(state_path.read_text(encoding="utf-8"))
            if state.get("packageId") != source["packageId"]:
                return False
            if state.get("projectionDigest") != _projection_digest(target):
                return False
            installed = self.installed.get(source["packageId"])
            return installed is None or bool(installed.get("official") and installed.get("verified"))
        except (OSError, ValueError, KeyError, TypeError, SkillPackageError):
            return False


def _projection_digest(root: Path) -> str:
    """Match the existing projection owner's tree digest for legacy ownership checks."""
    entries: list[tuple[bytes, str, Path | None]] = []
    for path in root.rglob("*"):
        if _path_contains_symlink_like(path, root):
            raise OSError("legacy projection contains a linked path")
        if path == root / PROJECTED_SKILL_STATE_NAME:
            continue
        relative = path.relative_to(root).as_posix()
        if path.is_dir():
            entries.append((b"D", relative, None))
        elif path.is_file():
            metadata = path.stat(follow_symlinks=False)
            if metadata.st_size > PROJECTION_MAX_FILE_BYTES:
                raise OSError("legacy projection file exceeds size limit")
            entries.append((b"F", relative, path))
        else:
            raise OSError("legacy projection contains a non-regular path")
        if len(entries) > PROJECTION_MAX_ENTRIES:
            raise OSError("legacy projection contains too many entries")
    entries.sort(key=lambda item: (item[1].casefold(), item[1], item[0]))
    digest = hashlib.sha256(PROJECTION_DIGEST_DOMAIN)
    digest.update(len(entries).to_bytes(8, "big"))
    total_bytes = 0
    for kind, relative, path in entries:
        encoded = relative.encode("utf-8")
        digest.update(kind)
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
        if path is not None:
            size = path.stat(follow_symlinks=False).st_size
            total_bytes += size
            if total_bytes > PROJECTION_MAX_TOTAL_BYTES:
                raise OSError("legacy projection exceeds total size limit")
            digest.update(size.to_bytes(8, "big"))
            consumed = 0
            with path.open("rb") as stream:
                while chunk := stream.read(1024 * 1024):
                    consumed += len(chunk)
                    if consumed > size:
                        raise OSError("legacy projection changed during digest verification")
                    digest.update(chunk)
            if consumed != size:
                raise OSError("legacy projection changed during digest verification")
    return digest.hexdigest()


def bundled_guide_audit_context(
    skill: dict[str, Any], skills_root: Path, package_store: Path,
) -> dict[str, Any]:
    """Verify exact bundled content; a package state marker alone grants nothing.

    Registered .vsk packages retain their existing trust/revocation validator.
    This identity is only for the shipped agentic instructions, never a signed
    package claim or deterministic execution authorization.
    """
    if not isinstance(skill, dict):
        return {}
    if skill.get("source") == "builtin" and skill.get("distribution") == "bundled":
        try:
            root = validate_application_skill_source(skill)
            raw_manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
            manifest = _manifest(root, _runtime_version(), name=str(skill.get("name")), package_id=str(skill.get("packageId")))
            if skill.get("storagePath") != str((root / "SKILL.md").resolve()):
                return {}
            declared = set(manifest["entrypoints"].values()) - {manifest["entrypoints"]["skill"]}
            if set(skill.get("supportFiles") or []) != declared:
                return {}
            files = {}
            for key, relative in manifest["entrypoints"].items():
                data = (root / relative).read_bytes()
                files[relative] = hashlib.sha256(data).hexdigest()
            return {
                "packageId": manifest["id"], "packageVersion": manifest["version"],
                "authorId": manifest["author"], "distribution": "bundled",
                "signatureStatus": "not_signed", "signerFingerprint": None,
                "signerTrustStatus": "not_applicable",
                "contentSha256": hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest(),
                "execution": "agentic", "executionMode": "agentic",
            }
        except (OSError, ValueError, KeyError, TypeError, SkillPackageError):
            return {}
    if skill.get("name") == SKILL_NAME and skill.get("packageId") == PACKAGE_ID:
        name, package_id, source = SKILL_NAME, PACKAGE_ID, bundled_source_dir()
    elif skill.get("name") == DOCS_SKILL_NAME and skill.get("packageId") == DOCS_PACKAGE_ID:
        name, package_id, source = DOCS_SKILL_NAME, DOCS_PACKAGE_ID, bundled_docs_source_dir()
    else:
        return {}
    try:
        raw_manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
        manifest = _manifest(source, _runtime_version(), name=name, package_id=package_id)
        service = SkillPackageService(package_store, vrcforge_version=_runtime_version())
        if package_id in service.load_registry()["skills"]:
            return {}
        target = skills_root / name
        if Path(str(skill.get("storagePath") or "")) != target / "SKILL.md":
            return {}
        declared = set(manifest["entrypoints"].values()) - {manifest["entrypoints"]["skill"]}
        if set(skill.get("supportFiles") or []) != declared:
            return {}
        service.validate_manifest(manifest, package_root=target)
        digests: dict[str, str] = {}
        for name, relative in manifest["entrypoints"].items():
            projected_relative = "SKILL.md" if name == "skill" else relative
            original = source / relative
            projected = target / projected_relative
            if _path_contains_symlink_like(projected, skills_root):
                return {}
            content = original.read_bytes()
            if content != projected.read_bytes():
                return {}
            digests[projected_relative] = hashlib.sha256(content).hexdigest()
        return {
            "packageId": package_id,
            "packageVersion": manifest["version"],
            "authorId": manifest["author"],
            "distribution": "bundled",
            "signatureStatus": "not_signed",
            "signerFingerprint": None,
            "signerTrustStatus": "not_applicable",
            "contentSha256": hashlib.sha256(json.dumps(digests, sort_keys=True).encode()).hexdigest(),
            "execution": "agentic",
            "executionMode": "agentic",
        }
    except (OSError, ValueError, KeyError, TypeError, SkillPackageError):
        return {}
