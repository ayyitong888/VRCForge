from __future__ import annotations

import os
import stat
from collections.abc import Iterable
from pathlib import Path
from typing import Any


def matches_saved_path(saved: object, current: str | Path) -> bool:
    """Compare a stored path string using host path rules, without resolving links."""
    return isinstance(saved, str) and bool(saved and current) and Path(saved) == Path(current)


def strip_url_query_fragment(value: str) -> str:
    return str(value or "").split("?", 1)[0].split("#", 1)[0]


def user_state_dir(config_path: Path) -> Path:
    if config_path.parent.name.lower() == "config":
        return config_path.parent.parent
    user_data_dir = os.environ.get("VRCFORGE_USER_DATA_DIR", "").strip()
    return Path(user_data_dir) if user_data_dir else config_path.parent


def user_constraints_path(config_path: Path) -> Path:
    return user_state_dir(config_path) / "AGENTS.md"


def path_is_reparse_or_link(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        attributes = getattr(path.lstat(), "st_file_attributes", 0)
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        return bool(reparse_flag and attributes & reparse_flag)
    except OSError:
        return True


_SENSITIVE_NAMES = {
    ".env",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "agent_gateway.json",
    "app-session-token",
    "credentials.json",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
    "id_rsa",
}
_SAFE_ENV_SUFFIXES = {".example", ".sample", ".template"}


def is_link_or_junction(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        is_junction = getattr(path, "is_junction", None)
        return bool(is_junction and is_junction())
    except OSError:
        return True


def _lexical_absolute(value: str | Path) -> Path:
    return Path(os.path.abspath(os.path.expanduser(str(value))))


def authorized_path(value: str | Path, allowed_roots: Iterable[str | Path]) -> Path:
    roots = [item for item in allowed_roots if str(item or "").strip()]
    if not roots:
        raise PermissionError("an authorized root is required")
    raw_value = Path(value)
    if not raw_value.is_absolute():
        existing_roots = [
            _lexical_absolute(item)
            for item in roots
            if _lexical_absolute(item).exists()
        ]
        if len(existing_roots) != 1:
            raise PermissionError("relative path requires exactly one authorized root; scope is ambiguous")
        base = existing_roots[0]
        # An exact-file grant remains exact, but its filename is relative to
        # its containing directory. The authorization loop below still rejects
        # siblings; this does not turn the parent into an authorized root.
        if base.is_file():
            base = base.parent
        candidate_lexical = _lexical_absolute(base / raw_value)
    else:
        candidate_lexical = _lexical_absolute(value)

    if any(part.casefold() == ".vrcforge" for part in candidate_lexical.parts):
        raise PermissionError(".vrcforge internal path is not readable by the General Agent")

    for raw_root in roots:
        root_lexical = _lexical_absolute(raw_root)
        if not root_lexical.exists():
            continue
        try:
            relative = candidate_lexical.relative_to(root_lexical)
        except ValueError:
            continue
        if not candidate_lexical.exists():
            raise FileNotFoundError(
                f"Path does not exist: {candidate_lexical}. "
                "Use find_files or list_directory to locate an existing path before retrying."
            )
        current = root_lexical
        if is_link_or_junction(current):
            raise PermissionError(f"authorized root is a link or reparse point: {root_lexical}")
        for part in relative.parts:
            current = current / part
            if is_link_or_junction(current):
                raise PermissionError(f"path crosses a link or reparse point: {current}")
        try:
            resolved_root = root_lexical.resolve(strict=True)
            resolved_candidate = candidate_lexical.resolve(strict=True)
            resolved_candidate.relative_to(resolved_root)
        except (OSError, RuntimeError, ValueError):
            raise PermissionError(f"path escapes its authorized root: {candidate_lexical}")
        return resolved_candidate
    raise PermissionError(
        f"path is outside every authorized root: {candidate_lexical}. "
        "Use a path within an authorized root, or ask the user to authorize this location."
    )


def is_sensitive_file(path: Path) -> bool:
    lowered = path.name.casefold()
    if lowered in _SENSITIVE_NAMES:
        return True
    if lowered.startswith(".env.") and not any(lowered.endswith(suffix) for suffix in _SAFE_ENV_SUFFIXES):
        return True
    return False


def stat_identity(path: Path, *, kind: str) -> dict[str, Any]:
    try:
        metadata = path.stat()
    except OSError as exc:
        raise ValueError(f"{kind} is unavailable: {path}") from exc
    attributes = int(getattr(metadata, "st_file_attributes", 0) or 0)
    if kind.endswith("directory") and not stat.S_ISDIR(metadata.st_mode):
        raise ValueError(f"{kind} is not a directory: {path}")
    if kind.endswith("file") and not stat.S_ISREG(metadata.st_mode):
        raise ValueError(f"{kind} is not a regular file: {path}")
    identity = {
        "path": os.path.abspath(path),
        "device": int(metadata.st_dev),
        "inode": int(metadata.st_ino),
        "attributes": attributes,
    }
    # A directory's mtime changes when a sibling is created.  Its object
    # identity, not its mutable listing timestamp, is the approval boundary.
    if kind.endswith("file"):
        identity["size"] = int(metadata.st_size)
        identity["mtimeNs"] = int(metadata.st_mtime_ns)
    return identity
