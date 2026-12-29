"""The applying host approval shared by archive publication and Unity recovery."""
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path


_restore = ContextVar("transaction_restore_approval", default=None)


@contextmanager
def applying(approval):
    """Carry the actual applying approval, never a caller-supplied restore flag."""
    token = _restore.set(approval)
    try:
        yield
    finally:
        _restore.reset(token)


def current():
    return _restore.get() or {}


def _manual_restore(approval, checkpoint, params):
    cid, root = checkpoint.get("id"), checkpoint.get("projectRoot")
    if not (cid and root and approval.get("targetTool") == "vrcforge_restore_checkpoint"
            and approval.get("requiresExplicitApproval") is True and approval.get("approvedAt")
            and approval.get("id") and not approval.get("autoApproved")
            and Path(approval.get("projectRoot") or "") == Path(root)):
        return False
    mode = checkpoint.get("restoreMode") or "operation"
    for values in (approval.get("arguments") or {}, params):
        if (values.get("_vrcforge_incident_restore_auto") or values.get("_vrcforge_owned_rollback")
                or {values[k] for k in ("checkpointId", "checkpoint_id") if values.get(k)} != {cid}
                or (values.get("restoreMode") or "operation") != mode
                or any(Path(values[k]) != Path(root) for k in ("projectRoot", "project_root", "projectPath", "project_path")
                       if values.get(k))):
            return False
    return True


def approved(checkpoint, params):
    """Only the host's applying restore approval can authorize publication."""
    approval = current()
    return bool(approval.get("status") == "applying" and approval.get("executionId")
                and _manual_restore(approval, checkpoint, params))


def reviewed_history(approval, args):
    """The recovery owner still verifies the live archive and reviewed differences."""
    if not approval or approval.get("status") not in {"approved", "applying"} or args.get("restoreMode") != "history":
        return False
    preview = approval.get("preview") or {}
    preview = preview.get("checkpointPreview") or preview
    checkpoint = preview.get("checkpoint") or {}
    return (preview.get("ok") is True and isinstance(preview.get("changedFiles"), list)
            and checkpoint.get("restoreMode") == "history" and checkpoint.get("strategy") in {"archive", "git"}
            and _manual_restore(approval, checkpoint, args))
