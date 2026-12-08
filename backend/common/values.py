from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


@dataclass
class McpResult:
    exit_code: int
    stdout: str
    stderr: str
    payload: Any | None


def try_parse_json(text: str) -> Any | None:
    candidate = extract_json_block(text)
    if not candidate:
        return None

    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        return None


def extract_json_block(text: str) -> str:
    stripped = text.strip()
    if not stripped:
        return ""

    for start in range(len(stripped)):
        if stripped[start] not in "{[":
            continue
        try:
            _, end = json.JSONDecoder().raw_decode(stripped[start:])
            return stripped[start:start + end]
        except json.JSONDecodeError:
            continue

    return ""


def iter_param_leaf_values(value: Any, prefix: str = "", *, max_items: int = 200) -> Iterator[tuple[str, Any]]:
    if max_items <= 0:
        return
    if isinstance(value, dict):
        for index, (key, item) in enumerate(value.items()):
            if index >= max_items:
                break
            next_prefix = f"{prefix}.{key}" if prefix else str(key)
            yield from iter_param_leaf_values(item, next_prefix, max_items=max_items - index - 1)
        return
    if isinstance(value, list):
        for index, item in enumerate(value[:max_items]):
            next_prefix = f"{prefix}.{index}" if prefix else str(index)
            yield from iter_param_leaf_values(item, next_prefix, max_items=max_items - index - 1)
        return
    yield prefix, value


def summarize_text(text: str, limit: int = 240) -> str:
    compact = " ".join(str(text or "").split())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 1] + "…"


def has_any(lowered_text: str, original_text: str, needles: list[str]) -> bool:
    return any((needle.lower() in lowered_text) if needle.isascii() else (needle in original_text) for needle in needles)


def ensure_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def ensure_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if value is None:
        return []
    return [value]


def ensure_string_list(value: Any) -> list[str]:
    items = ensure_list(value)
    result: list[str] = []
    for item in items:
        text = str(item or "").strip()
        if text:
            result.append(text)
    return result


def normalize_risk_level(value: Any) -> str:
    text = str(value or "low").strip().lower()
    return text if text in {"low", "medium", "high", "critical"} else "low"


def normalize_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "y", "on"}:
        return True
    if text in {"0", "false", "no", "n", "off"}:
        return False
    return default


def first_payload_value(payload: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in payload and payload[key] is not None:
            return payload[key]
    return default


def current_os_key() -> str:
    if sys.platform.startswith("win"):
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    if sys.platform.startswith("linux"):
        return "linux"
    return sys.platform.lower()


def title_from_name(name: str) -> str:
    text = re.sub(r"^vrcforge_", "", name or "")
    return " ".join(part.capitalize() for part in re.split(r"[_\-.]+", text) if part) or name


def parse_iso_datetime(value: str) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _parse_utc_timestamp(value: str) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def normalize_string_list(items: list[Any]) -> list[str]:
    normalized: list[str] = []
    seen: set[str] = set()
    for item in items or []:
        text = str(item or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        normalized.append(text)
    return normalized


def dedupe_strings(values: list[str]) -> list[str]:
    deduped: list[str] = []
    seen: set[str] = set()
    for value in values:
        text = str(value or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        deduped.append(text)
    return deduped


def extract_tool_result_payload(result: McpResult) -> Any:
    candidate: Any = result.payload
    if isinstance(candidate, dict):
        editor_state = None
        visited = set()
        while isinstance(candidate, dict):
            marker = id(candidate)
            if marker in visited:
                break
            visited.add(marker)

            if "structuredContent" in candidate and isinstance(candidate["structuredContent"], dict):
                structured = candidate["structuredContent"]
                if structured.get("success") is False:
                    data = structured.get("data")
                    merged = dict(data) if isinstance(data, dict) else {}
                    merged.update({key: value for key, value in structured.items() if key != "data"})
                    merged["ok"] = False
                    candidate = merged
                    break
                if isinstance(structured.get("editorState"), dict):
                    editor_state = structured["editorState"]
                candidate = structured
                continue
            if "data" in candidate and isinstance(candidate["data"], dict):
                candidate = candidate["data"]
                continue
            if "result" in candidate:
                candidate = candidate["result"]
                continue
            if "payload" in candidate:
                candidate = candidate["payload"]
                continue
            if "value" in candidate:
                candidate = candidate["value"]
                continue
            break

        if isinstance(candidate, str):
            parsed = try_parse_json(candidate)
            return parsed if parsed is not None else candidate
        if editor_state is not None and isinstance(candidate, dict):
            return {**candidate, "editorState": editor_state}
        return candidate

    if isinstance(candidate, str):
        parsed = try_parse_json(candidate)
        return parsed if parsed is not None else candidate

    return candidate


def ensure_list_payload(payload: Any, scope: str) -> list[Any]:
    if not isinstance(payload, list):
        raise RuntimeError(f"Expected {scope} to return a JSON array, got: {type(payload).__name__}")
    return payload


def ensure_dict_payload(payload: Any, scope: str) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise RuntimeError(f"Expected {scope} to return a JSON object, got: {type(payload).__name__}")
    return payload


def serialize_result(result: McpResult | None) -> dict[str, Any] | None:
    if result is None:
        return None

    return {
        "exitCode": result.exit_code,
        "stdout": result.stdout,
        "stderr": result.stderr,
        "payload": result.payload,
    }


def sanitize_artifact_name(value: str, fallback: str = "avatar") -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in (value or "").strip())
    cleaned = cleaned.strip("._")
    return (cleaned or fallback)[:80]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def resolve_local_path(value: str | Path) -> Path:
    import vrcforge_runtime_paths as runtime_paths

    path = value if isinstance(value, Path) else Path(value)
    return path if path.is_absolute() else (runtime_paths.ROOT_DIR / path).resolve()


def normalize_path_string(value: str) -> str:
    if not str(value or "").strip():
        return ""
    return str(Path(value)).replace("\\", "/")


def public_runtime_payload(value: object) -> object:
    """Project private replay out without changing public argument/result semantics."""
    if isinstance(value, dict):
        return {key: public_runtime_payload(item) for key, item in value.items()
                if str(key).lower() not in {"_nativeconversation", "_crosssessionwakechain", "_takesessionhandoff",
                                            "_executionworker", "_pinnedsubagentroute"}}
    if isinstance(value, list):
        return [public_runtime_payload(item) for item in value]
    return value


def _unique_model_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("A tool argument field is repeated.")
        value[key] = item
    return value
