"""Disk-only checkpoint publication while the project has no editor owner."""
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from backend.approval import restore_authorization
from backend.workspace import processes


_project = ContextVar("offline_restore_project", default=None)


def select_archive(checkpoint, params, prepare_handler):
    """An approved archive needs either confirmed absence or actual editor preparation."""
    if checkpoint.get("strategy") != "archive" or not restore_authorization.approved(checkpoint, params):
        return None, None
    root = Path(checkpoint["projectRoot"])
    if processes.project_editor_state(root) == "absent":
        return root, None
    if prepare_handler is None:
        return None, {"ok": False, "status": "restore_prepare_failed", "checkpoint": checkpoint,
                      "error": "Cannot confirm Unity is closed and Unity restore preparation is unavailable.",
                      "mutationStarted": False, "committed": False}
    return None, None


@contextmanager
def publication_scope(root):
    """Keep authority private to this synchronous restore, never in tool arguments."""
    token = _project.set(root)
    try:
        yield
    finally:
        _project.reset(token)


def active():
    return _project.get() is not None


def check_publication():
    # Staging and backing up a large project can take long enough to open Unity.
    root = _project.get()
    if root is not None and processes.project_editor_state(root) != "absent":
        raise ValueError("Cannot confirm Unity is still closed for this project. No files were replaced.")


def verify(owner, checkpoint, payload):
    """Read back the actual archive scope. A matching disk is not a Unity readback."""
    evidence = owner._preview_restore_checkpoint_locked({
        "checkpointId": checkpoint["id"], "restoreMode": checkpoint.get("restoreMode"),
    })
    if (not evidence.get("ok") or evidence.get("changedFiles") or evidence.get("conflicts")
            or evidence.get("afterStateSkippedFiles")):
        payload.update(ok=False, status="restore_disk_verification_failed", diskVerified=False,
                       restored=False, partialRestore=True, checkpointRecoveryRequired=True,
                       error=evidence.get("error") or "Checkpoint files differ after restore.",
                       remainingChanges=evidence.get("changedFiles", []), conflicts=evidence.get("conflicts", []))
        return
    payload.update(
        status="pending", restored=False, diskRestored=True, diskVerified=True,
        committed=True, commitState="committed", persistenceState="persisted",
        unityReloadPending=True, verified=False, recoveryVerified=False,
        unityReload={"ok": False, "status": "pending", "reason": "editor_offline"},
        message="Checkpoint files restored and verified on disk. Unity reload and verification are pending.",
    )
