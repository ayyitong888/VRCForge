"""Turn-local consecutive repeat guard without SHA-256 or cycle hashing."""
from __future__ import annotations

import json
import math
import ntpath
import re
from typing import Any, Mapping, Sequence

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

VISUAL_REVIEW_NEEDS_EVIDENCE = "visual_review_needs_distinguishing_observation"
VISUAL_REVIEW_NEXT = (
    "Show a new observation that distinguishes the two explanations for the disputed result. A temporary reveal, "
    "an original-part comparison, a close-up or matching full-body views after a switch can answer different questions. "
    "Cite the observation action IDs and any associated change. Ask a decision question if the evidence cannot be obtained."
)

_IN_PROGRESS_STATUSES = frozenset({"pending", "running", "in_progress", "queued", "approval_pending", "pending_approval", "awaiting_approval"})


def _fields(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _within(path: str, parent: str) -> bool:
    return bool(parent and (path == parent or path.startswith(parent + "/")))


def _view_span(camera: Mapping[str, Any]) -> float | None:
    try:
        if camera.get("projection") == "orthographic":
            span = 2 * float(camera["orthographicSize"])
        elif camera.get("projection") == "perspective":
            distance = math.dist([float(camera["position"][key]) for key in "xyz"],
                                 [float(camera["target"][key]) for key in "xyz"])
            span = 2 * distance * math.tan(math.radians(float(camera["fieldOfView"])) / 2)
        else:
            return None
    except (TypeError, ValueError, KeyError, OverflowError):
        return None
    return span if math.isfinite(span) and span > 0 else None


def is_visual_checkpoint(arguments: Mapping[str, Any]) -> bool:
    return str(arguments.get("kind") or arguments.get("questionKind") or "").strip().lower() == "visual_checkpoint"


def visual_review_observations(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Project captures, targeted audits and changes from executed receipt fields."""
    observations = []
    for step in steps:
        result = _fields(step.get("result"))
        if not step.get("actionId") or step.get("status") not in {"executed", "done", "applied", "completed"} or result.get("ok") is False:
            continue
        base = {"actionId": step["actionId"], "observedAt": step.get("visualObservedAt", "")}
        if result.get("captureEvidenceVerified") and result.get("verificationQuestion"):
            observations.append({**base, "auditQuestion": result["verificationQuestion"],
                                 "captureEvidenceId": result.get("captureEvidenceId"), "visualVerified": result.get("visualVerified")})
        path = result.get("gameObjectPath") or result.get("objectPath") or result.get("targetPath")
        before = result.get("oldActive", result.get("before"))
        after = result.get("newActive", result.get("after"))
        if isinstance(path, str) and path and result.get("readbackVerified") is True and before is not None and after is not None:
            if before != after:
                observations.append({**base, "targetPath": path, "before": before, "after": after})
        elif step.get("kind") == "write":
            outcome = _fields(step.get("outcome"))
            if (outcome.get("status") in {"done", "ok"}
                    and outcome.get("mutationApplied", outcome.get("mutationStarted")) is not False
                    and outcome.get("changed") is not False
                    and result.get("preview") is not True):
                observations.append({**base, "appliedWrite": True, "targetPath": path if isinstance(path, str) else ""})
        if result.get("readbackVerified") is not True:
            continue
        captures = result.get("captures")
        for item in captures if isinstance(captures, list) else (result,):
            capture = _fields(item)
            camera = _fields(capture.get("cameraEvidence"))
            path = camera.get("targetPath") or _fields(capture.get("capture")).get("resolvedAvatarPath")
            if isinstance(path, str) and path and (_fields(capture.get("preview")).get("resourceUri") or capture.get("imageUrl")):
                observations.append({**base, "targetPath": path, "previewAvailable": True, "verticalSpan": _view_span(camera),
                                     "captureEvidenceId": result.get("captureEvidenceId")})
    return observations


def visual_review_objection(
    arguments: Mapping[str, Any], feedback: list[dict[str, Any]], observations: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if not is_visual_checkpoint(arguments) or not feedback:
        return None
    if question_id := arguments.get("rechecksQuestionId"):
        return next((issue for issue in feedback if issue.get("questionId") == question_id), feedback[-1])
    target = str(arguments.get("visualEvidenceTarget") or "").strip()
    reviewed = arguments.get("reviewedActionIds") or []
    has_target = any(row["actionId"] in reviewed and row.get("targetPath") == target and row.get("previewAvailable")
                     for row in observations)
    for issue in reversed(feedback):
        prior_target = str(issue.get("visualEvidenceTarget") or "")
        if (arguments.get("question") == issue.get("question") or not has_target or not prior_target
                or _within(target, prior_target) or _within(prior_target, target)):
            return issue
    return None


def visual_recheck_has_evidence(
    issue: Mapping[str, Any], arguments: Mapping[str, Any], observations: list[dict[str, Any]],
    previous: Sequence[Mapping[str, Any]] = (),
) -> bool:
    """Bind fresh images to the disputed target and the receipts that make them informative."""
    target = str(arguments.get("visualEvidenceTarget") or "").strip()
    reviewed = arguments.get("reviewedActionIds") or []
    prior_target = str(issue.get("visualEvidenceTarget") or "")
    if not target or not reviewed or (prior_target and not _within(target, prior_target)):
        return False
    previous_views = {row["targetPath"] for row in previous if row.get("previewAvailable")}
    if previous_views and not any(_within(target, path) for path in previous_views):
        return False

    selected = [row for row in observations if row["actionId"] in reviewed]
    rejected_at = str(issue.get("answeredAt") or "")
    changes = {}
    applied_write = False
    for row in sorted(observations, key=lambda item: item["observedAt"]):
        if row["observedAt"] <= rejected_at:
            continue
        path = row.get("targetPath", "")
        if row.get("appliedWrite") and (not path or _within(path, target)):
            applied_write = True
        if "after" in row:
            initial, _ = changes.get(path, (row["before"], None))
            changes[path] = (initial, row["after"])
        if not row.get("previewAvailable") or row["actionId"] not in reviewed or not _within(target, path):
            continue
        if path == target:
            if path not in previous_views and (previous_views or prior_target):
                return True
            if row.get("verticalSpan") and any(
                old.get("targetPath") == path and old.get("verticalSpan") and row["verticalSpan"] < old["verticalSpan"]
                for old in previous
            ):
                return True
        # A verified change to this target (including a child covering it) precedes the shown image.
        if applied_write or any(before != after and _within(changed, target)
                                for changed, (before, after) in changes.items()):
            return True
        if path == target and "/" in target:
            relative = target.partition("/")[2]
            if any(other.get("previewAvailable") and other["targetPath"] != path
                   and other["targetPath"].partition("/")[2] == relative for other in selected):
                return True
        if path == target and row.get("captureEvidenceId") and any(
            audit.get("visualVerified") is True and audit.get("captureEvidenceId") == row["captureEvidenceId"]
            and audit["observedAt"] >= row["observedAt"] for audit in selected
        ):
            return True
    return False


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
