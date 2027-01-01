"""Attach an unfinished disk write to its existing Unity job until terminal readback."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from agent_tool_result_contract import job_receipt, job_status_for_handoff, pending_execution_receipt
from backend.approval.checkpoints import capture_created_asset_post_state
from backend.approval.scene_precision import bind_scene_journal
from backend.unity.job_status import AsyncJobWriter, job_project


def _job_id(value):
    return str(value.get("jobId") or value.get("job_id") or "").strip()


def running_job(result):
    """Dispatching a menu is complete even if its visual result is still unverified."""
    receipt = job_receipt(result)
    if not receipt:
        return ""
    state = receipt.get("unityJobState")
    if isinstance(state, Mapping):
        if state.get("startedForThisJob") is False or (_job_id(state) and _job_id(state) != _job_id(receipt)):
            return ""
        if state.get("status") or state.get("startedForThisJob") is True:
            if state.get("completedAt") or job_status_for_handoff(state.get("status")):
                return ""
            return _job_id(receipt)
    if receipt.get("pending") is False or receipt.get("status") in {"rejected", "not_executed"}:
        return ""
    if receipt.get("pending") is True:
        return _job_id(receipt)
    pending = pending_execution_receipt(result)
    return _job_id(pending) if pending else ""


@dataclass(frozen=True)
class _Job:
    project: str
    token: str
    reader: str
    build: str
    read_once: Callable | None
    checkpoint: dict


class WriteJobCheckpoints:
    """Only the process that witnessed the dispatch may claim new file contents."""

    def __init__(self, lock, checkpoints):
        self._lock = lock
        self._checkpoints = checkpoints
        self._pending = {}

    def defer(self, checkpoint, result, writer, extra_sources=()):
        job = running_job(result)
        if not job:
            return False
        # Keep completed siblings on the private job until its terminal readback.
        checkpoint = bind_scene_journal(checkpoint, result, {}, extra_sources)
        route = writer.handler if writer and isinstance(writer.handler, AsyncJobWriter) else None
        reader = route.status_reader if route else None
        # Long-wait tools supply a one-shot read. Ordinary status tools already do one read.
        read_once = (route.read_once or reader.handler) if reader and reader.polling and not reader.write else None
        project = job_project({"projectPath": checkpoint["projectRoot"]})
        with self._lock:
            self._pending[checkpoint["id"]] = _Job(project, job, reader.name if reader else "",
                                                   route.build_tool if route else "", read_once, checkpoint)
        return True

    def is_pending(self, checkpoint):
        with self._lock:
            return checkpoint["id"] in self._pending

    def finish_footprint(self, checkpoint):
        if (checkpoint or {}).get("assetFootprint") and not self.is_pending(checkpoint):
            self._checkpoints.release_checkpoint(checkpoint["id"])

    def capture(self, checkpoint, receipt, *, result=None, extra_sources=()):
        bound = bind_scene_journal(checkpoint, receipt if result is None else result, receipt, extra_sources)
        if checkpoint.get("strategy") == "scene_precision":
            if bound is not checkpoint:
                self._checkpoints.append_checkpoint(bound)
            return bound
        checkpoint = bound
        footprint = checkpoint.get("assetFootprint")
        if not footprint:
            return self._checkpoints.settle_archive_checkpoint(checkpoint)
        # Observed bytes describe what can be undone, not whether verification passed.
        # Embedded package ownership still requires the approved import's callback and hashes.
        if (checkpoint.get("partialImportOwnership") or "createdAssetPostState" in checkpoint
                or (footprint.get("embeddedPackageRoots") and receipt.get("verified") is not True)):
            return checkpoint
        try:
            updated = capture_created_asset_post_state(Path(checkpoint["projectRoot"]), checkpoint)
            self._checkpoints.append_checkpoint(updated)
        except Exception as exc:
            # An exact footprint needs all of its witnesses. Do not claim it or reread later edits.
            return {**checkpoint, "afterStateError": str(exc)}
        return updated

    def next_job(self):
        """Rotate across the original projects even after the dashboard changes selection."""
        with self._lock:
            if not self._pending:
                return None
            key = next(iter(self._pending))
            job = self._pending.pop(key)
            self._pending[key] = job
            return job

    def poll(self, job, probe):
        args = {"projectPath": job.checkpoint["projectRoot"], "jobId": job.token}
        if job.build:
            args["buildTool"] = job.build
        if job.read_once:
            result = job.read_once(args)
        elif probe:
            observed = probe({**job.checkpoint, "jobId": job.token}) or {}
            result = observed.get("readback")
            if observed.get("status") == "job_unavailable":
                self._complete(job, None)
                return
        else:
            return
        self.observe(job.reader, args, result)

    def _complete(self, job, receipt):
        key = job.checkpoint["id"]
        with self._lock:
            if self._pending.get(key) is not job:
                return None
            del self._pending[key]
        if receipt is None:
            self._checkpoints.release_checkpoint(key)
            return None
        try:
            return self.capture(job.checkpoint, receipt)
        finally:
            self.finish_footprint(job.checkpoint)

    def observe(self, tool, args, result):
        receipt = job_receipt(result)
        if not receipt or receipt.get("pending") is True:
            return
        project, job = job_project(args), _job_id(args)
        if not project or _job_id(receipt) != job or job_project(receipt) not in ("", project):
            return
        status = receipt.get("status")
        missing = status in {"expired", "not_found", "unavailable"}
        if not missing and status not in {"not_started", "rejected"} and not job_status_for_handoff(status):
            return
        with self._lock:
            matches = [item for item in self._pending.values()
                       if project == item.project and job == item.token and (not item.reader or item.reader == tool)
                       and (not item.build or item.build == args.get("buildTool"))]
            if len(matches) != 1:
                return
        self._complete(matches[0], None if missing else receipt)

    def reconcile(self, recovery, readback, status):
        """The recovery probe already bound its observation to a single execution."""
        key = recovery.get("checkpointId")
        with self._lock:
            pending = self._pending.get(key)
            if not pending or pending.checkpoint.get("executionId") != recovery.get("executionId"):
                return
            if _job_id(readback) and _job_id(readback) != pending.token:
                return
        if status == "job_unavailable" or readback.get("status") in {"expired", "not_found", "unavailable"}:
            self._complete(pending, None)
        elif (status in {"done", "partial", "not_executed", "rolled_back", "failed"}
              or readback.get("status") in {"failed", "cancelled", "canceled", "rejected"}):
            settled = self._complete(pending, readback)
            if settled:
                recovery["checkpoint"] = settled
