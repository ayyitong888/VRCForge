"""UnityPackage archive member identities and inspection receipts."""

import hashlib
import os
import re
import shutil
import stat
import tarfile
import tempfile
from collections.abc import Iterable
from pathlib import Path, PurePosixPath
from typing import Any

from backend.diagnostics.tool_receipt import diagnostic_receipt


UNITY_IMPORT_CODE_PAYLOAD_SUFFIXES = {
    ".boo",
    ".bundle",
    ".cs",
    ".dll",
    ".dylib",
    ".js",
    ".rsp",
    ".so",
    # Assembly definitions and references can cause Unity editor/runtime
    # callbacks to load or compile code during package import. They therefore
    # need the same full-project checkpoint treatment as executable payloads.
    ".asmdef",
    ".asmref",
}


def import_target_facts(
    project_root: Path | None, expected_asset_paths: list[str], *, embedded_only: bool,
) -> dict[str, Any]:
    """Distinguish existing directories, files and sidecars during the original target scan."""
    existing_target_paths: list[str] = []
    overwrite_files: list[str] = []
    existing_directories = 0
    targets_checked = project_root is not None
    if project_root is not None:
        for asset_path in expected_asset_paths:
            existing = False
            for name in (asset_path, asset_path + ".meta"):
                try:
                    mode = os.lstat(project_root / name).st_mode
                except FileNotFoundError:
                    continue
                except OSError:
                    targets_checked = False
                    continue
                if stat.S_ISDIR(mode):
                    if embedded_only and name == asset_path:
                        continue
                    existing_directories += 1
                elif stat.S_ISREG(mode):
                    overwrite_files.append(name)
                else:
                    targets_checked = False
                existing = True
            if existing:
                existing_target_paths.append(asset_path)

    return {
        "targetAbsenceChecked": targets_checked,
        "existingTargetPathCount": len(existing_target_paths),
        "existingTargetPaths": existing_target_paths if embedded_only else existing_target_paths[:32],
        "overwriteFiles": overwrite_files if targets_checked else None,
        "existingDirectoryCount": existing_directories,
    }


def import_checkpoint_file_count(
    project_root: Path | None,
    expected_asset_paths: list[str],
    folder_asset_paths: set[str],
    *,
    embedded_only: bool,
) -> int:
    """Count imported files, sidecars, and metadata for newly-created parent folders."""
    package_roots = embedded_package_roots(expected_asset_paths) if embedded_only else set()
    checkpoint_files: set[str] = set()
    for name in expected_asset_paths:
        if name not in folder_asset_paths:
            checkpoint_files.add(name)
        if name not in package_roots:
            checkpoint_files.add(name if name.endswith(".meta") else name + ".meta")
        parent = Path(name).parent
        while len(parent.parts) > 1:
            parent_name = parent.as_posix()
            parent_exists = bool(project_root and (project_root / parent_name).is_dir())
            if not parent_exists and parent_name not in package_roots:
                checkpoint_files.add(parent_name + ".meta")
            parent = parent.parent
    return len(checkpoint_files)


def unitypackage_import_space_facts(
    project_root: Path | None,
    archive_tar_bytes: list[int],
    *,
    extra_temporary_bytes: int = 0,
) -> dict[str, Any]:
    """Stage one expanded archive and its repacked copy while retaining all imported files."""
    def available_bytes(root: Path) -> int | None:
        try:
            return shutil.disk_usage(root).free
        except OSError:
            return None

    temporary_root = Path(tempfile.gettempdir()).resolve()
    temporary_required = max(archive_tar_bytes, default=0) * 2 + extra_temporary_bytes
    target_required = sum(archive_tar_bytes)
    same_volume = project_root is not None and temporary_root.drive.casefold() == project_root.resolve().drive.casefold()
    shared_required = temporary_required + target_required if same_volume else None
    temporary_free = available_bytes(temporary_root)
    target_free = temporary_free if same_volume else None
    if project_root is not None and not same_volume:
        target_free = available_bytes(project_root)
    ready = (temporary_free is None or temporary_free >= (shared_required or temporary_required)) and (
        target_free is None or target_free >= target_required
    )
    return {
        "ready": ready, "temporaryRequiredBytes": temporary_required, "temporaryAvailableBytes": temporary_free,
        "targetRequiredBytes": target_required, "targetAvailableBytes": target_free,
        "sharedVolumeRequiredBytes": shared_required,
    }


