"""Settings for the backend's startup-selected data root."""
from __future__ import annotations

import os
from pathlib import Path
from threading import RLock
from typing import Any

import vrcforge_runtime_paths as paths
from data_root_migration import MARKER_NAME, runtime_data_items


_SETTINGS_LOCK = RLock()


def data_root_settings_status(log_dir: Path) -> dict[str, Any]:
    saved, pending = paths.saved_data_root()
    requested = pending or saved
    managed = paths.data_root_managed_by_environment()
    restart_required = not managed and requested is not None and requested != paths.DATA_DIR
    return {
        "path": str(paths.DATA_DIR),
        "writable": paths.data_dir_writable(),
        "inProgramFiles": paths.is_under_program_files(paths.DATA_DIR),
        "migrated": (paths.DATA_DIR / MARKER_NAME).exists(),
        "logPath": str(log_dir),
        "environmentManaged": managed,
        "pendingPath": str(requested) if restart_required else "",
        "startupError": paths.DATA_ROOT_STARTUP_ERROR if pending is not None else "",
        "split": paths.data_root_split(),
    }


def _validate_target(raw: str) -> tuple[Path | None, str]:
    if not raw.strip():
        return None, "data root path is required"
    target = Path(raw.strip()).expanduser()
    if not target.is_absolute():
        return None, "data root path must be absolute"
    target = target.resolve()
    if paths.is_under_program_files(target):
        return None, "data root must not be under Program Files"
    if target.exists() and not target.is_dir():
        return None, "data root path is not a directory"
    probe = target
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    if not os.access(probe, os.W_OK):
        return None, "data root directory is not writable"
    return target, ""


def update_data_root_settings(raw: str, log_dir: Path, *, adopt_existing: bool = False) -> dict[str, Any]:
    with _SETTINGS_LOCK:
        try:
            target, error = _validate_target(raw)
            if target is None:
                return {"ok": False, "errors": [error]}
            if paths.data_root_managed_by_environment():
                return {"ok": False, "errors": ["data root is managed by the startup environment"]}

            current = paths.DATA_DIR
            split = paths.data_root_split()
            if target == current and not adopt_existing:
                # Cancels a staged change. With a legacy split, keeping the
                # active path does not dismiss the evidence or change either root.
                if split is None or paths.saved_data_root()[1] is not None:
                    paths.store_data_root(current)
            elif current in target.parents or target in current.parents:
                return {"ok": False, "errors": ["data root directories overlap"]}
            elif adopt_existing:
                if not split or split["targetPath"] != str(target) or not runtime_data_items(target):
                    return {"ok": False, "errors": ["review the detected data root split before adopting a directory"]}
                # The user confirms the merge outside the application. Only
                # persist their selection, without touching either data tree.
                origin = paths.legacy_migration_origin(target)
                paths.store_data_root(target, previous=(current, origin) if origin is not None else (current,))
            else:
                if split:
                    return {"ok": False, "errors": ["review the detected data root split before changing directories"]}
                conflicts = [name for name in runtime_data_items(current)
                             if (target / name).exists() or (target / name).is_symlink()]
                if conflicts:
                    return {"ok": False, "errors": ["destination already contains: " + ", ".join(conflicts)]}
                paths.store_data_root(current, target)
        except (OSError, ValueError):
            return {"ok": False, "errors": ["unable to save the data root setting"]}
        return {"ok": True, "errors": [], "migrated": [], "dataRoot": data_root_settings_status(log_dir)}
