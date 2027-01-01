"""Pure domain helpers for in-memory Unity scene precision checkpoints."""
from __future__ import annotations

import secrets
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend.approval.checkpoints import CHECKPOINT_RECORD_SCHEMA
from backend.common.values import ensure_dict, ensure_list, utc_now_iso

_CONTROLLED_RECEIPT_KEYS = (
    "structuredContent",
    "payload",
    "result",
    "data",
    "instantiate",
    "unpack",
    "setup",
    "setupOutfit",
    "steps",
    "receipt",
    "stepResults",
    "results",
)
_NON_EXECUTED_STATUSES = frozenset({
    "pending",
    "not_executed",
    "denied",
    "rejected",
    "cancelled",
    "canceled",
})


def new_checkpoint_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    return f"ckpt_{stamp}_{secrets.token_hex(3)}"


def _normalized_scene_path(value: Any) -> str:
    raw = str(value or "").strip()
    return "" if raw.startswith("untitled:") else raw


def collect_scene_journal_evidence(
    result: Any,
    *,
    fallback_session_token: str = "",
    fallback_scene_path: str = "",
    fallback_scene_guid: str = "",
    extra_sources: Iterable[Any] = (),
) -> dict[str, Any]:
    """Extract ordered unique journal IDs and session/scene identity from actual execution receipts."""
    journal_ids: list[str] = []
    session_token = str(fallback_session_token or "").strip()
    scene_path = _normalized_scene_path(fallback_scene_path)
    scene_guid = str(fallback_scene_guid or "").strip()
    visited: set[int] = set()

    def add_journal_id(raw: Any) -> None:
        if isinstance(raw, str):
            jid = raw.strip()
            if jid and jid not in journal_ids:
                journal_ids.append(jid)

    def collect(node: Any, depth: int) -> None:
        nonlocal session_token, scene_path, scene_guid
        if depth > 7 or node is None:
            return
        if isinstance(node, (dict, list)):
            node_id = id(node)
            if node_id in visited:
                return
            visited.add(node_id)
        if isinstance(node, Mapping):
            if node.get("preview") is True:
                return
            node_status = str(node.get("status") or "").strip().casefold()
            has_child_container = any(key in node for key in _CONTROLLED_RECEIPT_KEYS)
            skip_self_ids = (
                node_status in _NON_EXECUTED_STATUSES or node.get("pending") is True
                or (
                    not has_child_container
                    and (node.get("mutationStarted") is False or node.get("changed") is False)
                )
            )
            if not skip_self_ids:
                raw_list = node.get("sceneMutationJournalIds")
                if isinstance(raw_list, list):
                    for item in raw_list:
                        add_journal_id(item)
                add_journal_id(node.get("sceneMutationJournalId"))
                raw_token = node.get("sessionToken") or node.get("coreInstanceId")
                if isinstance(raw_token, str) and raw_token.strip():
                    session_token = raw_token.strip()
                raw_scene = node.get("scenePath")
                if isinstance(raw_scene, str) and raw_scene.strip() and not scene_path:
                    scene_path = _normalized_scene_path(raw_scene)
                raw_guid = node.get("sceneGuid")
                if isinstance(raw_guid, str) and raw_guid.strip() and not scene_guid:
                    scene_guid = raw_guid.strip()
            for key in _CONTROLLED_RECEIPT_KEYS:
                if key in node:
                    collect(node[key], depth + 1)
        elif isinstance(node, list):
            for item in node:
                collect(item, depth + 1)

    collect(result, 0)
    for source in extra_sources:
        collect(source, 0)
    return {
        "journalIds": journal_ids,
        "sessionToken": session_token,
        "scenePath": scene_path,
        "sceneGuid": scene_guid,
    }


