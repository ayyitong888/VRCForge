"""Ownership rules and compact native-request projection for scoped TODOs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from typing import Any, Literal, NotRequired, TypedDict

from agent_progress_evidence import accepted_receipt, step_refs
from backend.common.values import ensure_dict
from backend.tools.contracts import AgentGatewayError


class HarnessCheck(TypedDict):
    checkId: str
    origin: Literal["harness"]
    category: str
    region: NotRequired[str]
    avatarPath: NotRequired[str]
    rendererPath: NotRequired[str]
    targetPath: NotRequired[str]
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
                or any(key in check and not _nonempty_text(check[key]) for key in (
                    "region", "avatarPath", "rendererPath", "targetPath", "pointerId", "evidenceRef"))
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


def revoke_harness_visual_checks(entry, rejected: set[str]) -> list[HarnessCheck] | None:
    checks = _checks(entry)
    if not any(check.get("evidenceRef") in rejected for check in checks):
        return None
    return [{**{key: value for key, value in check.items() if key not in {"evidenceRef", "verifiedAtEpoch"}},
             "status": "open"} if check.get("evidenceRef") in rejected else check for check in checks]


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
            view["pointerStale"] = pointer_stale(item, compaction_epoch)
            view["harnessChecks"] = [
                {key: check[key] for key in _COMPACT_CHECK_FIELDS if key in check} for check in checks
            ]
        elif status in {"pending", "blocked"}:
            view["openChecksCount"] = sum(check["status"] == "open" for check in checks)
        projected.append(view)
    return projected


def pointer_stale(item: Mapping[str, Any], compaction_epoch: int) -> bool:
    read_epoch = item.get("readEpoch", -1)
    return bool(item.get("pointerId")) and (type(read_epoch) is not int or read_epoch < compaction_epoch)


def mark_pointer_stale_on_compaction(items, previous, epoch: int) -> list[dict[str, Any]]:
    if items is not None:
        return project_lean_active_todo(items, compaction_epoch=epoch)
    # An older request may only retain the lean slot. All its bound active
    # pointers predate the replacement, and completed evidence is unchanged.
    return [{**item, "pointerStale": True}
            if item.get("pointerId") and item.get("status") in ACTIVE_STATUSES else item
            for item in previous]


CAPTURE_TOOLS = frozenset({"vrcforge_capture_screenshot", "vrcforge_capture_multi_screenshot", "vrcforge_capture_multi_view"})
_BLENDSHAPE_SCAN = "vrcforge_scan_blendshapes"
_DRIVER_SCAN = "vrcforge_scan_blendshape_drivers"
_PARAMETER_WRITE = "vrcforge_gesture_manager_set_parameter"
_PARAMETER_READ = "vrcforge_gesture_manager_status"
_OBJECT_READS = frozenset({
    "vrcforge_get_gameobject", "vrcforge_get_property", "vrcforge_get_component",
    "vrcforge_read_avatar_descriptor", "vrcforge_inspect_modular_avatar_component",
})


def is_evidence_observation(tool: str) -> bool:
    return tool in CAPTURE_TOOLS | _OBJECT_READS | {_BLENDSHAPE_SCAN, _DRIVER_SCAN, _PARAMETER_READ}


def _named_paths(source: Mapping[str, Any], *fields: str) -> set[str]:
    return {value.strip("/") for key in fields if _nonempty_text(value := source.get(key))}


def _rows(result: Mapping[str, Any], *fields: str):
    for key in fields:
        for row in result.get(key) or ():
            if isinstance(row, Mapping):
                yield row


def _avatar(receipt: Mapping[str, Any]) -> str:
    result, args = receipt["result"], receipt["arguments"]
    selected = result.get("selectedAvatar")
    return str(result.get("avatarPath") or (selected if isinstance(selected, str) else ensure_dict(selected).get("avatarPath"))
               or args.get("avatarPath") or args.get("avatar_path") or "").strip("/")


def _targets(receipt: Mapping[str, Any]) -> set[str]:
    result, args = receipt["result"], receipt["arguments"]
    fields = ("rendererPath", "gameObjectPath", "game_object_path", "objectPath", "targetPath", "avatarPath")
    specific = fields[:-1]
    tool = receipt["tool"]
    if tool in {_BLENDSHAPE_SCAN, _DRIVER_SCAN}:
        # A requested path alone does not prove it was found or inspected.
        return {path for row in _rows(result, "blendshapes", "otherActiveBlendshapes", "nonZeroByRenderer", "drivers", "renderers")
                if "totalBlendshapeCount" not in row or row["totalBlendshapeCount"] > 0
                for path in _named_paths(row, "rendererPath")}
    rows = _rows(result, "appliedAdjustments", "configured", "changes")
    targets = {path for row in rows for path in _named_paths(row, *specific)}
    return (targets | _named_paths(result, *specific) | _named_paths(args, *specific)
            or _named_paths(ensure_dict(result.get("target")), *fields)
            or {_avatar(receipt)} - {""})


def _compatible_avatar(avatar: str, receipt: Mapping[str, Any]) -> bool:
    other = _avatar(receipt)
    result = receipt["result"]
    paths = _targets(receipt)
    if receipt["tool"] in CAPTURE_TOOLS:
        for row in [result, *_rows(result, "captures")]:
            camera = row.get("cameraEvidence") or ensure_dict(row.get("capture")).get("cameraEvidence")
            paths.update(_named_paths(ensure_dict(camera), "targetPath"))
    return not avatar or (other == avatar if other else any(
        path == avatar or path.startswith(avatar + "/") for path in paths
    ))


def _recorded_receipts(steps, created_at: str):
    for step in steps:
        if step.get("historical") and not step.get("harnessObservedAt"):
            continue
        at = step.get("harnessObservedAt")
        if created_at and (not at or at < created_at):
            continue
        result, outcome = ensure_dict(step.get("result")), ensure_dict(step.get("outcome"))
        kind, tool = step.get("kind", ""), step.get("tool", "")
        args = ensure_dict(step.get("harnessArguments") or step.get("arguments"))
        ref = (step.get("receiptId") or result.get("captureId") or result.get("captureEvidenceId")
               or ensure_dict(step.get("resultRead")).get("resultRef") or step.get("actionId"))
        status = "applied" if step.get("historical") and kind == "write" and outcome.get("status") == "done" else step.get("status", "")
        receipt = None
        if not (result.get("ok") is False or result.get("error") or step.get("error") or step.get("supersededBy")):
            receipt = accepted_receipt(tool, kind, ref, args, result, outcome, status=status)
        if kind == "write" and (receipt and tool == "vrcforge_restore_checkpoint" or not receipt and any(
            facts.get("mutationStarted") is True or facts.get("committed") is True for facts in (outcome, result)
        )):
            receipt = {"id": ref, "kind": kind, "tool": tool, "arguments": args, "result": result, "unsettled": True}
        if receipt:
            receipt["refs"] = step_refs(step) | {ref}
            yield receipt


def _shape_weights(rows, *, requested: bool) -> dict[tuple[str, str], float]:
    weights = {}
    for row in rows:
        shape = row.get("blendshapeName") or row.get("name") or row.get("blendshape")
        path = row.get("rendererPath")
        weight = row.get("targetWeight", row.get("weight", row.get("value"))) if requested else row.get("currentWeight")
        if _nonempty_text(shape) and _nonempty_text(path) and type(weight) in (int, float):
            weights[path.strip("/"), shape] = weight
    return weights


def _independent_readback(write, read, targets) -> bool:
    if read["tool"] == _BLENDSHAPE_SCAN and not read["result"].get("nonZeroOnly"):
        if write["tool"] != "vrcforge_apply_blendshapes" and not write["result"].get("appliedAdjustments"):
            return False
        observed = _shape_weights(_rows(read["result"], "blendshapes"), requested=False)
        expected = _shape_weights(_rows(write["result"], "appliedAdjustments"), requested=True)
        expected = {key: value for key, value in expected.items() if key[0] in targets}
        return bool(expected) and all(observed.get(key) == value for key, value in expected.items())
    return read["tool"] in _OBJECT_READS and write["tool"] != "vrcforge_apply_blendshapes"


def _closeup(receipt, check, avatar, targets) -> bool:
    result = receipt["result"]
    if receipt["tool"] not in CAPTURE_TOOLS or result.get("readbackVerified") is not True:
        return False
    for row in [result, *_rows(result, "captures")]:
        capture = ensure_dict(row.get("capture"))
        camera = ensure_dict(row.get("cameraEvidence") or capture.get("cameraEvidence"))
        if not (_compatible_avatar(avatar, receipt)
                or avatar and any(path == avatar or path.startswith(avatar + "/")
                                  for path in _named_paths(camera, "targetPath"))):
            continue
        focus = row.get("focusRegion") or capture.get("focusRegion")
        framing = row.get("framingKind") or capture.get("framingKind")
        scope = row.get("captureScope") or capture.get("captureScope")
        region = check.get("region")
        focus_paths = _named_paths(row, "rendererPath", "focusRendererPath") | _named_paths(camera, "targetPath")
        if focus and region and focus != region and not set(targets).intersection(focus_paths):
            continue
        if framing == "region_closeup" or focus or set(targets).intersection(focus_paths - {avatar}):
            return True
        if scope and scope != "avatar" and (not region or scope == region):
            return True
        # Older Core reports captureScope=avatar for free camera even when
        # the actual verified camera pose frames a region.
        if ((row.get("cameraMode") or capture.get("cameraMode")) == "free"
                and camera.get("position") and camera.get("target")):
            return True
    return False


def _parameter_value(receipt, avatar, parameter, manager):
    for row in _rows(receipt["result"], "managers"):
        if (row.get("avatarPath") or "").strip("/") != avatar or row.get("managerPath") != manager:
            continue
        for param in _rows(row, "parameters"):
            if (param.get("name") or param.get("parameterName")) == parameter:
                return param.get("value")
    return None


def _wardrobe_roundtrip(receipts, avatar, rejected):
    for start in range(len(receipts) - 1, -1, -1):
        change = receipts[start]
        if change["tool"] != _PARAMETER_WRITE or _avatar(change) != avatar:
            continue
        result = change["result"]
        parameter, manager = result.get("parameterName"), result.get("managerPath")
        initial, away = result.get("beforeValue"), result.get("afterValue")
        if (not parameter or not manager or initial is None or away is None or initial == away
                or result.get("readbackVerified") is not True):
            continue
        away_observed = restored = False
        for receipt in receipts[start + 1:]:
            if _avatar(receipt) and _avatar(receipt) != avatar:
                continue
            if receipt["tool"] == _PARAMETER_WRITE:
                row = receipt["result"]
                if row.get("parameterName") == parameter and row.get("managerPath") == manager:
                    if restored or row.get("beforeValue") != away or row.get("readbackVerified") is not True:
                        break
                    away = row.get("afterValue")
                    restored = away == initial
                    if restored and not away_observed:
                        break
            elif not rejected.intersection(receipt["refs"]):
                if receipt["tool"] == _PARAMETER_READ:
                    value = _parameter_value(receipt, avatar, parameter, manager)
                    if restored and value == initial:
                        return receipt["id"]
                    away_observed |= not restored and value == away
                elif (receipt["tool"] in CAPTURE_TOOLS and _compatible_avatar(avatar, receipt)
                      and receipt["result"].get("readbackVerified") is True):
                    if restored:
                        return receipt["id"]
                    away_observed = True
    return None


def _harness_evidence_ref(check, receipts, rejected):
    explicit_target = _named_paths(check, "rendererPath", "targetPath")
    avatar = str(check.get("avatarPath") or "").strip("/")
    kind = check["requiredEvidenceKind"]
    writes = []
    for index, receipt in enumerate(receipts):
        if receipt["kind"] != "write" or is_evidence_observation(receipt["tool"]) or receipt["tool"] == _PARAMETER_WRITE:
            continue
        targets = _targets(receipt)
        if (receipt.get("unsettled") and not targets
                or targets and _compatible_avatar(avatar, receipt) and (not explicit_target or explicit_target <= targets)):
            writes.append((index, receipt))
    if not writes:
        return None
    index, write = writes[-1]
    if write.get("unsettled"):
        return None
    avatar = avatar or _avatar(write)
    targets = explicit_target or _targets(write)
    if kind == "wardrobe_roundtrip_readback":
        return _wardrobe_roundtrip(receipts[index + 1:], avatar, rejected) if avatar else None
    if not targets:
        return None
    for receipt in reversed(receipts[index + 1:]):
        if rejected.intersection(receipt["refs"]):
            continue
        if kind == "region_closeup_capture" and _closeup(receipt, check, avatar, targets):
            return receipt["id"]
        if receipt["kind"] not in {"read", "skill"} or not _compatible_avatar(avatar, receipt) or not targets <= _targets(receipt):
            continue
        if kind == "post_write_readback" and _independent_readback(write, receipt, targets):
            return receipt["id"]
        if kind == "sibling_and_driver_check" and (receipt["tool"] == _DRIVER_SCAN or (
            receipt["tool"] == _BLENDSHAPE_SCAN and (
                isinstance(receipt["result"].get("otherActiveBlendshapes"), list)
                or receipt["result"].get("nonZeroOnly") is True and receipt["result"].get("collapsedToCountsOnly") is False
            )
        )):
            return receipt["id"]
    return None


def verify_harness_checks_evidence(entry, previous, evidence) -> None:
    if entry["status"] != "completed":
        return
    checks = _checks(entry)
    if not checks or previous.get("status") == "completed":
        return
    rejected = set(previous.get("rejectedVisualActionIds") or ())
    open_checks = [check for check in checks if check["status"] == "open" or check.get("evidenceRef") in rejected]
    if not open_checks or evidence is None:
        return
    steps, epoch = evidence()
    receipts = list(_recorded_receipts(steps, previous.get("createdAt") or ""))
    verified, missing = {}, []
    for check in open_checks:
        if ref := _harness_evidence_ref(check, receipts, rejected):
            verified[check["checkId"]] = {**check, "status": "verified", "evidenceRef": ref, "verifiedAtEpoch": epoch}
        else:
            missing.append(f"{check['checkId']} ({check['requiredEvidenceKind']})")
    if missing:
        raise AgentGatewayError("Missing TODO evidence: " + ", ".join(missing), status_code=409)
    entry["harnessChecks"] = [verified.get(check["checkId"], check) for check in checks]
