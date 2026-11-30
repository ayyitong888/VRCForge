from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

from atomic_file_replace import replace_with_retry
from data_root_migration import MARKER_NAME, MARKER_SCHEMA, copy_runtime_data_for_switch, runtime_data_items

DEFAULT_SETTINGS_PATH = Path(".gemini/settings.json")


def resolve_runtime_path(env_name: str, default: Path) -> Path:
    value = os.environ.get(env_name, "").strip()
    if not value:
        return default.resolve()
    return Path(value).expanduser().resolve()


def default_runtime_root() -> Path:
    if getattr(sys, "frozen", False):
        executable = Path(sys.executable).resolve()
        if executable.parent.name.lower() == "backend":
            return executable.parent.parent
        return executable.parent
    return Path(__file__).resolve().parent


def default_user_data_root() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        return Path(local_app_data).expanduser() / "VRCForge" / "agentic-app"
    return default_runtime_root()


def _read_registry_data_dir() -> str | None:
    """Read the configured data dir from HKCU\\Software\\VRCForge\\DataDir.

    Returns None on any read failure (missing key/value, wrong type, blank).
    """
    try:
        import winreg
    except ImportError:  # pragma: no cover - VRCForge targets Windows
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\VRCForge") as key:
            value, _ = winreg.QueryValueEx(key, "DataDir")
    except OSError:
        return None
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def is_under_program_files(path: Path) -> bool:
    """True when `path` lies under %ProgramFiles% or %ProgramFiles(x86)%.

    Case-insensitive prefix containment via pathlib relative_to.
    """
    target = path.resolve()
    for env_name in ("ProgramFiles", "ProgramFiles(x86)"):
        raw = os.environ.get(env_name, "").strip()
        if not raw:
            continue
        base = Path(raw).expanduser().resolve()
        try:
            target.relative_to(base)
        except ValueError:
            continue
        return True
    return False


ROOT_DIR = resolve_runtime_path("VRCFORGE_APP_DIR", default_runtime_root())
PORTABLE_MODE = bool(getattr(sys, "frozen", False)) or any(
    os.environ.get(name, "").strip()
    for name in (
        "VRCFORGE_APP_DIR",
        "VRCFORGE_USER_DATA_DIR",
        "VRCFORGE_CONFIG_DIR",
        "VRCFORGE_CONFIG_PATH",
        "VRCFORGE_LOG_DIR",
        "VRCFORGE_ARTIFACTS_DIR",
        "VRCFORGE_DASHBOARD_DIR",
        "VRCFORGE_SETTINGS_PATH",
    )
)
USER_DATA_DIR = resolve_runtime_path("VRCFORGE_USER_DATA_DIR", default_user_data_root())
CONFIG_DIR = resolve_runtime_path("VRCFORGE_CONFIG_DIR", USER_DATA_DIR / "config")
RUNTIME_SETTINGS_PATH = resolve_runtime_path(
    "VRCFORGE_SETTINGS_PATH",
    CONFIG_DIR / "settings.json" if PORTABLE_MODE else ROOT_DIR / DEFAULT_SETTINGS_PATH,
)


def _legacy_default_data_dir() -> Path:
    if is_under_program_files(ROOT_DIR):
        return default_user_data_root().resolve()
    return (ROOT_DIR / "data").resolve()


def data_root_managed_by_environment() -> bool:
    return any(os.environ.get(name, "").strip()
               for name in ("VRCFORGE_DATA_DIR", "VRCFORGE_LOG_DIR", "VRCFORGE_ARTIFACTS_DIR"))