def is_non_executable_scene_write(
    arguments: Mapping[str, Any] | None,
    result: Any,
    domain_receipt: Mapping[str, Any] | None,
    pending_receipt: Any,
) -> bool:
    """Return True when the call is preview, pending, rejected, or did not execute."""
    args = ensure_dict(arguments)
    if args.get("preview") is True:
        return True
    nested_args = args.get("arguments") if isinstance(args.get("arguments"), Mapping) else args.get("params")
    if isinstance(nested_args, Mapping) and nested_args.get("preview") is True:
        return True
    if pending_receipt is not None:
        return True
    if isinstance(result, Mapping):
        if result.get("preview") is True:
            return True
        if str(result.get("status") or "").strip().casefold() in _NON_EXECUTED_STATUSES:
            return True
    receipt = ensure_dict(domain_receipt)
    if receipt.get("preview") is True:
        return True
    if str(receipt.get("status") or "").strip().casefold() in _NON_EXECUTED_STATUSES:
        return True
    return False


def build_post_write_scene_precision_record(
    *,
    project_root: Path,
    target_tool: str,
    evidence: Mapping[str, Any],
    arguments: Mapping[str, Any] | None = None,
    approval_id: str = "",
    operation_id: str = "",
    execution_id: str = "",
    execution_target_digest: str = "",
    tool_definition_digest: str = "",
) -> dict[str, Any]:
    """Build one ready scene_precision checkpoint record for a completed unity_undo write."""
    journal_ids = [str(item).strip() for item in ensure_list(evidence.get("journalIds")) if str(item).strip()]
    if not journal_ids:
        raise ValueError("At least one sceneMutationJournalId is required.")
    now = utc_now_iso()
    args = ensure_dict(arguments)
    execution_target = ensure_dict(args.get("executionTarget"))
    session_token = str(
        evidence.get("sessionToken")
        or ensure_dict(execution_target.get("editor")).get("coreInstanceId")
        or ""
    ).strip()
    scene_info = ensure_dict(execution_target.get("scene"))
    scene_path = _normalized_scene_path(evidence.get("scenePath") or scene_info.get("assetPath"))
    scene_guid = str(evidence.get("sceneGuid") or scene_info.get("guid") or "").strip()
    resolved_operation_id = str(operation_id or approval_id or "").strip()
    record: dict[str, Any] = {
        "schema": CHECKPOINT_RECORD_SCHEMA,
        "id": new_checkpoint_id(),
        "createdAt": now,
        "boundAt": now,
        "approvalId": str(approval_id or "").strip(),
        "operationId": resolved_operation_id,
        "targetTool": str(target_tool or "").strip(),
        "projectRoot": str(Path(project_root).resolve()),
        "ok": True,
        "status": "ready",
        "strategy": "scene_precision",
        "rollbackScope": "scene_in_memory",
        "touchesDiskFiles": False,
        "journalBound": True,
        "sceneMutationJournalId": journal_ids[-1],
        "sceneMutationJournalIds": journal_ids,
        "sessionToken": session_token,
        "coreInstanceId": session_token,
        "scenePath": scene_path,
        "sceneGuid": scene_guid,
        "consumedAt": "",
        "pathspecs": [],
        "executionTarget": execution_target,
    }
    if execution_id:
        record["executionId"] = str(execution_id).strip()
    if execution_target_digest:
        record["executionTargetDigest"] = str(execution_target_digest).strip()
    if tool_definition_digest:
        record["toolDefinitionDigest"] = str(tool_definition_digest).strip()
    return record


