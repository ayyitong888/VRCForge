"""Turn-local consecutive repeat guard without SHA-256 or cycle hashing."""
from __future__ import annotations

import json
import ntpath
import re
from collections import Counter
from typing import Any, Mapping

from chat_resource_image import public_capture_previews

_DIRECTORY_COMMAND = re.compile(
    r"^\s*(?:dir|ls|gci|get-childitem)\b(?P<arguments>.*)$",
    re.IGNORECASE,
)
_QUOTED_PATH = re.compile(r'''["']([^"']+)["']''')
_PATH_OPTIONS = {"-path", "-literalpath"}
_IGNORED_OPTIONS = {"/a", "-force", "-name"}

LOOP_REMINDER = "同一个工具使用相同参数连续 3 次返回了相同结果，请检查是否需要更换做法或调整输入。"
LOOP_REASONS = {
    "tool_loop_repeated": "本轮已停止。同一个工具使用相同参数连续 6 次返回相同结果，未取得进展。",
}

LOOP_REMIND_THRESHOLD = 3
LOOP_STOP_THRESHOLD = 6

_IN_PROGRESS_STATUSES = frozenset({"pending", "running", "in_progress", "queued", "approval_pending", "pending_approval", "awaiting_approval"})


def _fields(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _within(path: str, parent: str) -> bool:
    return bool(parent and (path == parent or path.startswith(parent + "/")))


def is_visual_checkpoint(arguments: Mapping[str, Any]) -> bool:
    return str(arguments.get("kind") or arguments.get("questionKind") or "").strip().lower() == "visual_checkpoint"


def visual_review_observations(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Resolve action references and identify actual captures and targeted audits."""
    observations = []
    for index, step in enumerate(steps):
        result = _fields(step.get("result"))
        if not step.get("actionId") or step.get("status") not in {"executed", "done", "applied", "completed"} or result.get("ok") is False:
            continue
        base = {"actionId": step["actionId"], "occurrence": index,
                "receiptId": step.get("receiptId") or step["actionId"]}
        if step.get("tool") == "vrcforge_get_runtime_observation":
            base["runtimeObservation"] = True
        elif step.get("tool") == "vrcforge_capture_views":
            base["sceneObservation"] = True
        observations.append(base)
        if result.get("captureEvidenceVerified") and result.get("verificationQuestion"):
            base["auditQuestion"] = result["verificationQuestion"]
        verified = result.get("readbackVerified") is True
        if "readbackVerified" in result and not verified:
            continue
        captures = result.get("captures")
        for item in captures if isinstance(captures, list) else (result,):
            capture = _fields(item)
            camera = _fields(capture.get("cameraEvidence"))
            path = camera.get("targetPath") or _fields(capture.get("capture")).get("resolvedAvatarPath")
            previews = public_capture_previews(capture)
            if not previews and verified and capture.get("imageUrl"):
                observations.append({**base, "targetPath": path, "previewAvailable": True})
            for item in previews:
                observations.append({**base, "targetPath": path or capture.get("avatarPath"), "previewAvailable": True,
                                     "temporaryHidden": bool(capture.get("temporaryHiddenRenderers")
                                                             or _fields(capture.get("capture")).get("temporaryHiddenRenderers")),
                                     "captureId": item["preview"]["captureId"], "angle": item["angle"],
                                     "resourceUri": item["preview"]["resourceUri"], "clientTurnId": step.get("clientTurnId")})
    return observations


def reviewed_visual_observations(steps, observations, action_ids, capture_ids):
    visual = [row for row in observations if row.get("previewAvailable") or row.get("auditQuestion")]
    cited = action_ids
    if not cited and len({row["occurrence"] for row in visual}) == 1:
        cited = {visual[0]["actionId"]}
    occurrences = Counter(step.get("actionId") for step in steps)
    shown = []
    for row in visual:
        if capture_ids and row.get("previewAvailable"):
            if row.get("captureId") in capture_ids:
                shown.append(row)
        elif row["actionId"] in cited and occurrences[row["actionId"]] == 1:
            shown.append(row)
    return shown


def visual_review_objection(
    arguments: Mapping[str, Any], feedback: list[dict[str, Any]], observations: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if not is_visual_checkpoint(arguments) or not feedback:
        return None
    target = str(arguments.get("visualEvidenceTarget") or "").strip()
    shown_target = any(row.get("targetPath") == target and row.get("previewAvailable")
                       for row in observations)
    for issue in reversed(feedback):
        prior_target = str(issue.get("visualEvidenceTarget") or "")
        if (arguments.get("question") == issue.get("question")
                or (shown_target and (_within(target, prior_target) or _within(prior_target, target)))):
            return issue
    return None


def _normalize_windows_path(value: object, cwd: object = "") -> str:
    text = str(value or "").strip().strip('"\'')
    base = str(cwd or "").strip().strip('"\'')
    if not text:
        text = base or "."
    elif not ntpath.isabs(text) and base:
        text = ntpath.join(base, text)
    return ntpath.normcase(ntpath.normpath(text))


def _shell_directory_target(command: object, cwd: object = "") -> str:
    text = str(command or "").strip()
    if not text or any(marker in text for marker in ("|", ";", "&&", ">", "<")):
        return ""
    match = _DIRECTORY_COMMAND.match(text)
    if match is None:
        return ""
    arguments = str(match.group("arguments") or "").strip()
    if re.search(r"(?:^|\s)-(?:recurse|r)(?:\s|$)", arguments, re.IGNORECASE):
        return ""
    quoted = _QUOTED_PATH.findall(arguments)
    if quoted:
        return _normalize_windows_path(quoted[-1], cwd)
    tokens = [token for token in re.split(r"\s+", arguments) if token]
    candidates: list[str] = []
    skip_next = False
    for token in tokens:
        if skip_next:
            candidates.append(token)
            skip_next = False
            continue
        lowered = token.casefold()
        if lowered in _PATH_OPTIONS:
            skip_next = True
            continue
        if lowered in _IGNORED_OPTIONS or token.startswith("-") or token.startswith("/"):
            continue
        candidates.append(token)
    return _normalize_windows_path(candidates[-1] if candidates else "", cwd)


def general_read_observation_key(
    *,
    kind: str,
    tool: str,
    arguments: Mapping[str, Any] | None,
) -> str:
    """Return one semantic key only for equivalent top-level directory reads."""

    values = dict(arguments or {})
    if str(kind or "").strip().casefold() == "skill" and str(tool or "").strip() == "vrcforge_list_directory":
        depth = values.get("maxDepth", values.get("max_depth", 1))
        try:
            if int(depth) != 1:
                return ""
        except (TypeError, ValueError):
            return ""
        target = _normalize_windows_path(values.get("path"), values.get("cwd"))
    elif str(kind or "").strip().casefold() == "shell":
        target = _shell_directory_target(values.get("command"), values.get("cwd"))
    else:
        return ""
    return f"directory_listing:{target}" if target else ""


def _canonical_json(value: Any, *, strip_keys: tuple[str, ...] = ()) -> str:
    if strip_keys and isinstance(value, Mapping):
        value = {k: v for k, v in value.items() if k not in strip_keys}
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), default=str)


def _is_pending_or_polling_result(*, polling: bool = False, status: str = "", result: Any = None) -> bool:
    if polling:
        return True
    if str(status or "").strip().casefold() in _IN_PROGRESS_STATUSES:
        return True
    if isinstance(result, Mapping):
        inner_status = str(result.get("status") or "").strip().casefold()
        if inner_status in _IN_PROGRESS_STATUSES:
            return True
        if result.get("enterPlayModePending") is True or result.get("pending") is True:
            return True
        nested = result.get("result")
        if isinstance(nested, Mapping) and str(nested.get("status") or "").strip().casefold() in _IN_PROGRESS_STATUSES:
            return True
    return False


def loop_stop_guidance(tool: str = "", streak: int = LOOP_STOP_THRESHOLD) -> dict[str, str]:
    target = f"工具 {tool}" if tool else "同一工具"
    what = f"已停止本轮执行（连续 {streak} 次相同调用无变化）。"
    why = f"{target} 使用相同参数连续 {streak} 次返回相同结果，继续重复调用不会产生新进展。"
    next_step = "请检查当前参数或目标状态后换用其他方式继续。"
    return {"what": what, "why": why, "next": next_step}


class ToolLoopProgress:
    """Count consecutive identical (tool, args, result) tuples, excluding pending/polling results."""

    def __init__(self, project_root: str = "") -> None:
        self._project_root = project_root.replace("\\", "/")
        self._last_signature: tuple[str, str, str] | None = None
        self._streak = 0
        self.reminded_reason = ""

    def reset(self) -> None:
        self._last_signature = None
        self._streak = 0
        self.reminded_reason = ""

    def record(
        self,
        *,
        tool: str = "",
        action_id: str = "",
        arguments: Any = None,
        result: Any = None,
        status: str = "",
        polling: bool = False,
        diagnostic_fields: tuple[str, ...] = (),
        **_ignored: Any,
    ) -> str:
        if _is_pending_or_polling_result(polling=polling, status=status, result=result):
            return ""
        tool_key = str(tool or action_id or "").strip()
        signature = (
            tool_key,
            _canonical_json(arguments),
            _canonical_json(result, strip_keys=diagnostic_fields),
        )
        if signature == self._last_signature:
            self._streak += 1
        else:
            self._last_signature = signature
            self._streak = 1
            self.reminded_reason = ""
        if self._streak >= LOOP_STOP_THRESHOLD:
            return "stop"
        if self._streak >= LOOP_REMIND_THRESHOLD and not self.reminded_reason:
            return "remind"
        return ""
