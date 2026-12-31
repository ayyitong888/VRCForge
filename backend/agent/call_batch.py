"""A single native call with locally scheduled, individually supervised operations."""
from __future__ import annotations

import json
from itertools import takewhile

from backend.agent.batch_arguments import BatchError, is_compiled_group, parse_batch, write_group
from backend.agent.native_snapshot_ops import MAX_PARALLEL_READS
from backend.approval.transaction_steps import batch_write_step_ids
from backend.common.paths import matches_saved_path
from backend.common.values import ensure_dict
from backend.context.selection import model_operation
from backend.tools.schemas import validate_planner_tool_arguments


class CallBatch:
    """Hold the provider result open while the existing dispatcher executes each child."""

    def __init__(self, call_id, raw, tools, catalog, *, plans=None, project_root=None):
        self.steps, self.delta, self.requested_change = parse_batch(
            raw, tools, catalog, plans=plans, project_root=project_root,
        )
        self._initialize(call_id, project_root)

    def _initialize(self, call_id, project_root):
        self.call_id = call_id
        self.prior_observations = []
        self.resolved_arguments = {}
        self.committed = []
        self.project_root = project_root
        self.index = 0
        self.offset = 0
        self.ready = False
        self.stop_reason = ""
        self.stop_kind = ""
        self.failed_step_ids = []
        self.group = []
        self.sources = {}
        self.prefetch = []
        self.started = set()
        self.labels = {}
        self.blocked_inputs = []

    @classmethod
    def resume_from(cls, resume, result, tools, catalog, project_root, plans=None):
        """Revalidate a saved batch plan and continue strictly after one completed write group."""
        from dataclasses import replace

        if (not isinstance(resume, dict) or resume.get("schema") != "vrcforge.call_batch.resume.v1"
                or not matches_saved_path(resume.get("projectRoot"), project_root)):
            raise BatchError("steps", "resume_scope", "The saved batch plan no longer matches this project.")
        saved_steps = resume.get("steps")
        completed_ids = resume.get("currentGroupStepIds")
        next_index = resume.get("nextIndex")
        if (not isinstance(saved_steps, list) or not saved_steps or type(next_index) is not int
                or not 0 <= next_index <= len(saved_steps) or not isinstance(completed_ids, list)
                or not completed_ids):
            raise BatchError("steps", "resume_plan", "The saved batch continuation is incomplete.")
        rows = []
        witnesses = []
        for index, saved in enumerate(saved_steps):
            if not isinstance(saved, dict):
                raise BatchError(f"steps[{index}]", "resume_plan", "A saved batch step is invalid.")
            row = {"id": saved.get("id"), "tool": saved.get("tool"),
                   "arguments": saved.get("arguments")}
            if saved.get("group") is not None:
                row["atomicityGroup"] = saved["group"]
            if not isinstance(row["arguments"], dict) or not isinstance(row["tool"], str):
                raise BatchError(f"steps[{index}]", "resume_plan", "A saved batch step lost its validated inputs.")
            rows.append(row)
            witnesses.append(saved.get("witness"))
        for index, witness in enumerate(witnesses):
            if witness is not None:
                if plans is None:
                    raise BatchError(f"steps[{index}].planRef", "invalid_plan", "The saved preview witness is unavailable.")
                try:
                    plans.validate_witness(witness, project_root)
                except ValueError as exc:
                    raise BatchError(f"steps[{index}].planRef", "invalid_plan", str(exc)) from exc
        batch_input = {"steps": rows}
        if resume.get("progressDelta") is not None:
            batch_input["progressDelta"] = resume["progressDelta"]
        raw = json.dumps(batch_input, ensure_ascii=False)
        parsed = cls(str(resume.get("callId") or ""), raw, tools, catalog, project_root=project_root)
        parsed.steps = [replace(step, witness=witnesses[index]) if witnesses[index] else step
                        for index, step in enumerate(parsed.steps)]
        parsed.index = next_index
        parsed.sources = dict(resume.get("sources") or {})
        parsed.committed = list(resume.get("committedStepIds") or ())
        parsed._accept_group(completed_ids, result)
        return parsed

    def _accept_group(self, ids, result):
        self.committed.extend(ids)
        raw = ensure_dict(result)
        if isinstance(raw.get("result"), dict):
            raw = raw["result"]
        outputs = ensure_dict(raw.get("outputs"))
        for key in ids:
            if any(key in step.dependencies for step in self.steps[self.index:]):
                self.sources[key] = (ensure_dict(outputs[key]) if key in outputs else
                                     {name[len(key) + 1:]: value for name, value in outputs.items()
                                      if name.startswith(key + ".")})

    def resume_seed(self):
        """Serialize only the already validated batch plan needed by an approval continuation."""
        group_ids = batch_write_step_ids(self.group)
        next_index = self.index + len(group_ids)
        if next_index == len(self.steps):
            return None
        return {
            "schema": "vrcforge.call_batch.resume.v1",
            "callId": self.call_id,
            "projectRoot": str(self.project_root or ""),
            "steps": [{
                "id": step.id,
                "tool": step.tool,
                "arguments": step.arguments,
                "group": step.group,
                "write": step.target.write,
                "witness": step.witness if step.index >= next_index else None,
            } for step in self.steps],
            "currentGroupStepIds": group_ids,
            "nextIndex": next_index,
            "progressDelta": self.delta,
            "sources": self.sources,
            "committedStepIds": self.committed,
        }

    @classmethod
    def failed_resume(cls, resume):
        """Retain already committed evidence when live validation rejects a continuation."""
        from types import SimpleNamespace
        plan = resume["plan"]
        batch = cls.__new__(cls)
        batch._initialize(plan["callId"], plan.get("projectRoot"))
        batch.steps = [SimpleNamespace(index=index, id=row["id"], dependencies={},
                                       target=SimpleNamespace(write=row.get("write", False), name=row.get("tool")))
                       for index, row in enumerate(plan["steps"])]
        batch.delta = None
        batch.committed = [*plan["committedStepIds"], *plan["currentGroupStepIds"]]
        batch.index = plan["nextIndex"]
        batch.prior_observations = resume["receipt"]["observations"]
        return batch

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
        self.group = []
        if step.target.write:
            group = list(takewhile(lambda s: s.target.write and s.group == step.group, self.steps[self.index:]))
            payload, self.group = write_group(group, tools, catalog, self.sources, project_root)
        else:
            payload = step.payload(tools, catalog, self.sources)
            self.resolved_arguments[step.id] = payload["skill_params"]
            if self.active_id not in self.started:
                self._plan_reads(tools, catalog, classify)
        if self.requested_change and self.index == 0:
            payload["requested_change"] = self.requested_change
        if self.delta and self.index + (len(self.group) or 1) == len(self.steps):
            payload["progressDelta"] = self.delta
        return payload

    def validate_group(self, tool, arguments):
        # Each caller-supplied member already passed its own live input schema.
        # A private group is never a valid input to the public transaction endpoint.
        if is_compiled_group(self, tool.runtime_name, arguments):
            return {"ok": True}
        return validate_planner_tool_arguments(tool.input_schema, arguments)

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
                self.stop_kind = "write" if step.target.write else "observation" if self.committed else "step"
                self.failed_step_ids = batch_write_step_ids(self.group) if self.group else [step.id]
                return False
            was_write_group = bool(self.group)
            current_group_ids = batch_write_step_ids(self.group) if self.group else [step.id]
            self.index += len(self.group) or 1
            if status not in {"ok", "done", "completed", "success"} or ensure_dict(result).get("ok") is False:
                self.stop_reason = self.stop_reason or str(status or "unverified")
                self.stop_kind = "write" if was_write_group else "observation" if self.committed else "step"
                self.failed_step_ids = current_group_ids
                self.blocked_inputs = [field for later in self.steps[self.index:]
                                       for field in later.dependencies.get(step.id, ())]
            elif self.group:
                self._accept_group(current_group_ids, result)
            elif any(step.id in s.dependencies for s in self.steps[self.index:]):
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
        if self.committed:
            result["committedStepIds"] = self.committed
            if self.stop_kind == "observation":
                result.update(observationComplete=False, summary="写已提交、观察未完成")
        if self.failed_step_ids:
            result["failedStepIds"] = self.failed_step_ids
            result["failureKind"] = self.stop_kind or "step"
        if self.stop_reason:
            result["stopped"] = self.stop_reason
        return result


def next_action(turn, call, tools, catalog, project_root, classify):
    raw = call["function"].get("arguments")
    resume = None
    try:
        if turn.batch is None:
            resume = turn.take_batch_resume()
            if resume is not None:
                plan = resume.get("plan")
                if not isinstance(plan, dict) or str(plan.get("callId") or "") != str(call.get("id") or ""):
                    raise BatchError("steps", "resume_call", "The saved batch continuation does not match this call.")
                turn.batch = CallBatch.resume_from(
                    plan, resume["result"], tools, catalog, project_root,
                    plans=turn.preview_plans,
                )
                turn.batch.prior_observations = resume["receipt"]["observations"]
            else:
                turn.batch = CallBatch(call["id"], raw, tools, catalog, plans=turn.preview_plans,
                                       project_root=project_root)
        return turn.batch.plan(tools, catalog, project_root, classify), None
    except BatchError as exc:
        if resume is not None and turn.batch is None:
            turn.batch = CallBatch.failed_resume(resume)
        return None, exc.rejection(raw)
    except RecursionError:
        error = BatchError("steps", "too_deep", "Use a flat list with shallower arguments.")
        if resume is not None and turn.batch is None:
            turn.batch = CallBatch.failed_resume(resume)
        return None, error.rejection(raw)