def record_unity_undo_scene_precision(
    *,
    result: Any,
    domain_receipt: Mapping[str, Any] | None,
    pending_receipt: Any,
    skip_receipt: dict[str, Any],
    approval: dict[str, Any] | None,
    call_trace: dict[str, Any] | None,
    target_tool: str,
    arguments: Mapping[str, Any] | None,
    execution_id: str,
    operation_id: str,
    approval_id: str,
    project_root: Path | None,
    extra_sources: Iterable[Any],
    resolve_project_root: Any,
    create_checkpoint: Any,
    append_audit: Any,
) -> dict[str, Any] | None:
    """Persist one ready scene_precision checkpoint after a unity_undo write with journal IDs."""
    if is_non_executable_scene_write(arguments, result, domain_receipt, pending_receipt):
        return None
    from unity_mcp_core_client import get_cached_session_token

    args = ensure_dict(arguments)
    resolved_root = resolve_project_root(args) or project_root
    fallback_token = (
        str(get_cached_session_token(resolved_root) or "").strip() if resolved_root is not None else ""
    )
    evidence = collect_scene_journal_evidence(
        result, fallback_session_token=fallback_token, extra_sources=extra_sources,
    )
    if not evidence["journalIds"]:
        return None
    try:
        if resolved_root is None:
            raise ValueError("No Unity project root was available to record scene undo.")
        approval_map = ensure_dict(approval)
        record = build_post_write_scene_precision_record(
            project_root=Path(resolved_root),
            target_tool=target_tool or str(approval_map.get("targetTool") or ""),
            evidence=evidence,
            arguments=args,
            approval_id=approval_id or str(approval_map.get("id") or ""),
            operation_id=operation_id or str(approval_map.get("operationId") or approval_id or ""),
            execution_id=execution_id or str(approval_map.get("executionId") or ""),
            execution_target_digest=str(approval_map.get("executionTargetDigest") or ""),
            tool_definition_digest=str(approval_map.get("toolDefinitionDigest") or ""),
        )
        created = create_checkpoint(Path(resolved_root), record)
    except Exception as exc:  # noqa: BLE001 - preserve the executed write; never retry.
        failure_notice = {
            "preWriteCheckpointSkipped": True,
            "checkpointSkipReason": "unity_undo",
            "rollbackAvailable": False,
            "checkpointRecordFailed": True,
            "checkpointRecordError": str(exc)[:500],
            "checkpointWarning": "写入已在 Unity 内存中完成，但内存撤销记录未能保存到本地检查点日志，无法从此检查点撤销。",
        }
        skip_receipt.update(failure_notice)
        if approval is not None:
            approval.update(failure_notice)
        if call_trace is not None:
            call_trace.update(failure_notice)
        append_audit({
            "event": "scene_precision_checkpoint_record_failed",
            "targetTool": target_tool,
            "approvalId": approval_id,
            "operationId": operation_id,
            "executionId": execution_id,
            "projectRoot": str(resolved_root or ""),
            "sceneMutationJournalIds": evidence["journalIds"],
            "error": str(exc)[:500],
        })
        return None
    skip_receipt.pop("checkpointSkipped", None)
    skip_receipt.update({
        "preWriteCheckpointSkipped": True,
        "checkpointSkipReason": "unity_undo",
        "rollbackAvailable": True,
        "rollbackScope": "scene_in_memory",
    })
    if approval is not None:
        approval.pop("checkpointSkipped", None)
        approval.update(skip_receipt)
        approval["checkpoint"] = created
    if call_trace is not None:
        call_trace.pop("checkpointSkipped", None)
        call_trace.update(skip_receipt)
    return created


def attach_scene_undo_receipt_fields(payload: dict[str, Any], skip_info: Mapping[str, Any]) -> None:
    if skip_info.get("checkpointRecordFailed"):
        keys = ("checkpointRecordFailed", "checkpointRecordError", "checkpointWarning", "rollbackAvailable")
    elif skip_info.get("rollbackScope") == "scene_in_memory":
        keys = ("preWriteCheckpointSkipped", "checkpointSkipReason", "rollbackAvailable", "rollbackScope")
    else:
        return
    for key in keys:
        if key in skip_info:
            payload[key] = skip_info[key]


def should_record_write_return_on_error(checkpoint: Any, skip_receipt: Mapping[str, Any] | None, *, started: bool = True) -> bool:
    if checkpoint:
        return bool(
            checkpoint.get("status") in {"pending_operation", "pending_journal"}
            or checkpoint.get("strategy") == "scene_precision"
            or (checkpoint.get("assetFootprint") and checkpoint.get("ok"))
        )
    return bool(started and isinstance(skip_receipt, Mapping) and skip_receipt.get("checkpointSkipReason") == "unity_undo")


