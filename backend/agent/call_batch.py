"""A single native call with locally scheduled, individually supervised operations."""
from __future__ import annotations

import json
from itertools import takewhile

from backend.agent.batch_arguments import BatchError, is_compiled_group, parse_batch, write_group
from backend.agent.native_snapshot_ops import MAX_PARALLEL_READS
from backend.approval.transaction_steps import (
    batch_write_failure, batch_write_step_ids, incomplete_observation, inspect_invocation, pending_write,
)
from backend.common.paths import matches_saved_path
from backend.common.values import ensure_dict
from backend.context.selection import model_operation
from backend.tasks.progress import progress_result_confirmed
from backend.tools.schemas import validate_planner_tool_arguments


class CallBatch:
    """Hold the provider result open while the existing dispatcher executes each child."""

    def __init__(self, call_id, raw, tools, catalog, *, plans=None, project_root=None):
        self.steps, self.delta = parse_batch(raw, tools, catalog, plans=plans, project_root=project_root)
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
        self.pending_step_ids = []
        self.write_failure = {}
        self.group = []
        self.sources = {}
        self.prefetch = []
        self.started = set()
        self.labels = {}
        self.blocked_inputs = []
        self.blocked_steps = {}
        self.incomplete = []
        self.source_id = None

    @classmethod
    def resume_from(cls, resume, result, tools, catalog, project_root, *, pending, plans=None):
        """Revalidate the saved steps after an approved write group returned its receipt."""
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
        for index, step in enumerate(parsed.steps):
            if witnesses[index]:
                if step.target.batch_boundary:
                    raise BatchError(step.path + ".planRef", "invalid_plan", "Saved group preview no longer supported.")
                parsed.steps[index] = replace(step, witness=witnesses[index], independent=False)
            elif index < next_index and "independent" in saved_steps[index]:
                # Read completed outputs using their original writer's result format.
                parsed.steps[index] = replace(step, independent=saved_steps[index]["independent"])
        parsed.index = next_index
        parsed.sources = dict(resume.get("sources") or {})
        parsed.committed = list(resume.get("committedStepIds") or ())
        parsed.incomplete = list(resume.get("incompleteStepIds") or ())
        # The approval receipt classified the original result, even if the loop no longer has it.
        if pending:
            parsed.pending_step_ids = completed_ids
        else:
            parsed._accept_group(completed_ids, result)
        return parsed

    def _accept_group(self, ids, result):
        self.committed.extend(ids)
        raw = ensure_dict(result)
        if self.steps[self.index - 1].independent:
            if any(ids[0] in step.dependencies for step in self.steps[self.index:]):
                self.sources[ids[0]] = raw
            return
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
                "independent": step.independent,
                "witness": step.witness if step.index >= next_index else None,
            } for step in self.steps],
            "currentGroupStepIds": group_ids,
            "nextIndex": next_index,
            "nextDependencies": self.steps[next_index].dependencies,
            "progressDelta": self.delta,
            "sources": self.sources,
            "committedStepIds": self.committed,
            "incompleteStepIds": self.incomplete,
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
        batch.pending_step_ids = ensure_dict(resume["receipt"].get("batch")).get("pendingStepIds", [])
        batch.committed = list(plan["committedStepIds"])
        batch.committed.extend(step for step in plan["currentGroupStepIds"] if step not in batch.pending_step_ids)
        batch.incomplete = list(plan.get("incompleteStepIds") or ())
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
        if step.independent:
            payload = step.payload(tools, catalog, self.sources, project_root=project_root)
            self.group = [{"id": step.id, "tool": step.target.runtime_name}]
        elif step.target.write:
            group = list(takewhile(lambda s: s.target.write and not s.independent
                                   and s.group == step.group, self.steps[self.index:]))
            payload, self.group = write_group(group, tools, catalog, self.sources, project_root)
        else:
            payload = step.payload(tools, catalog, self.sources, project_root=project_root,
                                   resolved=self.resolved_arguments.get(step.id))
            self.resolved_arguments[step.id] = payload["skill_params"]
            if self.active_id not in self.started:
                self._plan_reads(tools, catalog, classify)
        if self.delta:
            evidence = self.delta.get("stepId")
            whole = (not self.incomplete and not self.blocked_steps and not self.pending_step_ids
                     and self.index + (len(self.group) or 1) == len(self.steps))
            selected = evidence == step.id or evidence in batch_write_step_ids(self.group)
            if selected or (not evidence and whole):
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

    def _skip_missing_inputs(self, *, resuming=False):
        """After an unverified invocation only the next resolvable reads may run."""
        while self.index < len(self.steps):
            step = self.steps[self.index]
            if step.target.write:
                if self.pending_step_ids:
                    if resuming:
                        raise BatchError(step.path, "scope_changed", "The next inspection is no longer read-only.")
                    self.stop_reason = "pending"
                elif self.blocked_steps:
                    self.stop_reason = "dependency_unavailable"
                return
            if not step.dependencies:
                return
            try:
                self.resolved_arguments[step.id] = step.resolve_arguments(self.sources)
            except BatchError as exc:
                field = exc.issues[0]["path"]
                source = next(name for name, paths in step.dependencies.items() if field in paths)
                self.source_id = self.source_id or source
                self.blocked_inputs.append(field)
                # Admission of a resumed call needs either a runnable read or a rejection.
                # Never advance past a missing observation into the next write group.
                if resuming and (self.pending_step_ids or self.index + 1 == len(self.steps)
                                 or self.steps[self.index + 1].target.write):
                    raise
                if self.pending_step_ids:
                    self.stop_reason = "pending"
                    return
                self.blocked_steps[step.id] = {"source": source, **exc.issues[0]}
                self.index += 1
            else:
                return

    def advance(self, observations, terminal):
        """Advance only from a completed, verified child. Never replay a failed write."""
        if not self.ready:
            rows = observations[self.offset:]
            if not rows:
                self.stop_reason = self.stop_reason or "no_result"
                return False
            step = self.steps[self.index]
            row = rows[0] if self.group else rows[-1]
            outcome = ensure_dict(row.get("outcome"))
            result = row.get("result")
            status = outcome.get("status") or row.get("status")
            if wait_status := rows[-1].get("waitStatus"):
                status = wait_status
            self.labels[self.offset] = self.active_label
            for offset, item in enumerate(rows[1:], start=self.offset + 1):
                if item.get("waitForActionId"):
                    self.labels[offset] = {"waitForActionId": item["waitForActionId"]}
            self.offset = len(observations)
            self.started.discard(self.active_id)
            success = status in {"ok", "done", "completed", "success"} or (
                not step.target.write and status in {"empty", "truncated"})
            success = success and ensure_dict(result).get("ok") is not False
            if status == "suppressed":
                self.stop_reason = status
                return False
            if not success:
                self.write_failure = batch_write_failure(self.group, result)
            if not self.write_failure and (row.get("argumentValidation") or status in {"not_executed", "blocked", "denied", "rejected"}):
                self.stop_reason = self.stop_reason or "not_executed"
                self.stop_kind = "write" if step.target.write else "observation" if self.committed else "step"
                self.failed_step_ids = batch_write_step_ids(self.group) if self.group else [step.id]
                return False
            was_write_group = bool(self.group)
            current_group_ids = batch_write_step_ids(self.group) if self.group else [step.id]
            self.index += len(self.group) or 1
            partial_read = not step.target.write and status == "truncated"
            if was_write_group and inspect_invocation(status, result) and self.index < len(self.steps):
                self.pending_step_ids = current_group_ids
            elif not success:
                self.stop_reason = self.stop_reason or str(status or "unverified")
                self.stop_kind = "write" if was_write_group else "observation" if self.committed else "step"
                if was_write_group and pending_write(status, rows[-1]):
                    self.pending_step_ids = current_group_ids
                elif was_write_group and not self.write_failure and incomplete_observation(rows[-1]):
                    self.stop_kind = "observation"
                    self.incomplete.extend(current_group_ids)
                elif not self.write_failure:
                    self.failed_step_ids = current_group_ids
                self.blocked_inputs = [field for later in self.steps[self.index:]
                                       for field in later.dependencies.get(step.id, ())]
            elif self.group:
                self._accept_group(current_group_ids, result)
            else:
                if partial_read:
                    self.incomplete.append(step.id)
                if self.delta and not self.delta.get("stepId") and (
                        step.target.preview_for or self.resolved_arguments[step.id].get("preview") is True
                        or ensure_dict(result).get("preview") is True or not progress_result_confirmed(ensure_dict(result))):
                    # A later read cannot turn a preview or pending job into a confirmed whole-call result.
                    self.delta = None
                    row.setdefault("progressDelta", {"applied": False, "reason": "unconfirmed"})
                if any(step.id in s.dependencies for s in self.steps[self.index:]):
                    self.sources[step.id] = result
            if not self.stop_reason and terminal is None:
                self._skip_missing_inputs()
        if terminal is not None:
            self.stop_reason = self.stop_reason or str(terminal.get("nextStep") or "stopped")
        self.ready = not self.stop_reason and self.index < len(self.steps)
        return self.ready

    def project(self, observations, buffered=None):
        for offset, label in self.labels.items():
            if offset < len(observations):
                observations[offset].update(label)
        skipped = [*self.blocked_steps, *self.write_failure.get("notExecuted", ())]
        for step in self.steps[self.index:]:
            identity = self.child_id(step)
            if identity in self.started:
                # A sibling may already have run while a required read failed.
                content = buffered(identity) if buffered else None
                rows = json.loads(content)["observations"] if content else [{"status": "execution_unknown"}]
                observations.extend({**row, "stepId": step.id} for row in rows)
            else:
                skipped.append(step.id)
        result = {**self.write_failure, "count": len(self.steps), "notExecuted": skipped}
        if self.write_failure:
            result["failureKind"] = "write"
        if self.incomplete:
            result["incompleteStepIds"] = self.incomplete
        if self.blocked_steps:
            result["blockedSteps"] = self.blocked_steps
        if self.blocked_inputs:
            result["blockedInputs"] = self.blocked_inputs
            result["sourceReceipt"] = {"executionId": self.call_id, "stepId": self.source_id or self.steps[self.index - 1].id}
        if self.committed:
            result["committedStepIds"] = self.committed
            if self.stop_kind == "observation" or self.blocked_steps:
                result.update(observationComplete=False, summary="写已提交、观察未完成")
        if self.stop_kind == "observation" and self.incomplete:
            result.update(observationComplete=False, failureKind="observation")
        if self.pending_step_ids:
            result["pendingStepIds"] = self.pending_step_ids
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
                    plans=turn.preview_plans, pending=bool(resume["receipt"]["batch"].get("pendingStepIds")),
                )
                turn.batch.prior_observations = resume["receipt"]["observations"]
                turn.batch._skip_missing_inputs(resuming=True)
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
