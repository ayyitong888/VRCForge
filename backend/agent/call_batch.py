"""A single native call with locally scheduled, individually supervised operations."""
from __future__ import annotations

import json

from backend.agent.batch_arguments import BatchError, parse_batch, write_group
from backend.agent.native_snapshot_ops import MAX_PARALLEL_READS
from backend.approval.transaction_steps import batch_write_step_ids
from backend.common.values import ensure_dict
from backend.context.selection import model_operation


class CallBatch:
    """Hold the provider result open while the existing dispatcher executes each child."""

    def __init__(self, call_id, raw, tools, catalog):
        self.call_id = call_id
        self.steps, self.delta = parse_batch(raw, tools, catalog)
        self.index = 0
        self.offset = 0
        self.ready = False
        self.stop_reason = ""
        self.group = []
        self.sources = {}
        self.prefetch = []
        self.started = set()
        self.labels = {}
        self.blocked_inputs = []

    def child_id(self, step):
        # Internal read-buffer keys only. The wire retains its original call ID.
        return f"{self.call_id}/read/{step.index + 1}"

    @property
    def active_id(self):
        if self.index == len(self.steps) or self.steps[self.index].target.write:
            return self.call_id
        return self.child_id(self.steps[self.index])

    @property
    def active_label(self):
        if self.group:
            return {"stepIds": batch_write_step_ids(self.group)}
        return {"stepId": self.steps[self.index].id}

    @property
    def queued_names(self):
        return {step.target.name for step in self.steps[self.index:]}

    def plan(self, tools, catalog, project_root, classify):
        self.ready = False
        self.prefetch = []
        step = self.steps[self.index]
        if not any(t.name == "call_batch" and t.category == "runtime/dispatch" for t in tools):
            raise BatchError(step.path, "scope_changed", "The batch dispatcher is no longer available.")
        if self.delta and not any(t.runtime_name == "vrcforge_progress_update" for t in tools):
            raise BatchError("progressDelta", "scope_changed", "Progress updates are not authorized.")
        if step.target.write:
            payload, self.group = write_group(self.steps[self.index:], tools, catalog, self.sources, project_root)
        else:
            payload = step.payload(tools, catalog, self.sources)
            if self.active_id not in self.started:
                self._plan_reads(tools, catalog, classify)
        if self.delta and (self.group or self.index + 1 == len(self.steps)):
            payload["progressDelta"] = self.delta
        return payload

    def _plan_reads(self, tools, catalog, classify):
        """Stop at dependencies, changed ownership and readers that need the serial lane."""
        scope = None
        for step in self.steps[self.index:self.index + MAX_PARALLEL_READS]:
            if step.target.write or step.dependencies:
                break
            current_tool = model_operation(step.tool, step.arguments, tools, catalog=catalog)
            if current_tool != step.target:
                break
            call = {"function": {"name": "call_tool", "arguments": json.dumps(
                {"tool": current_tool.name, "arguments": step.arguments}, ensure_ascii=False)}}
            current, proposal = classify(call, tools)
            if proposal is None or (scope is not None and current != scope):
                break
            if scope is not None:
                self.prefetch.append((current, self.child_id(step), *proposal))
            scope = current

    def advance(self, observations, terminal):
        """Advance only from a completed, verified child. Never replay a failed write."""
        if not self.ready:
            rows = observations[self.offset:]
            if not rows:
                self.stop_reason = self.stop_reason or "no_result"
                return False
            step = self.steps[self.index]
            row = rows[-1]
            outcome = ensure_dict(row.get("outcome"))
            result = row.get("result")
            status = outcome.get("status") or row.get("status")
            self.labels[self.offset] = self.active_label
            self.offset = len(observations)
            self.started.discard(self.active_id)
            if row.get("argumentValidation") or status in {"not_executed", "blocked", "denied", "rejected"}:
                self.stop_reason = self.stop_reason or "not_executed"
                return False
            self.index += len(self.group) or 1
            if status not in {"ok", "done", "completed", "success"} or ensure_dict(result).get("ok") is False:
                self.stop_reason = self.stop_reason or str(status or "unverified")
                self.blocked_inputs = [field for later in self.steps[self.index:]
                                       for field in later.dependencies.get(step.id, ())]
            elif not self.group and any(step.id in s.dependencies for s in self.steps[self.index:]):
                self.sources[step.id] = result
        if terminal is not None:
            self.stop_reason = self.stop_reason or str(terminal.get("nextStep") or "stopped")
        self.ready = not self.stop_reason and self.index < len(self.steps)
        return self.ready

    def project(self, observations, buffered=None):
        for offset, label in self.labels.items():
            if offset < len(observations):
                observations[offset].update(label)
        skipped = []
        for step in self.steps[self.index:]:
            identity = self.child_id(step)
            if identity in self.started:
                # A sibling may already have run while a required read failed.
                content = buffered(identity) if buffered else None
                rows = json.loads(content)["observations"] if content else [{"status": "execution_unknown"}]
                observations.extend({**row, "stepId": step.id} for row in rows)
            else:
                skipped.append(step.id)
        result = {"count": len(self.steps), "notExecuted": skipped}
        if self.blocked_inputs:
            result["blockedInputs"] = self.blocked_inputs
            result["sourceReceipt"] = {"executionId": self.call_id, "stepId": self.steps[self.index - 1].id}
        if self.stop_reason:
            result["stopped"] = self.stop_reason
        return result


def next_action(turn, call, tools, catalog, project_root, classify):
    raw = call["function"].get("arguments")
    try:
        if turn.batch is None:
            turn.batch = CallBatch(call["id"], raw, tools, catalog)
        return turn.batch.plan(tools, catalog, project_root, classify), None
    except BatchError as exc:
        return None, exc.rejection(raw)
    except RecursionError:
        return None, BatchError("steps", "too_deep", "Use a flat list with shallower arguments.").rejection(raw)