def format_scene_skip_reasons(skipped_edits: Iterable[Any]) -> str:
    """Render concise user-facing skip reasons from Core skippedUserEdits entries."""
    parts: list[str] = []
    for item in skipped_edits:
        if isinstance(item, Mapping):
            target = str(item.get("target") or item.get("path") or item.get("kind") or "").strip()
            reason = str(item.get("reason") or item.get("detail") or item.get("message") or "").strip()
            if target and reason:
                parts.append(f"{target}（{reason}）")
            elif reason or target:
                parts.append(reason or target)
        elif isinstance(item, str) and item.strip():
            parts.append(item.strip())
    return "；".join(parts[:8])


def map_scene_precision_restore_result(
    checkpoint: Mapping[str, Any],
    consumed_record: dict[str, Any],
    rollback_result: Mapping[str, Any],
    notice: str,
) -> dict[str, Any]:
    """Map an ok=True Core scene rollback receipt after marking the checkpoint consumed."""
    reverted_items = ensure_list(rollback_result.get("revertedItems"))
    skipped_edits = ensure_list(rollback_result.get("skippedUserEdits"))
    raw_reverted = rollback_result.get("revertedCount")
    reverted_count = (
        raw_reverted
        if isinstance(raw_reverted, int) and not isinstance(raw_reverted, bool)
        else len(reverted_items)
    )
    raw_skipped = rollback_result.get("skippedCount")
    skipped_count = (
        raw_skipped
        if isinstance(raw_skipped, int) and not isinstance(raw_skipped, bool)
        else len(skipped_edits)
    )
    raw_status = str(rollback_result.get("status") or "").strip()
    is_partial = bool(rollback_result.get("partialRestore") or raw_status == "partial")
    save_notice = str(rollback_result.get("sceneSaveNotice") or notice)
    checkpoint_id = str(checkpoint.get("id") or "")

    if not is_partial and reverted_count == 0 and skipped_count > 0:
        skip_reasons = format_scene_skip_reasons(skipped_edits) or "目标对象或属性已被后续修改或状态变化"
        error_msg = (
            f"未撤回任何场景改动（已跳过 {skipped_count} 项：{skip_reasons}）。"
            "该一次性场景回滚点已消费，不能重复撤销。"
        )
        return {
            "ok": False,
            "restored": False,
            "checkpointId": checkpoint_id,
            "checkpoint": consumed_record,
            "strategy": "scene_precision",
            "rollbackScope": "scene_in_memory",
            "touchesDiskFiles": False,
            "status": "failed",
            "errorCode": "scene_undo_changed_nothing",
            "code": "scene_undo_changed_nothing",
            "reason": skip_reasons,
            "error": error_msg,
            "message": error_msg,
            "what": f"未能撤回任何场景改动（已跳过 {skipped_count} 项），该一次性回滚点已消费。",
            "why": skip_reasons,
            "next": {
                "action": "follow_instruction",
                "instruction": "请先读回当前场景对象与属性确认最新状态；该回滚点已消费，无法重试。",
            },
            "revertedItems": reverted_items,
            "revertedCount": 0,
            "skippedUserEdits": skipped_edits,
            "skippedCount": skipped_count,
            "consumed": True,
            "retryable": False,
            "partialRestore": False,
            "snapshotLost": False,
            "mutationStarted": False,
            "committed": False,
            "commitState": "no_change",
            "sceneSaved": False,
            "saved": False,
            "persistenceState": "in_memory",
            "sceneSaveNotice": save_notice,
            "note": save_notice,
            "unitySceneRollback": dict(rollback_result),
        }

    status = (
        "partial"
        if is_partial
        else "rolled_back_with_skips"
        if (reverted_count > 0 and skipped_count > 0)
        else "restored" if raw_status in {"", "rolled_back"} else raw_status
    )
    payload = {
        "ok": True,
        "restored": not is_partial,
        "checkpointId": checkpoint_id,
        "checkpoint": consumed_record,
        "strategy": "scene_precision",
        "rollbackScope": "scene_in_memory",
        "touchesDiskFiles": False,
        "status": status,
        "revertedItems": reverted_items,
        "revertedCount": reverted_count,
        "skippedUserEdits": skipped_edits,
        "skippedCount": skipped_count,
        "partialRestore": is_partial,
        **{key: rollback_result[key] for key in ("what", "why", "next") if key in rollback_result},
        "snapshotLost": False,
        "sceneSaved": False,
        "saved": False,
        "persistenceState": "in_memory",
        "sceneSaveNotice": save_notice,
        "note": save_notice,
        "unitySceneRollback": dict(rollback_result),
    }
    # A consumed snapshot alone does not prove that the intended fields were restored.
    if (raw_status == "rolled_back" and checkpoint_id and rollback_result.get("checkpointId") == checkpoint_id
            and checkpoint.get("sessionToken") and checkpoint.get("sceneMutationJournalIds")
            and rollback_result.get("sceneSaved") is False and not rollback_result.get("snapshotLost")
            and not skipped_edits and reverted_count == len(reverted_items)
            and scene_restore_verified(checkpoint, payload)):
        payload.update(verified=True, inMemoryReadback=True, readbackVerified=True,
                       readback={"checkpointId": checkpoint_id, "persisted": False,
                                 "journalEntryIds": rollback_result["journalEntryIds"],
                                 "revertedCount": reverted_count, "skippedCount": 0})
    return payload


