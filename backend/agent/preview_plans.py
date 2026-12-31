"""Keep successful preview witnesses in one native turn for short plan references."""
from __future__ import annotations

from copy import deepcopy
import secrets
from typing import Any, Mapping

from backend.common.paths import matches_saved_path


def _successful_preview(preview: Any) -> bool:
    if not isinstance(preview, Mapping) or preview.get("ok") is not True:
        return False
    status = str(preview.get("status") or "").strip().casefold()
    return not (
        status in {
            "failed", "partial", "unknown", "unverified", "execution_unknown",
            "denied", "not_executed", "pending", "awaiting_approval",
            "cancelled", "interrupted",
        }
        or preview.get("truncated") is True
        or preview.get("sourceTruncated") is True
        or preview.get("verified") is False
        or preview.get("preview") is False
        or preview.get("hasMore") is True
        or preview.get("enumerationComplete") is False
        or preview.get("ambiguous") is True
    )


class PreviewPlans:
    """Per-turn, non-persistent saved plans. Returned values are detached copies."""

    def __init__(self, session_id: str, input_version: str) -> None:
        self._session_id = str(session_id or "")
        self._input_version = str(input_version or "")
        self._plans: dict[str, dict[str, Any]] = {}
        self._pending: dict[tuple[str, str], dict[str, Any]] = {}
        self._issued: dict[tuple[str, str], str] = {}

    def note_request(
        self, *, tool_name: str, preview_for: str, writer_runtime: str = "", arguments: Mapping[str, Any],
        project_root: str, call_id: str, step_id: str = "", apply_mode: bool = False,
        raw_arguments: Mapping[str, Any] | None = None,
    ) -> None:
        if not preview_for or not self._session_id or not self._input_version:
            return
        if not isinstance(arguments, Mapping):
            return
        key = (str(call_id or ""), str(step_id or ""))
        self._pending[key] = {
            "tool": str(tool_name),
            "previewFor": str(preview_for),
            "writerRuntime": str(writer_runtime or preview_for),
            "arguments": deepcopy(dict(arguments)),
            "rawArguments": deepcopy(dict(raw_arguments if isinstance(raw_arguments, Mapping) else arguments)),
            "applyMode": bool(apply_mode),
            "projectRoot": str(project_root or ""),
            "callId": key[0],
            "stepId": key[1],
            "sessionId": self._session_id,
            "inputVersion": self._input_version,
        }

    def complete(
        self, *, tool_name: str, preview: Any, call_id: str, step_id: str = "",
    ) -> str:
        key = (str(call_id or ""), str(step_id or ""))
        request = self._pending.pop(key, None)
        if (not request or request["tool"] != str(tool_name)
                or not _successful_preview(preview)):
            return ""
        ref = "plan_" + secrets.token_urlsafe(18)
        witness = {
            **request,
            "preview": deepcopy(preview),
        }
        self._plans[ref] = witness
        self._issued[key] = ref
        return ref

    def reference_for(self, call_id: str, step_id: str = "") -> str:
        return self._issued.get((str(call_id or ""), str(step_id or "")), "")

    def _matches_scope(self, witness, project_root):
        return (isinstance(witness, Mapping) and witness.get("sessionId") == self._session_id
                and witness.get("inputVersion") == self._input_version
                and matches_saved_path(witness.get("projectRoot"), project_root))

    def resolve(self, ref: str, project_root: str) -> tuple[str, dict[str, Any], dict[str, Any]]:
        witness = self._plans.get(str(ref or ""))
        if not self._matches_scope(witness, project_root):
            raise ValueError("planRef is unavailable for this session, input, or project. Preview again.")
        arguments = deepcopy(witness["arguments"])
        if witness.get("applyMode"):
            arguments["mode"] = "apply"
        return witness["previewFor"], arguments, deepcopy(witness)

    def validate_witness(self, witness: Mapping[str, Any], project_root: str) -> None:
        if not self._matches_scope(witness, project_root) or not isinstance(witness.get("preview"), Mapping):
            raise ValueError("Saved preview witness no longer matches this session, input, or project.")

    def invalidate(self) -> None:
        self._plans.clear()
        self._pending.clear()
        self._issued.clear()


def complete_observations(turn, observations):
    """Bind verified preview receipts to the native requests that dispatched them."""
    if not observations:
        return {}
    if turn.batch is not None:
        start = turn.batch.offset
        step = turn.batch.steps[turn.batch.index] if turn.batch.index < len(turn.batch.steps) else None
        ref = turn.preview_plans.complete(
            tool_name=str(observations[-1].get("tool") or ""), preview=observations[-1].get("result"),
            call_id=turn.batch.call_id, step_id=step.id,
        ) if step is not None and start < len(observations) else ""
        refs = {len(observations) - 1: ref} if ref else {}
        for offset, label in turn.batch.labels.items():
            step_id = str(label.get("stepId") or "")
            if step_id and (saved := turn.preview_plans.reference_for(turn.batch.call_id, step_id)):
                refs[offset] = saved
        return refs
    call_id = turn.dispatch_call_id
    if not call_id:
        return {}
    return {index: ref for index, row in enumerate(observations)
            if (ref := turn.preview_plans.complete(
                tool_name=str(row.get("tool") or ""), preview=row.get("result"), call_id=call_id,
            ))}

