"""Ownership rules and compact native-request projection for scoped TODOs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from backend.common.values import ensure_dict
from backend.tasks.asset_trials import investigation_observations
from backend.tasks.driver_scan_evidence import DRIVER_SCAN as _DRIVER_SCAN
from backend.tasks.todo_milestones import latest_facts, open_subtasks
from backend.tasks.todo_regional_geometry import deformation_allows_completion
from backend.tasks.todo_pointer import (
    WARDROBE_POINTER_ID, WARDROBE_SCAN_TOOL, pointer_stale, todo_avatar_path, todo_pointer_read_call, todo_refers_to_avatar,
)
from backend.tasks.todo_wardrobe_evidence import ANIMATION_BINDINGS, FX_SCAN, PARAMETER_READ as _PARAMETER_READ
from backend.tools.contracts import AgentGatewayError


_POINTER_FIELDS = ("pointerId", "pointerReadCall", "readEpoch")
ACTIVE_STATUSES = frozenset({"in_progress", "running"})
UNCHECKED_TODO_STATUSES = ACTIVE_STATUSES | {"pending", "blocked"}
_SYSTEM_OWNED_FIELDS = {
    *_POINTER_FIELDS, "harnessChecks", "milestones", "pendingTrial", "completionCheckSources",
}


def wardrobe_pointer_binding(items, avatar: str, epoch: int):
    active = [item for item in items if item["status"] in ACTIVE_STATUSES]
    if len(active) > 1:
        active = [item for item in active if todo_avatar_path(item) == avatar or todo_refers_to_avatar(item, avatar)]
    if len(active) != 1 or active[0].get("pointerId") or todo_avatar_path(active[0]) not in ("", avatar):
        return None
    return {
        "progressId": active[0]["progressId"], "readEpoch": epoch, "pointerId": WARDROBE_POINTER_ID,
        "pointerReadCall": {"tool": WARDROBE_SCAN_TOOL, "arguments": {"avatarPath": avatar}},
    }


def _verified_history(item):
    return [row for row in item.get("harnessChecks") or ()
            if row.get("origin") == "harness" and row.get("status") == "verified" and row.get("evidenceRef")
            and row.get("requiredEvidenceKind") not in {
                "region_closeup_capture", "sibling_and_driver_check", "wardrobe_limb_geometry",
                "chest_author_default_then_closeup", "wardrobe_chest_review",
            }]


def discard_retired_checks(item):
    if "harnessChecks" in item:
        # Old wardrobe records stored their target on the automatic check.
        if item.get("pointerId") == WARDROBE_POINTER_ID and (call := todo_pointer_read_call(item)):
            item["pointerReadCall"] = call
        item["harnessChecks"] = _verified_history(item)


def require_model_editable(values: Mapping[str, Any]) -> None:
    checks = values.get("completionChecks")
    claims_harness = isinstance(checks, list) and any(
        isinstance(check, Mapping) and (check.get("origin") == "harness" or check.get("status") == "verified")
        for check in checks
    )
    if (_SYSTEM_OWNED_FIELDS.intersection(values)
            or values.get("origin") == "harness" or claims_harness):
        raise AgentGatewayError("harnessChecks, pointer state, milestones and completionCheckSources are system-owned and read-only.", status_code=400)


def retain_progress_state(entry: dict[str, Any], previous: Mapping[str, Any]) -> None:
    entry.update({key: previous[key] for key in (*_POINTER_FIELDS, "pendingTrial", "harnessChecks") if key in previous})


def revoke_harness_visual_checks(entry, rejected: set[str]):
    checks = _verified_history(entry)
    kept = [row for row in checks if row["evidenceRef"] not in rejected]
    return kept if len(kept) != len(checks) else None


def require_no_open_terminal(entry: Mapping[str, Any]) -> None:
    evidence = ensure_dict(entry.get("completionEvidence"))
    checks = entry.get("completionChecks") or ()
    if entry.get("status") == "completed" and checks and any(
        not evidence.get(str(index)) for index in range(len(checks))
    ):
        raise AgentGatewayError(
            f"TODO {entry['progressId']} still has unverified completionChecks. Keep its current status until each check has a matched receipt.",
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
        if status in UNCHECKED_TODO_STATUSES:
            view.update(investigation_observations(item, active=status in ACTIVE_STATUSES))
        pointer = item.get("pointerId")
        if pointer and status in UNCHECKED_TODO_STATUSES:
            view["pointerId"] = pointer
        if compact_milestones := latest_facts(item.get("milestones")):
            view["milestones"] = compact_milestones
        evidence = ensure_dict(item.get("completionEvidence"))
        blockers = open_subtasks(item.get("completionChecks") or (), evidence)
        if blockers:
            view["completionChecks"] = blockers
        if status == "completed":
            refs = [check["evidenceRef"] for check in _verified_history(item)]
            refs.extend(evidence.values())
            view["evidence"] = list(dict.fromkeys(ref for ref in refs if ref))
        elif status in ACTIVE_STATUSES:
            view["pointerStale"] = pointer_stale(item, compaction_epoch)
        elif status in {"pending", "blocked"}:
            view["openChecksCount"] = len(blockers)
        projected.append(view)
    return projected


def mark_pointer_stale_on_compaction(items, previous, epoch: int) -> list[dict[str, Any]]:
    if items is not None:
        return project_lean_active_todo(items, compaction_epoch=epoch)
    # An older request may only retain the lean slot. All its bound active
    # pointers predate the replacement, and completed evidence is unchanged.
    previous = [dict(item) for item in previous]
    for item in previous:
        discard_retired_checks(item)
    return [{**item, "pointerStale": True}
            if item.get("pointerId") and item.get("status") in ACTIVE_STATUSES else item
            for item in previous]


CAPTURE_TOOLS = frozenset({"vrcforge_capture_screenshot", "vrcforge_capture_multi_screenshot", "vrcforge_capture_multi_view"})
_BLENDSHAPE_SCAN = "vrcforge_scan_blendshapes"
_IMPACT_TOOL = "vrcforge_inspect_blendshape_impact"
_DEFORMATION = "vrcforge_inspect_skinned_mesh_deformation"
_OBJECT_READS = frozenset({
    "vrcforge_get_gameobject", "vrcforge_get_property", "vrcforge_get_component",
    "vrcforge_read_avatar_descriptor", "vrcforge_inspect_modular_avatar_component",
})


def is_evidence_observation(tool: str) -> bool:
    return tool in CAPTURE_TOOLS | _OBJECT_READS | {
        _BLENDSHAPE_SCAN, _DRIVER_SCAN, _IMPACT_TOOL, _DEFORMATION, _PARAMETER_READ, FX_SCAN, ANIMATION_BINDINGS,
    }


def eligible_completion_receipts(receipts, stale_ids, awaiting_visual_review):
    return [receipt for receipt in receipts if receipt["id"] not in stale_ids
            and not (awaiting_visual_review and receipt.get("visualAcceptance"))
            and (receipt["tool"] != _DEFORMATION or deformation_allows_completion(receipt))]
