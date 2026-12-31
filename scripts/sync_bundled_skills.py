"""Synchronize changed Avatar Skill sources into signed bundled packages.

Use --check in environments without an official signing key. Signing requires
the existing official Ed25519 key and never creates or replaces it.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import zipfile

from cryptography.hazmat.primitives import serialization

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from skill_packages import (
    LOCK_NAME,
    MANIFEST_NAME,
    PUBLIC_KEY_NAME,
    SIGNATURE_NAME,
    ImportPreview,
    SkillPackageService,
    _compare_semver,
    _parse_semver,
    canonical_json_bytes,
)

_BUNDLE_HELPER = ROOT / "packaging" / "build_avatar_skill_bundles.py"
_BUNDLE_SPEC = importlib.util.spec_from_file_location("vrcforge_avatar_skill_bundle_build", _BUNDLE_HELPER)
if _BUNDLE_SPEC is None or _BUNDLE_SPEC.loader is None:
    raise ImportError("Could not load the Avatar Skill bundle staging helper.")
bundles = importlib.util.module_from_spec(_BUNDLE_SPEC)
_BUNDLE_SPEC.loader.exec_module(bundles)

RESOURCE_ROOT = ROOT / "resources" / "skill-packages"


def _bump_version(version: str, bump: str) -> str:
    major, minor, patch, *_ = _parse_semver(version)
    if bump == "major":
        return f"{major + 1}.0.0"
    if bump == "minor":
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def _prepared_source(
    service: SkillPackageService, repository_root: Path, staging_root: Path, relative: str
) -> tuple[Path, dict, dict[str, bytes], str]:
    staged = bundles.stage_source(relative, staging_root, root=repository_root)
    payload, _excluded = service._collect_source_files(staged)
    raw = json.loads((staged / MANIFEST_NAME).read_text(encoding="utf-8"))
    manifest = service.validate_manifest(raw, package_root=staged)
    payload[MANIFEST_NAME] = canonical_json_bytes(manifest)
    return staged, manifest, payload, _content_digest(payload)


def _indexed_package_path(resource_root: Path, row: dict | None, package_id: str) -> Path | None:
    if row is None:
        return None
    filename = str(row.get("file") or "")
    if Path(filename).name != filename or Path(filename).suffix != ".vsk":
        raise ValueError(f"Unsafe bundled index filename for {package_id}.")
    return resource_root / filename


def _signed_content(service: SkillPackageService, package_path: Path) -> tuple[ImportPreview, str]:
    preview = service.inspect_package(package_path)
    if preview.signature_status != "signed":
        raise ValueError(f"Bundled package must retain its Ed25519 signature: {package_path.name}")
    with zipfile.ZipFile(package_path, "r") as archive:
        payload = {
            info.filename: archive.read(info)
            for info in archive.infolist()
            if not info.is_dir() and info.filename not in {LOCK_NAME, SIGNATURE_NAME, PUBLIC_KEY_NAME}
        }
    return preview, _content_digest(payload)


def _content_digest(payload: dict[str, bytes]) -> str:
    content = {
        path: hashlib.sha256(value).hexdigest()
        for path, value in sorted(payload.items())
    }
    return hashlib.sha256(canonical_json_bytes(content)).hexdigest()


def _package_row_by_id(index: dict, package_id: str) -> dict | None:
    return next((row for row in index.get("packages", []) if row.get("id") == package_id), None)


def _atomic_json(path: Path, value: dict) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def sync_bundled_skills(
    *,
    check_only: bool = False,
    bump: str = "patch",
    signing_key: Path | None = None,
    repository_root: Path = ROOT,
    resource_root: Path = RESOURCE_ROOT,
    sources: tuple[str, ...] = bundles.SOURCES,
    app_version: str | None = None,
) -> dict:
    if bump not in {"patch", "minor", "major"}:
        raise ValueError("--bump must be patch, minor, or major.")
    index_path = resource_root / "index.json"
    original_index = json.loads(index_path.read_text(encoding="utf-8")) if index_path.is_file() else {"packages": []}
    if not isinstance(original_index.get("packages"), list):
        raise ValueError("Bundled Skill index must contain a packages array.")
    app_version = app_version or (repository_root / "VERSION").read_text(encoding="utf-8").strip()

    if check_only:
        with tempfile.TemporaryDirectory(prefix="vrcforge-skill-check-") as temporary:
            service = SkillPackageService(Path(temporary) / "store", vrcforge_version=app_version)
            problems = []
            for relative in sources:
                _staged, manifest, _payload, current_digest = _prepared_source(
                    service, repository_root, Path(temporary) / "sources", relative
                )
                row = _package_row_by_id(original_index, manifest["id"])
                if row is None:
                    problems.append({"id": manifest["id"], "reason": "missing-index-entry"})
                    continue
                try:
                    package_path = _indexed_package_path(resource_root, row, manifest["id"])
                except ValueError:
                    problems.append({"id": manifest["id"], "reason": "unsafe-index-filename"})
                    continue
                assert package_path is not None
                if not package_path.is_file():
                    problems.append({"id": manifest["id"], "reason": "missing-package"})
                    continue
                try:
                    preview, packaged_digest = _signed_content(service, package_path)
                except Exception as exc:
                    problems.append({"id": manifest["id"], "reason": "invalid-package", "detail": str(exc)})
                    continue
                if preview.manifest["id"] != manifest["id"] or preview.manifest["version"] != row.get("version"):
                    problems.append({"id": manifest["id"], "reason": "index-package-mismatch"})
                if current_digest != packaged_digest:
                    problems.append({
                        "id": manifest["id"], "reason": "source-package-drift",
                        "sourceVersion": manifest["version"], "packageVersion": preview.manifest["version"],
                    })
            return {"ok": not problems, "checkOnly": True, "checked": len(sources), "problems": problems}

    if signing_key is None:
        configured = os.environ.get("VRCFORGE_SKILL_SIGNING_KEY_PATH")
        if configured:
            signing_key = Path(configured)
        else:
            local_app_data = os.environ.get("LOCALAPPDATA")
            if not local_app_data:
                raise ValueError("An existing official Ed25519 key is required. Set VRCFORGE_SKILL_SIGNING_KEY_PATH.")
            signing_key = Path(local_app_data) / "VRCForge" / "agentic-app" / "signing" / "official-skill-signing.pem"
    if not signing_key.is_file():
        raise ValueError("The existing official Ed25519 key is required. No new signing key is generated.")

    changed: list[dict] = []
    next_rows = list(original_index["packages"])
    staged_source_versions: list[tuple[Path, dict]] = []
    old_archives_to_retire: list[tuple[Path, str]] = []
    preserved: list[dict] = []
    with tempfile.TemporaryDirectory(prefix="vrcforge-skill-sync-") as temporary:
        temp_root = Path(temporary)
        service = SkillPackageService(temp_root / "store", vrcforge_version=app_version)
        pair = service._load_private_key(signing_key)
        signer_fingerprint = hashlib.sha256(
            pair.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        ).hexdigest()
        prepared = []
        # Preflight every indexed package and the signing identity before building or
        # publishing any candidate. A bad later signer must not leave earlier rows
        # partially released.
        for relative in sources:
            source = repository_root / relative
            staged, manifest, source_payload, source_digest = _prepared_source(
                service, repository_root, temp_root / "sources", relative
            )
            manifest_path = staged / MANIFEST_NAME
            row = _package_row_by_id(original_index, manifest["id"])
            old_preview = None
            old_path = _indexed_package_path(resource_root, row, manifest["id"])
            old_digest = None
            if old_path is not None and old_path.is_file():
                old_preview, old_digest = _signed_content(service, old_path)
                if old_preview.manifest["id"] != manifest["id"]:
                    raise ValueError(f"Bundled index identity mismatch for {manifest['id']}.")
                if old_preview.signer_fingerprint != signer_fingerprint:
                    raise ValueError(f"Refusing to replace {manifest['id']} with a different or unsigned signing identity.")
            source_version = str(manifest["version"])
            target_version = source_version
            if old_preview is not None and source_digest != old_digest:
                bumped = _bump_version(str(old_preview.manifest["version"]), bump)
                if _compare_semver(source_version, bumped) < 0:
                    target_version = bumped
                    manifest["version"] = target_version
                    source_payload[MANIFEST_NAME] = canonical_json_bytes(manifest)
                    manifest_path.write_bytes(source_payload[MANIFEST_NAME] + b"\n")
                    source_digest = _content_digest(source_payload)
            target_name = f"{Path(relative).name}-{target_version}.vsk"
            target_path = resource_root / target_name
            if os.path.lexists(target_path) and target_path != old_path:
                raise ValueError(f"Refusing to overwrite an unindexed bundled archive: {target_name}.")
            already_current = old_path is not None and old_path == target_path and old_digest == source_digest
            prepared.append({
                "source": source, "staged": staged,
                "manifest": manifest, "source_digest": source_digest,
                "target_version": target_version, "target_path": target_path,
                "already_current": already_current, "old_path": old_path,
                "old_file_digest": old_preview.package_sha256 if old_preview is not None else None,
            })
            index_row = {
                **(row or {}), "id": manifest["id"],
                "version": target_version, "file": target_name,
            }
            index_position = next((i for i, item in enumerate(next_rows) if item.get("id") == manifest["id"]), None)
            if index_position is None:
                next_rows.append(index_row)
            else:
                next_rows[index_position] = index_row

        resource_root.mkdir(parents=True, exist_ok=True)
        # Candidates live beside their destinations so os.replace remains an atomic
        # same-volume rename on Windows and other filesystems.
        with tempfile.TemporaryDirectory(prefix=".sync-bundled-skills-", dir=resource_root) as publish_temp:
            publish_root = Path(publish_temp)
            candidates = []
            for item in prepared:
                if item["already_current"]:
                    continue
                target_path = item["target_path"]
                candidate = publish_root / target_path.name
                service.export_release(item["staged"], candidate, pair, overwrite=False)
                verified, candidate_digest = _signed_content(service, candidate)
                # The canonical manifest, including id and version, is part of the content digest.
                if verified.signer_fingerprint != signer_fingerprint or candidate_digest != item["source_digest"]:
                    raise ValueError(f"Signed package readback failed for {item['manifest']['id']}.")
                candidates.append((candidate, target_path, item))

            # All signing and readback checks have passed before the first published
            # package is replaced.
            for candidate, target_path, item in candidates:
                os.replace(candidate, target_path)
                if item["old_path"] is not None and item["old_path"] != target_path:
                    old_digest = item["old_file_digest"]
                    if old_digest:
                        old_archives_to_retire.append((item["old_path"], old_digest))
                source_manifest_path = item["source"] / MANIFEST_NAME
                source_manifest = json.loads(source_manifest_path.read_text(encoding="utf-8"))
                if source_manifest.get("version") != item["target_version"]:
                    source_manifest["version"] = item["target_version"]
                    staged_source_versions.append((source_manifest_path, source_manifest))
                changed.append({
                    "id": item["manifest"]["id"],
                    "version": item["target_version"],
                    "file": target_path.name,
                })
        for path, manifest in staged_source_versions:
            _atomic_json(path, manifest)
    next_index = {**original_index, "packages": next_rows}
    if next_index != original_index:
        resource_root.mkdir(parents=True, exist_ok=True)
        _atomic_json(index_path, next_index)
    retired = []
    for old_path, expected_digest in old_archives_to_retire:
        if old_path.is_file() and hashlib.sha256(old_path.read_bytes()).hexdigest() == expected_digest:
            old_path.unlink()
            retired.append(old_path.name)
        else:
            preserved.append({"file": old_path.name, "reason": "indexed-archive-changed-before-retirement"})
    return {
        "ok": True, "checkOnly": False, "changed": changed,
        "unchanged": len(sources) - len(changed), "retiredFiles": retired,
        "preservedFiles": preserved,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Read sources and signed package contents without writing or loading a signing key.")
    parser.add_argument("--bump", choices=("patch", "minor", "major"), default="patch")
    parser.add_argument("--signing-key", type=Path, help="Existing official Ed25519 private key. No key is generated.")
    args = parser.parse_args(argv)
    try:
        result = sync_bundled_skills(check_only=args.check, bump=args.bump, signing_key=args.signing_key)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