def _read_json_object(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _absolute_path(value: object) -> Path | None:
    if isinstance(value, str) and value.strip():
        path = Path(value.strip()).expanduser()
        if path.is_absolute():
            try:
                return path.resolve()
            except (OSError, RuntimeError, ValueError):
                return None
    return None


def saved_data_root() -> tuple[Path | None, Path | None]:
    saved = _read_json_object(CONFIG_DIR / "data-root.json")
    return _absolute_path(saved.get("path")), _absolute_path(saved.get("pendingPath"))


def store_data_root(active: Path, pending: Path | None = None, *, previous: tuple[Path, ...] = ()) -> None:
    target = CONFIG_DIR / "data-root.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    record = {"path": str(active)}
    if pending is not None:
        record["pendingPath"] = str(pending)
    remembered = _read_json_object(target).get("previousPaths", [])
    previous_paths = [_absolute_path(value) for value in remembered] if isinstance(remembered, list) else []
    origins = [str(path) for path in dict.fromkeys((*previous_paths, *previous)) if path is not None and path != active]
    if origins:
        record["previousPaths"] = origins
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".data-root-", delete=False, mode="w",
                                         encoding="utf-8") as handle:
            temporary = Path(handle.name)
            json.dump(record, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        replace_with_retry(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def resolve_data_dir() -> Path:
    """Resolve the active root from this profile's saved setting."""
    value = os.environ.get("VRCFORGE_DATA_DIR", "").strip()
    if value:
        return Path(value).expanduser().resolve()
    active, _ = saved_data_root()
    if active is not None:
        return active
    if os.environ.get("VRCFORGE_TAURI_PID", "").strip():
        # This is also where older desktop launches wrote logs and artifacts.
        return USER_DATA_DIR
    if not PORTABLE_MODE:
        legacy_path = _absolute_path(_read_registry_data_dir())
        if legacy_path is not None:
            return legacy_path
    return _legacy_default_data_dir()


DATA_DIR = resolve_data_dir()
DATA_ROOT_STARTUP_ERROR = ""


def activate_pending_data_root() -> None:
    """Run once before the backend opens runtime databases or log files."""
    global DATA_DIR, DATA_ROOT_STARTUP_ERROR
    active, pending = saved_data_root()
    if active is None or pending is None or data_root_managed_by_environment():
        return
    try:
        copy_runtime_data_for_switch(active, pending)
        store_data_root(pending, previous=(active,))
    except (OSError, ValueError) as exc:
        DATA_ROOT_STARTUP_ERROR = str(exc)
        return
    DATA_DIR = pending
    DATA_ROOT_STARTUP_ERROR = ""


def rebase_migrated_archive(archive_path: Path, store_root: Path) -> Path:
    """Use the copy at the active default store for a recorded prior data root."""
    if not store_root.is_relative_to(DATA_DIR):
        return archive_path
    previous = _read_json_object(CONFIG_DIR / "data-root.json").get("previousPaths", [])
    if not isinstance(previous, list):
        return archive_path
    relative_store = store_root.relative_to(DATA_DIR)
    for value in previous:
        origin = _absolute_path(value)
        if origin is None:
            continue
        old_store = origin / relative_store
        if archive_path.is_relative_to(old_store):
            destination = (store_root / archive_path.relative_to(old_store)).resolve()
            if destination.is_relative_to(store_root) and destination.is_file():
                return destination
    return archive_path


def data_root_split() -> dict | None:
    """Match legacy migrations only to this profile, and detect them without touching the data."""
    active, pending = saved_data_root()
    if pending is not None:
        candidates = [pending] if DATA_ROOT_STARTUP_ERROR else []
    elif active is not None:
        candidates = []
    else:
        legacy_default = _legacy_default_data_dir()
        candidates = []
        for candidate in dict.fromkeys((_absolute_path(_read_registry_data_dir()), legacy_default)):
            if candidate is None or candidate == DATA_DIR:
                continue
            if legacy_migration_origin(candidate) is not None:
                candidates.append(candidate)
    for candidate in candidates:
        try:
            destination = runtime_data_items(candidate)
            current = runtime_data_items(DATA_DIR)
        except OSError:
            continue
        if destination or DATA_ROOT_STARTUP_ERROR:
            return {
                "currentPath": str(DATA_DIR),
                "targetPath": str(candidate),
                "currentItems": current,
                "targetItems": destination,
                "conflicts": [name for name in current if name in destination],
            }
    return None


def legacy_migration_origin(candidate: Path) -> Path | None:
    marker = _read_json_object(candidate / MARKER_NAME)
    origin = _absolute_path(marker.get("migratedFrom"))
    if marker.get("schema") == MARKER_SCHEMA and origin in {DATA_DIR, USER_DATA_DIR, _legacy_default_data_dir()}:
        return origin
    return None


def data_dir_writable() -> bool:
    """Whether DATA_DIR is writable.

    Checks DATA_DIR itself when it exists, otherwise the nearest existing
    parent. Uses os.access only - never probes by writing a file.
    """
    target = DATA_DIR
    if target.exists():
        return os.access(target, os.W_OK)
    parent = target.parent
    while not parent.exists():
        if parent.parent == parent:
            return False
        parent = parent.parent
    return os.access(parent, os.W_OK)