def prepared_import_summary(plan: dict[str, Any], queue: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Use only the final, deduplicated destinations of the prepared import."""
    paths = plan["expectedAssetPaths"]
    if queue is None:
        # prepare_loose_import has bound every destination to a create-new copy.
        files = paths
        roots = [plan["targetFolder"]]
        overwrites = []
        directory_count = 0
    else:
        folders = set()
        for item in queue:
            if not isinstance(item.get("folderAssetPaths"), list):
                return {"missing": "folderAssetPaths"}
            folders.update(item["folderAssetPaths"])
        files = [path for path in paths if path not in folders]
        destinations = folders | {path.rsplit("/", 1)[0] for path in files}
        roots = sorted((path for path in destinations
                        if not any(str(parent) in destinations for parent in PurePosixPath(path).parents)),
                       key=str.casefold)
        facts = plan.get("riskFacts") or {}
        overwrites = facts.get("overwriteFiles") if facts.get("targetAbsenceChecked") else None
        directory_count = facts.get("existingDirectoryCount")
    summary = {
        "targetFolders": roots,
        "fileCount": len(files),
        "codePayloadPaths": [path for path in files if PurePosixPath(path).suffix.casefold() in UNITY_IMPORT_CODE_PAYLOAD_SUFFIXES],
    }
    if not isinstance(overwrites, list):
        return {**summary, "missing": "existingTargets"}
    summary["overwriteFiles"] = overwrites
    if directory_count:
        summary["existingDirectoryCount"] = directory_count
    return summary


def embedded_package_roots(paths: Iterable[str]) -> set[str]:
    """A package owns a directory only when its root manifest is part of the import."""
    return {path.rsplit("/", 1)[0] for path in paths if isinstance(path, str)
            and re.fullmatch(r"Packages/[a-z0-9][a-z0-9._-]*/package\.json", path)
            and not path.split("/")[1].endswith(".json")}


def is_import_destination(path: str, embedded_roots: set[str]) -> bool:
    if not isinstance(path, str) or any(c in path for c in ("\\", ":", "\x00")):
        return False
    parts = path.split("/")
    if len(parts) < 2 or any(part in {"", ".", ".."} for part in parts):
        return False
    return parts[0] == "Assets" or "/".join(parts[:2]) in embedded_roots


def approved_member_hashes(package, expected_digest, expected_paths):
    """Map tar payloads (including original metadata) to approved disk paths."""
    groups = {}
    with package.open("rb") as source:
        before = os.fstat(source.fileno())
        if hashlib.file_digest(source, "sha256").hexdigest() != expected_digest:
            raise ValueError(f"Import source differs from its approved SHA-256: {package}")
        source.seek(0)
        with tarfile.open(fileobj=source, mode="r|*") as archive:
            for member in archive:
                parts = unitypackage_member_parts(member.name)
                if not member.isfile() or not parts or parts[1] not in {"pathname", "asset", "asset.meta"}:
                    continue
                group, leaf = parts
                row = groups.setdefault(group, {})
                if leaf in row:
                    raise ValueError(f"Duplicate package member: {member.name}")
                with archive.extractfile(member) as stream:
                    row[leaf] = (stream.read(32769).decode("utf-8").rstrip("\r\n") if leaf == "pathname"
                                 else hashlib.file_digest(stream, "sha256").hexdigest())
        after = os.fstat(source.fileno())
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise ValueError(f"Import source changed during the read: {package}")
    names = [row.get("pathname") for row in groups.values()]
    if len(names) != len(expected_paths) or set(names) != set(expected_paths):
        raise ValueError("Archive paths differ from the approved file and directory inventory.")
    files = {}
    for row in groups.values():
        for leaf, suffix in (("asset", ""), ("asset.meta", ".meta")):
            if leaf in row:
                key = row["pathname"] + suffix
                if key in files:
                    raise ValueError(f"Conflicting archive outputs: {key}")
                files[key] = row[leaf]
    return files


def unitypackage_member_parts(member_name: str) -> tuple[str, str] | None:
    """Return the GUID and leaf name for a UnityPackage file member.

    Unity's exporter prefixes tar members with ``./``. Remove only that one
    leading current-directory component; retain and reject any remaining dot,
    parent, empty, or nested components instead of normalizing traversal.
    """
    normalized = str(member_name).replace("\\", "/")
    if normalized.startswith("./"):
        normalized = normalized[2:]
    parts = normalized.split("/")
    if len(parts) != 2 or any(part in {"", ".", ".."} for part in parts):
        return None
    return parts[0], parts[1]


def import_diagnostics(inspection: dict, decision: dict, *, plan=None) -> dict:
    exceptions = []
    inferred = []
    for package in inspection.get("unityPackages", []):
        exceptions.extend(dict(row, packagePath=package["path"]) for field in ("missingPayloadEntries", "invalidPathnames")
                          for row in package.get(field, []))
        inferred.extend(package.get("inferredPackageRoots", []))
    facts = {"source": inspection.get("source"), "exceptionItems": exceptions}
    if "sourceRead" in inspection:
        facts["sourceRead"] = inspection["sourceRead"]
    if "error" in inspection:
        facts["error"] = inspection["error"]
    if plan:
        facts["projectPath"] = plan.get("projectPath")
        for name in (plan.get("riskFacts") or {}).get("existingTargetPaths", []):
            exceptions.append({"existingTargetPath": name})
        exceptions.extend(plan.get("unsupportedImportTargets", []))
    return diagnostic_receipt(facts, {**decision, "inferredPackageRoots": inferred,
                                     "warnings": (plan or inspection).get("warnings", [])})


def is_safe_unitypackage_pathname(name: str) -> bool:
    normalized = name.replace("\\", "/").strip()
    if not normalized or "\x00" in normalized or normalized.startswith("/"):
        return False
    if len(normalized) >= 2 and normalized[1] == ":":
        return False
    return all(part not in {".", ".."} for part in normalized.split("/"))


def package_pathname_evidence(package: dict[str, Any]) -> list[Any]:
    """Return complete pathname evidence, with a legacy receipt fallback."""
    evidence = package.get("pathnamesEvidence")
    if isinstance(evidence, list):
        return evidence
    legacy = package.get("pathnames")
    return legacy if isinstance(legacy, list) else []


def direct_unitypackage_preview(item: dict[str, Any]) -> dict[str, Any]:
    estimated_tar_bytes = item.get("archiveTarBytes")
    preview = {"estimatedTarBytes": estimated_tar_bytes} if type(estimated_tar_bytes) is int and estimated_tar_bytes > 0 else {}
    if item.get("materializationIndex") is not None or not item.get("packageSource"):
        return preview
    source = item["packageSource"]
    return {
        **preview,
        "expectedSize": source["size"],
        "expectedMtimeUnixTicks": source["mtimeNs"] // 100,
        "expectedSha256": source["sha256"],
    }

def build_unitypackage_import_risk_facts(
    inspection: dict[str, Any],
    *,
    project_root: Path | None,
    expected_asset_paths: list[str],
    folder_asset_paths: list[str] | None = None,
    plan_kind: str,
    import_queue_count: int,
) -> dict[str, Any]:
    """Classify only effects that the prepared Unity import will trigger automatically."""

    packages = [
        package
        for package in inspection.get("unityPackages") or []
        if isinstance(package, dict)
    ]
    pathname_items = [
        item
        for package in packages
        for item in package_pathname_evidence(package)
        if isinstance(item, dict)
    ]
    pathnames = [
        str(item.get("path") or "").replace("\\", "/").strip("/")
        for item in pathname_items
        if str(item.get("path") or "").strip()
    ]
    evidence_complete = bool(packages) and all(
        package.get("pathnamesEvidenceComplete") is True for package in packages
    )
    summary = inspection.get("summary") if isinstance(inspection.get("summary"), dict) else {}
    unsafe_pathname_count = int(summary.get("unsafePathnameCount") or 0)
    code_payload_paths = [
        path
        for path in pathnames
        if Path(path).suffix.casefold() in UNITY_IMPORT_CODE_PAYLOAD_SUFFIXES
    ]
    project_settings_paths = [
        path for path in pathnames if path.casefold().startswith("projectsettings/")
    ]
    packages_paths = [
        path for path in pathnames if path.casefold().startswith("packages/")
    ]
    unsupported_paths = [
        path
        for path in pathnames
        if not path.casefold().startswith("assets/")
        and path not in project_settings_paths
        and path not in packages_paths
    ]

    embedded_only = bool(embedded_package_roots(expected_asset_paths)) and all(
        path.startswith("Packages/") for path in expected_asset_paths)
    targets = import_target_facts(project_root, expected_asset_paths, embedded_only=embedded_only)
    checkpoint_file_count = import_checkpoint_file_count(
        project_root, expected_asset_paths, set(folder_asset_paths or ()), embedded_only=embedded_only,
    )

    reason_codes: list[str] = []
    if not evidence_complete:
        reason_codes.append("pathname_evidence_incomplete")
    if unsafe_pathname_count:
        reason_codes.append("unsafe_pathname")
    if project_settings_paths:
        reason_codes.append("project_settings_write")
    if packages_paths:
        reason_codes.append("packages_write")
    if unsupported_paths:
        reason_codes.append("unsupported_project_path")
    if targets["existingTargetPathCount"]:
        reason_codes.append("existing_asset_overwrite")
    code_bearing_package = bool(code_payload_paths)
    if code_bearing_package:
        # A pathname list cannot prove the write footprint of import callbacks
        # or compilation side effects. The checkpoint dispatcher must select
        # the established full-project snapshot path for this package.
        reason_codes.append("embedded_package_additions" if embedded_only else "code_bearing_package_requires_full_project_checkpoint")
    large_import = checkpoint_file_count > 4096
    if large_import:
        reason_codes.append("large_import_requires_full_project_checkpoint")
    if not targets["targetAbsenceChecked"]:
        reason_codes.append("target_absence_unverified")
    if plan_kind != "unitypackage_import" or import_queue_count != 1:
        reason_codes.append("multi_or_materialized_import")

    medium_eligible = not reason_codes
    return {
        "schema": "vrcforge.outfit_import_risk_facts.v1",
        "pathnameEvidenceComplete": evidence_complete,
        "pathnameCount": len(pathnames),
        "unsafePathnameCount": unsafe_pathname_count,
        "codePayloadCount": len(code_payload_paths),
        "codePayloadPaths": code_payload_paths[:32],
        "codeBearingPackage": code_bearing_package,
        "fullProjectCheckpointRequired": (code_bearing_package and not embedded_only) or large_import,
        "estimatedCheckpointFileCount": checkpoint_file_count,
        "checkpointScope": "full_project" if (code_bearing_package and not embedded_only) or large_import else "embedded_package_additions" if embedded_only else "exact_assets",
        "automaticCodeExecutionPlanned": False,
        "projectSettingsPathCount": len(project_settings_paths),
        "packagesPathCount": len(packages_paths),
        "unsupportedProjectPathCount": len(unsupported_paths),
        **targets,
        "deleteRequested": False,
        "importQueueCount": import_queue_count,
        "mediumEligible": medium_eligible,
        "recommendedRiskLevel": "medium" if medium_eligible else "high",
        "reasonCodes": reason_codes,
    }