def bind_scene_journal(checkpoint, result, receipt, extra_sources=()):
    """Keep the original disk baseline and bind the editor's actual mutation receipts to it."""
    from unity_mcp_core_client import get_cached_session_token

    prepared = ensure_dict(checkpoint.get("unityPrepare"))
    evidence = collect_scene_journal_evidence(result, extra_sources=extra_sources)
    ids = list(dict.fromkeys([*ensure_list(checkpoint.get("sceneMutationJournalIds")), *evidence["journalIds"]]))
    scene = checkpoint.get("strategy") == "scene_precision"
    if not ids:
        if receipt.get("changed") is False and receipt.get("mutationStarted") is False:
            if scene and not receipt.get("pending"):
                return {**checkpoint, "status": "ready", "noOp": True, "journalBound": False, "boundAt": utc_now_iso()}
        elif (scene or receipt.get("scenePath") or receipt.get("sceneSaved") is False) and (
            receipt.get("inMemoryReadback") is True or (receipt.get("mutationStarted") and receipt.get("checkpointRecoveryRequired"))
        ):
            return {**checkpoint, "sceneJournalMissing": True}
        return checkpoint
    session = (evidence["sessionToken"] or checkpoint.get("sessionToken") or checkpoint.get("coreInstanceId")
               or prepared.get("sessionToken") or prepared.get("coreInstanceId")
               or get_cached_session_token(checkpoint["projectRoot"]) or "")
    bound = {**checkpoint, "journalBound": True, "sceneMutationJournalId": ids[-1],
             "sceneMutationJournalIds": ids, "sessionToken": session, "coreInstanceId": session,
             "scenePath": checkpoint.get("scenePath") or evidence["scenePath"] or prepared.get("scenePath", ""),
             "sceneGuid": checkpoint.get("sceneGuid") or evidence["sceneGuid"] or prepared.get("sceneGuid", ""),
             "boundAt": utc_now_iso()}
    if scene:
        bound["status"] = "ready"
        bound.pop("expiresAt", None)
    return bound


