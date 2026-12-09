"""Ownership rules and compact native-request projection for scoped TODOs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from typing import Any, Literal, NotRequired, TypedDict

from backend.tools.contracts import AgentGatewayError


class HarnessCheck(TypedDict):
    checkId: str
    origin: Literal["harness"]
    category: str
    region: NotRequired[str]
    summaryOneLine: str
    pointerId: NotRequired[str]
    requiredEvidenceKind: str
    status: Literal["open", "verified"]
    evidenceRef: NotRequired[str]
    verifiedAtEpoch: NotRequired[int]


class HarnessTodoState(TypedDict, total=False):
    harnessChecks: list[HarnessCheck]
    pointerId: str
    pointerReadCall: dict[str, Any]
    readEpoch: int


ACTIVE_STATUSES = frozenset({"in_progress", "running"})
_TERMINAL_STATUSES = frozenset({"completed", "cancelled", "deleted"})
_HARNESS_FIELDS = frozenset(HarnessTodoState.__annotations__)
_CHECK_REQUIRED = frozenset({"checkId", "category", "summaryOneLine", "requiredEvidenceKind"})
_CHECK_FIELDS = frozenset(HarnessCheck.__annotations__)
_COMPACT_CHECK_FIELDS = (
    "checkId", "origin", "category", "region", "summaryOneLine", "pointerId",
    "requiredEvidenceKind", "status", "evidenceRef",
)


def _nonempty_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def validate_harness_state(state: HarnessTodoState) -> HarnessTodoState:
    """Validate server-owned state before recording it in the progress journal."""
    if state.keys() - _HARNESS_FIELDS:
        raise ValueError("Unexpected system-owned TODO fields.")
    if "pointerId" in state and not _nonempty_text(state["pointerId"]):
        raise ValueError("pointerId must be a nonempty string.")
    if "pointerReadCall" in state:
        call = state["pointerReadCall"]
        if not isinstance(call, Mapping) or not _nonempty_text(call.get("tool")) or not isinstance(call.get("arguments"), dict):
            raise ValueError("pointerReadCall must contain a tool name and arguments object.")
    if "readEpoch" in state and (type(state["readEpoch"]) is not int or state["readEpoch"] < -1):
        raise ValueError("readEpoch must be an integer of at least -1.")
    if "harnessChecks" not in state:
        return deepcopy(state)
    checks = state["harnessChecks"]
    if not isinstance(checks, list):
        raise ValueError("harnessChecks must be a list.")
    seen = set()
    for check in checks:
        if (not isinstance(check, dict) or check.keys() - _CHECK_FIELDS
                or check.get("origin") != "harness" or check.get("status") not in ("open", "verified")
                or any(not _nonempty_text(check.get(key)) for key in _CHECK_REQUIRED)
                or any(key in check and not _nonempty_text(check[key]) for key in ("region", "pointerId", "evidenceRef"))
                or (check.get("status") == "verified" and "evidenceRef" not in check)
                or ("verifiedAtEpoch" in check and (type(check["verifiedAtEpoch"]) is not int or check["verifiedAtEpoch"] < 0))):
            raise ValueError("Invalid harness check. Verified checks require an evidenceRef.")
        if check["checkId"] in seen:
            raise ValueError("harnessChecks must use distinct checkId values.")
        seen.add(check["checkId"])
    result = deepcopy(state)
    for check in result["harnessChecks"]:
        check["summaryOneLine"] = " ".join(check["summaryOneLine"].split())
    return result


def require_model_editable(values: Mapping[str, Any]) -> None:
    checks = values.get("completionChecks")
    claims_harness = isinstance(checks, list) and any(
        isinstance(check, Mapping) and (check.get("origin") == "harness" or check.get("status") == "verified")
        for check in checks
    )
    if (_HARNESS_FIELDS.intersection(values) or "hasBeenInProgress" in values
            or values.get("origin") == "harness" or claims_harness):
        raise AgentGatewayError("harnessChecks, pointer state, and claim history are system-owned and read-only.", status_code=400)


def bind_harness_state(
    entry: dict[str, Any], previous: Mapping[str, Any], harness: HarnessTodoState | None = None,
) -> None:
    entry.update({key: previous[key] for key in HarnessTodoState.__annotations__ if key in previous})
    if previous.get("hasBeenInProgress"):
        entry["hasBeenInProgress"] = True
    if harness is not None:
        updated = validate_harness_state(harness)
        if "pointerId" in updated and updated["pointerId"] != entry.get("pointerId"):
            entry["pointerReadCall"] = None
            entry["readEpoch"] = -1
        entry.update(updated)


def record_claim(entry: dict[str, Any]) -> None:
    """Remember real claims even after a TODO returns to pending."""
    if entry.get("status") in ACTIVE_STATUSES:
        entry["hasBeenInProgress"] = True


def _checks(entry: Mapping[str, Any]) -> list[HarnessCheck]:
    return [check for check in (entry.get("harnessChecks") or ()) if check.get("origin") == "harness"]


def has_open_checks(entry: Mapping[str, Any]) -> bool:
    return any(check["status"] == "open" for check in _checks(entry))


def require_no_open_terminal(entry: Mapping[str, Any]) -> None:
    if entry.get("status") in _TERMINAL_STATUSES and has_open_checks(entry):
        raise AgentGatewayError(
            f"TODO {entry['progressId']} still has open harnessChecks. Keep it on the list until those checks are verified.",
            status_code=409,
        )


def require_single_claim(entry: Mapping[str, Any], items: Sequence[Mapping[str, Any]]) -> None:
    if entry.get("status") not in ACTIVE_STATUSES:
        return
    for item in items:
        if item["progressId"] != entry["progressId"] and item.get("status") in ACTIVE_STATUSES:
            raise AgentGatewayError(
                f"TODO {item['progressId']} ({item['title']}) is already {item['status']}. Complete, block, or pause it first.",
                status_code=409,
            )


def require_valid_replacement(
    entries: list[dict[str, Any]], existing: Mapping[str, Mapping[str, Any]],
) -> None:
    kept = {item["progressId"] for item in entries}
    dropped = [progress_id for progress_id, item in existing.items()
               if progress_id not in kept and item.get("status") not in _TERMINAL_STATUSES and has_open_checks(item)]
    if dropped:
        raise AgentGatewayError(
            "Progress replacement omits TODOs with open harnessChecks: " + ", ".join(dropped), status_code=409,
        )
    active = [item for item in entries if item.get("status") in ACTIVE_STATUSES]
    if len(active) > 1:
        current = next((item for item in active if existing.get(item["progressId"], {}).get("status") in ACTIVE_STATUSES), active[0])
        require_single_claim(next(item for item in active if item is not current), [current])
    unclaimed = []
    for item in entries:
        require_no_open_terminal(item)
        previous = existing.get(item["progressId"], {})
        if item.get("status") == "completed" and previous.get("status") == "pending" and not previous.get("hasBeenInProgress"):
            unclaimed.append(item["progressId"])
    if len(unclaimed) > 1:
        raise AgentGatewayError(
            "Progress replacement cannot complete multiple unclaimed pending TODOs: " + ", ".join(unclaimed),
            status_code=409,
        )


def project_lean_active_todo(
    items: Sequence[Mapping[str, Any]], *, compaction_epoch: int = 0,
) -> list[dict[str, Any]]:
    """Project the current model request slot without changing the durable TODOs."""
    projected = []
    for item in items:
        view = {key: item[key] for key in ("progressId", "title", "status") if key in item}
        status = item.get("status")
        checks = _checks(item)
        pointer = item.get("pointerId")
        if pointer and status in (*ACTIVE_STATUSES, "pending", "blocked"):
            view["pointerId"] = pointer
        if status == "completed":
            refs = [check.get("evidenceRef") for check in checks if check["status"] == "verified"]
            evidence = item.get("completionEvidence")
            if isinstance(evidence, Mapping):
                refs.extend(evidence.values())
            view["evidence"] = list(dict.fromkeys(ref for ref in refs if _nonempty_text(ref)))
        elif status in ACTIVE_STATUSES:
            read_epoch = item.get("readEpoch", -1)
            view["pointerStale"] = bool(pointer) and (type(read_epoch) is not int or read_epoch < compaction_epoch)
            view["harnessChecks"] = [
                {key: check[key] for key in _COMPACT_CHECK_FIELDS if key in check} for check in checks
            ]
        elif status in {"pending", "blocked"}:
            view["openChecksCount"] = sum(check["status"] == "open" for check in checks)
        projected.append(view)
    return projected
