"""UnityPackage archive member identities and inspection receipts."""

import hashlib
import os
import re
import tarfile
from collections.abc import Iterable

from backend.diagnostics.tool_receipt import diagnostic_receipt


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