def scene_only_restore(checkpoint):
    """An empty operation diff with journal evidence never needs a scene reload or disk publication."""
    if checkpoint.get("restoreMode") == "history":
        return False
    if checkpoint.get("rollbackScope") == "scene_in_memory" and checkpoint.get("journalBound"):
        return True
    return checkpoint.get("strategy") == "scene_precision" or (
        checkpoint.get("restoreMode") == "operation" and checkpoint.get("fileChanges") == {}
        and not checkpoint.get("afterStateSkippedFiles")
        and bool(checkpoint.get("journalBound") or checkpoint.get("sceneJournalMissing"))
    )


def archive_scene_preview(checkpoint):
    if checkpoint.get("restoreMode") == "history" or not (checkpoint.get("journalBound") or checkpoint.get("sceneJournalMissing")):
        return {}
    return {"journalEntryIds": checkpoint.get("sceneMutationJournalIds", []), "scenePath": checkpoint.get("scenePath", ""),
            "sceneGuid": checkpoint.get("sceneGuid", ""), "sceneJournalMissing": bool(checkpoint.get("sceneJournalMissing")),
            "rollbackScope": "scene_and_files", "touchesDiskFiles": True}


def merge_scene_restore(checkpoint, payload, restore):
    """File publication has its own result. Never apply a saved scene twice."""
    path = checkpoint.get("scenePath")
    change = ensure_dict(ensure_dict(checkpoint.get("fileChanges")).get(path))
    if checkpoint.get("sceneJournalSaved") or (change and change.get("before") != change.get("after")):
        payload["sceneRestoreMode"] = "disk_reload"
        return
    if checkpoint.get("consumedAt"):
        payload["sceneRestoreMode"] = "already_consumed"
        return
    if payload.get("unityReloadPending") or checkpoint.get("sceneJournalMissing"):
        scene = {"ok": False, "snapshotLost": True, "errorCode": "scene_snapshot_lost",
                 "error": "The scene journal is unavailable. Only the verified disk changes were restored."}
    else:
        scene = restore(checkpoint)
    payload["sceneRestore"] = scene
    for key in ("revertedCount", "revertedItems", "skippedCount", "skippedUserEdits", "snapshotLost", "sceneSaveNotice"):
        if key in scene:
            payload[key] = scene[key]
    if scene.get("checkpoint"):
        payload["checkpoint"] = scene["checkpoint"]
    if not scene.get("ok") or scene.get("partialRestore") or scene.get("skippedCount"):
        payload.update(restored=False, status="partial", partialRestore=True, committed=False, commitState="partial")
        if scene.get("error"):
            payload["error"] = scene["error"]


def bind_supervised_scene(checkpoint, operation):
    """Use only returned members. No file ownership can be inferred from an interrupted group."""
    if operation.get("kind") != "supervised" or not operation.get("terminal") or checkpoint.get("journalBound"):
        return checkpoint
    rows = operation.get("receipts", [])
    current = operation.get("current") or {}
    journal = bind_scene_journal(checkpoint, [*rows, current], {})
    if not journal.get("journalBound"):
        return checkpoint
    journal["scenePath"] = journal.get("scenePath") or operation["scope"].get("scene", "")
    if any(row["readback"].get("sceneSaved") is True for row in rows):
        journal["sceneJournalSaved"] = True
    elif (all(row["persistence"] == "memory" or not row["changed"] for row in rows)
          and (not current or current.get("notExecuted") or current.get("mutationStarted") is False
               or current.get("inMemoryReadback") is True and current.get("sceneMutationJournalId"))):
        journal.update(rollbackScope="scene_in_memory", touchesDiskFiles=False)
    return journal


def scene_restore_verified(checkpoint, payload):
    result = ensure_dict(payload.get("unitySceneRollback"))
    return (result.get("ok") is True and result.get("journalEntryIds") == checkpoint.get("sceneMutationJournalIds")
            and (result.get("sessionToken") or result.get("coreInstanceId")) == checkpoint.get("sessionToken")
            and result.get("revertedCount", 0) > 0 and result.get("skippedCount") == 0
            and not result.get("partialRestore"))
