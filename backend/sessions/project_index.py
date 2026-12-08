"""Project selection and paths used by the chat transcript stores."""

from collections.abc import Callable
from pathlib import Path

from project_recycle import classify_project_path
from session_store_integrity import load_strict_json, path_has_link_like_segment

CHAT_TRANSCRIPTS_MAX_BYTES = 16 * 1024 * 1024
CHAT_REQUESTED_PROJECT_PATH_LIMIT = 100
CHAT_REQUESTED_PROJECT_PATHS: dict[str, str] = {}
_state_root: Callable[[], Path] | None = None


def bind_state_root(read_root: Callable[[], Path]) -> None:
    global _state_root
    _state_root = read_root


def state_root() -> Path:
    if _state_root is None:
        raise RuntimeError("Chat storage root is not configured.")
    return _state_root()


def requested_chat_project_paths() -> list[str]:
    return list(CHAT_REQUESTED_PROJECT_PATHS.values())


def forget_chat_project_path(project_path: str) -> None:
    CHAT_REQUESTED_PROJECT_PATHS.pop(_chat_path_key(project_path), None)



def chat_transcripts_path() -> Path:
    return state_root() / "chat-transcripts.json"


def chat_project_index_path() -> Path:
    return state_root() / "chat-projects.json"


def _chat_project_root_status(project_path: str) -> tuple[Path | None, str]:
    try:
        candidate = Path(str(project_path or "").strip()).expanduser()
        state = classify_project_path(candidate)
        if state == "present":
            return candidate.resolve(strict=True), state
        return None, state
    except (OSError, RuntimeError, ValueError):
        return None, "unsafe"


def resolve_chat_project_root(project_path: str) -> Path | None:
    return _chat_project_root_status(project_path)[0]


def project_chat_transcripts_path(project_path: str) -> Path | None:
    root = resolve_chat_project_root(project_path)
    if root is None:
        return None
    target = root / ".vrcforge" / "chat-transcripts.json"
    if path_has_link_like_segment(target, root):
        return None
    return target


def normalize_chat_project_key(project_path: str) -> str:
    root = resolve_chat_project_root(project_path)
    if root is None:
        return ""
    return _chat_path_key(str(root))


def _chat_path_key(project_path: str) -> str:
    value = project_path.strip()
    return str(Path(value)).replace("/", "\\").lower() if value else ""


def remember_chat_project_path(project_path: str) -> None:
    """Keep a bounded set of project chat sources actually requested this run."""

    root = resolve_chat_project_root(project_path)
    if root is None:
        return
    key = normalize_chat_project_key(str(root))
    if not key:
        return
    CHAT_REQUESTED_PROJECT_PATHS.pop(key, None)
    CHAT_REQUESTED_PROJECT_PATHS[key] = str(root)
    while len(CHAT_REQUESTED_PROJECT_PATHS) > CHAT_REQUESTED_PROJECT_PATH_LIMIT:
        oldest = next(iter(CHAT_REQUESTED_PROJECT_PATHS))
        CHAT_REQUESTED_PROJECT_PATHS.pop(oldest, None)


def load_chat_project_index_paths() -> list[str]:
    path = chat_project_index_path()
    if path_has_link_like_segment(path, path.parent):
        return []
    if not path.exists():
        return []
    try:
        if path.stat().st_size > CHAT_TRANSCRIPTS_MAX_BYTES:
            return []
        payload = load_strict_json(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return []
    if not isinstance(payload, dict):
        return []
    project_paths = payload.get("projectPaths")
    if not isinstance(project_paths, list):
        return []
    return [str(item) for item in project_paths if isinstance(item, str) and item.strip()]
