"""Bind the actual safety archive to its recovery before publishing files."""
from backend.approval import restore_readback
from backend.common.values import ensure_dict, ensure_list
from backend.unity.transaction_contract import NAME


def fields(recovery, backup, backup_id):
    try:
        count = int(recovery.get("restoreAttemptCount") or 0)
    except (TypeError, ValueError):
        count = 0
    previous = [str(item).strip() for item in ensure_list(recovery.get("restoreSafetyCheckpointIds"))
                if str(item).strip()]
    return {
        "restoreAttemptCount": count + 1,
        "restoreSafetyCheckpointId": backup_id,
        "restoreSafetyCheckpointIds": [*previous, backup_id],
        "restoreSafetyCheckpoint": {
            "id": backup_id, "strategy": str(backup.get("strategy") or ""),
            "archivePath": str(backup.get("archivePath") or ""),
        },
    }


def record_offline(owner, source, safety=None):
    """An approved retry may resume the same publication or back up a new history diff."""
    if source.get("targetTool") != NAME:
        return
    # Only a checkpoint carrying its own transaction binding can undo a
    # completed group. A legacy checkpoint ID alone selects active work only.
    operation = ensure_dict(source.get("transactionOperation"))
    recovery_id = operation.get("recoveryId")
    recovery = owner._select_apply_recovery(
        {"checkpointId": source["id"], "recoveryId": recovery_id}, include_resolved=bool(recovery_id),
    )
    if not recovery:
        return
    if safety is None:
        sid = source["restorePublication"]["safetyCheckpointId"]
        if recovery.get("restoreSafetyCheckpointId") == sid:
            return
        safety = owner._load_checkpoint(sid)
        if not safety or safety.get("safetyBackupForCheckpointId") != source["id"]:
            raise ValueError("Original restore safety checkpoint is unavailable.")
    if not restore_readback.approved_restore(recovery, source):
        raise ValueError("Offline restore does not match the approved transaction checkpoint.")
    # A previous disk verification cannot witness a new, unfinished publication.
    operation = dict(ensure_dict(recovery.get("transactionOperation")) or operation)
    operation.pop("offlineRestore", None)
    operation.pop("restoreReadbackPending", None)
    owner._append_apply_recovery_entry({
        "id": recovery["id"], "createdAt": recovery.get("createdAt"),
        "status": "unknown", "resolution": "restore_attempt_prepared", "resolvedAt": "",
        "needsUserAttention": True, "transactionOperation": operation,
        "diskRestored": False, "diskVerified": False, "unityReloadPending": False,
        **fields(recovery, safety, safety["id"]),
    })
    return True
