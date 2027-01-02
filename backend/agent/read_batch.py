"""Buffer native reads in call order and retain turn-scoped result pages."""
from __future__ import annotations

import contextvars
from functools import partial
from concurrent.futures import ThreadPoolExecutor
import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable
from agent_memory_tools import MEMORY_TOOL_NAMES
from backend.context.result_schema import is_scan_tool
from agent_tool_result_reader import (
    TOOL_NAME as RESULT_READER_TOOL, bind_tool_result_context,
    result_continuation, retain_model_information,
)
from backend.tools.scan_weight_receipts import (
    active_blendshape_highlights, compact_fx_driver_source, link_active_shapes_to_fx_sources,
    retain_fx_driver_source,
)
from backend.context import assembly as context_assembly, observations as planner_observations
from backend.common.values import ensure_dict, utc_now_iso
from backend.diagnostics.dispatch_timing import dispatch_clock, tool_interval
from backend.compaction.inspection_scope import inspection_request
from backend.tools.contracts import AgentGatewayError
from backend.unity.validation import bind_validation_batch
from backend.desktop import shell as desktop_shell
from internal_tool_blocks import CONVERSATION_TOOL_NAMES
from agent_task_loop import native_call_action_id
from agent_tool_result_contract import normalize_agent_tool_result
from tool_effect import ToolEffect
from backend.agent.tool_actions import GENERAL_READ_TOOLS
from backend.agent.visual_review import retained_observation


def result_context(session_id, turn_id, project_root, steps, tool_results, recovery, history, native_binding):
    return bind_tool_result_context(
        session_id, turn_id, project_root, steps,
        snapshot_lookup=tool_results.scan_store.lookup if project_root else None,
        handoff_lookup=partial(recovery.read_handoff_record, history),
        recovery_lookup=recovery.current_recoveries,
        archive_lookup=recovery.read_archive if native_binding else None,
        receipt_lookup=recovery.current_history_receipts,
        observation_lookup=partial(retained_observation, recovery.runs, session_id, project_root, steps)
        if native_binding and project_root else None,
    )


@dataclass(frozen=True)
class TurnResultPages:
    """Retain raw and projected pages in the same turn and project scope."""

    session_id: str
    turn_id: str
    project_root: str
    _fx_driver_sources: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    _active_shape_rows: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    _emitted_fx_indices: set[tuple[str, str, str, str, int]] = field(default_factory=set)

    def retain_result(self, step, loop_state):
        retained_result = result_continuation(
            self.session_id, self.turn_id, self.project_root, step, planner_observations.sanitize_planner_observation_text,
        )
        if retained_result:
            step["resultRead"] = retained_result
            if loop_state:
                loop_state[-1]["resultRead"] = retained_result
        return retained_result

    def retain_projection(
        self, step, observation, planner, task_loop, planned_definition, outcome,
        *, activation_text, native_binding, retained_read,
    ):
        # Both planner paths receive the complete model projection even if
        # the raw result is ineligible for paging.
        model_information = retain_model_information(
            self.session_id, self.turn_id, self.project_root, step,
            {
                "text": activation_text if activation_text is not None else
                    context_assembly.complete_model_information(
                        planner.projection, observation, native_contract=bool(native_binding),
                    ),
                "sourceCompleteness": planner_observations.model_source_completeness(observation),
            },
            planner_observations.sanitize_planner_observation_text,
            brief_read=(
                retained_read and planned_definition.effective_effect is ToolEffect.READ
                and outcome.get("status") == "ok" and planner.catalog_view.allows(RESULT_READER_TOOL)
                and not task_loop.skill_policy_block_reason(RESULT_READER_TOOL, is_write=False)
            ),
        )
        step.update(model_information)
        observation.update(model_information)

    def retain_scan(
        self, step, observation, tool_results, execution_arguments, scan_generation, private_material_scan_result,
    ):
        step_tool = step["tool"]
        snapshot_step = step
        private_result_read: dict[str, Any] = {}
        if step_tool == "vrcforge_scan_materials" and private_material_scan_result is not None:
            snapshot_step = {**step, "result": private_material_scan_result}
            private_result_read = result_continuation(
                self.session_id, self.turn_id, self.project_root, snapshot_step,
                planner_observations.sanitize_planner_observation_text,
            )
            if private_result_read:
                snapshot_step["resultRead"] = private_result_read
        try:
            scan_snapshot = tool_results.scan_store.capture(
                self.session_id, self.turn_id, self.project_root, snapshot_step, execution_arguments,
                expected_generation=scan_generation,
            )
        except (OSError, ValueError) as exc:
            # A failed local capture must not discard a successful read.
            # It grants no durable freshness or cross-turn authority.
            scan_snapshot = {
                "persisted": False, "scope": "current_turn", "freshness": "unverified",
                "storageError": type(exc).__name__,
                "scanScope": {"tool": step_tool, "dependencyCoverage": "unverified"},
            }
        step["scanSnapshot"] = scan_snapshot
        observation["scanSnapshot"] = scan_snapshot
        if step_tool == "vrcforge_scan_materials" and private_result_read:
            _publish_material_page(step, observation, private_result_read, scan_snapshot)
        if step_tool == "vrcforge_scan_blendshape_drivers":
            result = ensure_dict(step.get("result"))
            avatar_path = str(result.get("avatarPath") or "")
            if avatar_path:
                sources = self._fx_driver_sources.setdefault(avatar_path, [])
                self._fx_driver_sources[avatar_path] = retain_fx_driver_source(
                    sources, compact_fx_driver_source(step, result))
                self._append_active_fx_index(observation, step, avatar_path)
        elif step_tool == "vrcforge_scan_blendshapes":
            result = ensure_dict(step.get("result"))
            avatar_path = str(ensure_dict(result.get("selectedAvatar")).get("avatarPath") or "")
            shapes = active_blendshape_highlights(result, sanitize=planner_observations.sanitize_planner_observation_text)
            if avatar_path:
                previous_shapes = self._active_shape_rows.get(avatar_path)
                self._active_shape_rows[avatar_path] = shapes
                if previous_shapes != shapes:
                    self._emitted_fx_indices.difference_update(
                        {item for item in self._emitted_fx_indices if item[0] == avatar_path})
                if not shapes:
                    self._fx_driver_sources.pop(avatar_path, None)
                self._append_active_fx_index(observation, step, avatar_path)

    def _append_active_fx_index(self, observation, step, avatar_path):
        if not self._fx_driver_sources.get(avatar_path) or not self._active_shape_rows.get(avatar_path):
            return
        items = link_active_shapes_to_fx_sources(
            self._active_shape_rows[avatar_path], self._fx_driver_sources[avatar_path],
            avatar_path, self._emitted_fx_indices)
        if not items:
            return
        linked = {"items": items}
        # These are scan-local receipts. Keep the compact association beside
        # the current model projection and never rewrite prior messages.
        step["activeBlendshapeFxIndex"] = linked
        observation["activeBlendshapeFxIndex"] = linked
        message = observation.get("observation")
        if isinstance(message, str):
            observation["observation"] = message + "; activeBlendshapeFxIndex=" + json.dumps(
                linked, ensure_ascii=False, separators=(",", ":"))


def _publish_material_page(step, observation, private_result_read, scan_snapshot):
    public_result = ensure_dict(step.get("result"))
    paging = ensure_dict(public_result.get("paging"))
    read_hints = ensure_dict(public_result.get("readHints"))
    if scan_snapshot.get("persisted") is True:
        offset = paging.get("offset")
        returned = paging.get("returned")
        total = paging.get("total")
        next_offset = offset + returned if type(offset) is int and type(returned) is int else None
        paging.pop("nextOffset", None)
        if (type(next_offset) is int and type(total) is int and 0 <= next_offset < total
                and isinstance(private_result_read.get("resultRef"), str)):
            reader_request = {
                "tool": RESULT_READER_TOOL,
                "arguments": {
                    "resultRef": private_result_read["resultRef"],
                    "jsonPointer": "/index",
                    "offset": next_offset,
                    "limit": 20,
                },
            }
            # Keep the exact control envelope at top level for
            # the bounded scan projection, and adjacent to the
            # source paging facts for direct tool consumers.
            paging["nextRequest"] = reader_request
            public_result["nextRequest"] = reader_request
            # This owner-generated continuation is retained
            # verbatim for the model; generic path redaction
            # must not rewrite its validated JSON pointer.
            private_result_read = {**private_result_read, "nextRequest": reader_request}
        else:
            paging.pop("nextRequest", None)
            public_result.pop("nextRequest", None)
        step["resultRead"] = private_result_read
        observation["resultRead"] = private_result_read
        read_hints["discovery"] = (
            "The full index is retained with this result. Follow the exact nextRequest in "
            "resultContinuation; do not call the source scan for later offsets. "
            "A stale page identifies when its contents were captured."
        )
    else:
        paging.pop("nextOffset", None)
        paging.pop("nextRequest", None)
        public_result.pop("nextRequest", None)
        read_hints["discovery"] = (
            "The complete index is unavailable, unverified, or expired for this result. Only the returned "
            "page is readable; start a fresh scan to obtain more rows."
        )
    public_result["paging"] = paging
    public_result["readHints"] = read_hints
    step["result"] = public_result
    observation["result"] = public_result


@dataclass
class NativeReadBatch:
    buffered: dict[str, tuple[str, dict[str, Any], dict[str, Any]]]
    bind_arguments: Callable[[str, dict[str, Any]], None]
    ordinary_read: Callable[[str, Any, dict[str, Any]], bool]
    run: Callable[[str, dict[str, Any], dict[str, Any]], tuple[dict[str, Any], dict[str, Any]] | None]
    scan_state: Callable
    worker_timing: Callable
    _samples: dict = field(default_factory=dict)

    def validation_scope(self, *, read: bool, queued: bool):
        # Scene observations last only across uninterrupted reads from one model response.
        if not queued or not read:
            self._samples.clear()
        return bind_validation_batch(self._samples if read else None)


def prepare_read_batch(
    *, planner, tool_results, tool_for_name, has_write_handler, skills, native_turn, task_loop, finished_native_calls,
    append_timeline_event, bind_action_arguments, tool_call_trace, current_exposure,
    turn_id, client_turn_id, session_id, project_root, goal_delivery_id, project_context_active,
    general_allowed_roots, child_read_only, agent_name, restored_absent_paths, timeline_clock_start,
) -> NativeReadBatch:
    buffered_reads: dict[str, tuple[str, dict[str, Any], dict[str, Any]]] = {}
    worker_timings = {}

    def worker_timing(identity):
        timing = worker_timings.pop(identity, None)
        return {"worker": timing} if timing else {}

    scans = {}

    def scan_state(identity, name, arguments):
        if identity in scans:
            return scans.pop(identity)
        generation = tool_results.scan_store.start(project_root, name, arguments) if project_root and is_scan_tool(name) else None
        capture = {"tool": name, "payload": None} if name == "vrcforge_scan_materials" else None
        return generation, capture

    def buffered_read_content(call_id: str) -> str | None:
        buffered = buffered_reads.pop(call_id, None)
        if buffered is None:
            return None
        tool_name, payload, trace = buffered
        action_id = native_call_action_id(turn_id, call_id)
        outcome = ensure_dict(payload.get("outcome"))
        status = str(outcome.get("status") or payload.get("status") or "completed")
        append_timeline_event(
            "tool_result", label=tool_name, tool=tool_name, status=status, action_id=action_id,
            summary=str(outcome.get("summary") or ""),
            capture_result=payload.get("result"), call_trace=trace, timing=worker_timing(call_id),
        )
        finished_native_calls.add(call_id)
        return json.dumps({"observations": [planner.projection.observe_result({
            "kind": "skill", "tool": tool_name, "status": status, "result": payload.get("result"),
            "outcome": outcome, "actionId": action_id,
            **({"inspectionRequest": payload["inspectionRequest"]} if "inspectionRequest" in payload else {}),
        }, project_context_active=project_context_active)]}, ensure_ascii=False)

    def bind_read_arguments(tool_name: str, arguments: dict[str, Any]) -> None:
        # Both dispatch lanes must use the same host-bound scope.
        if tool_name in GENERAL_READ_TOOLS:
            arguments["_generalAllowedRoots"] = list(general_allowed_roots)
        if tool_name == "vrcforge_read_local_image" and session_id and project_root:
            arguments["_localImagePreviewContext"] = {"sessionId": session_id, "projectRoot": project_root}
        if tool_name == "vrcforge_list_internal_tool_blocks":
            arguments.setdefault("sessionId", session_id)
            arguments.setdefault("exposureLayer", current_exposure())
            arguments.setdefault("projectContextActive", project_context_active)
            if project_root:
                arguments.setdefault("projectRoot", project_root)
            if goal_delivery_id:
                arguments.setdefault("goalDeliveryId", goal_delivery_id)
        if tool_name in {"vrcforge_skill_manifest", "vrcforge_skill_check"}:
            arguments.setdefault("exposureLayer", current_exposure())

    def is_read_tool(tool) -> bool:
        return bool(
            tool is not None and not tool.write and tool.category == "read/debug"
            and not tool.advanced and not tool.requires_user_activation and not has_write_handler(tool.name)
        )

    def ordinary_read(kind, tool, arguments) -> bool:
        return bool(
            native_turn.active_call_id and kind == "skill" and is_read_tool(tool)
            and (tool.name != "vrcforge_browser" or arguments.get("operation") == "read")
        )

    def can_overlap_reads(tool_name: str) -> bool:
        tool = tool_for_name(tool_name)
        return bool(
            is_read_tool(tool) and tool.effective_effect is ToolEffect.READ
            and not tool.polling and not tool.await_observation
            and tool_name not in MEMORY_TOOL_NAMES and tool_name not in CONVERSATION_TOOL_NAMES
            and tool_name not in {
                "vrcforge_inspect_chat_attachment", "vrcforge_tool_registry",
                "vrcforge_get_goal", "vrcforge_progress_list", "vrcforge_read_subagent",
                "vrcforge_vision_audit", "vrcforge_vision_audit_multi", "vrcforge_shell_process",
                # These wrappers are visible in General but invoke Unity.
                "vrcforge_list_user_unity_tools", "vrcforge_capture_status",
            }
            # The child package reader binds a private file scope in the serial lane.
            and not (child_read_only and tool_name == "vrcforge_inspect_outfit_package")
            and planner.catalog_view.allows(tool_name)
            and not task_loop.skill_policy_block_reason(tool)
        )

    def run_buffered_read(tool_name: str, arguments: dict[str, Any], trace: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        started_at = utc_now_iso()
        if native_turn.cancelled():
            outcome = normalize_agent_tool_result(
                {"ok": False, "status": "cancelled", "error": "The user stopped the turn before this read started."},
                fallback_summary="Read cancelled before dispatch.", write=False,
            )
            return {"status": "cancelled", "outcome": outcome}, {
                **trace, "startedAt": started_at, "endedAt": started_at, "dispatchStarted": False,
            }
        payload = skills.execute(
            tool_name, arguments, agent_name,
            owner_id=desktop_shell.runtime_shell_owner(turn_id, client_turn_id, session_id),
            restored_absent_paths=restored_absent_paths,
        )
        return payload, {**trace, "startedAt": started_at, "endedAt": utc_now_iso(),
                         "dispatchStarted": payload.get("status") != "blocked"}

    def timed_read(name, arguments, trace, submitted):
        # copy_context() copies the binding, not the mutable parent clock.
        with dispatch_clock(timeline_clock_start) as worker:
            worker.interval("workerQueue", submitted)
            result, trace = run_buffered_read(name, arguments, trace)
            return result, trace, worker.tool_timing()

    def run_native_read_batch(
        tool_name: str, step_params: dict[str, Any], trace: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        call_id = native_turn.active_call_id
        if call_id in buffered_reads:
            buffered_tool, result, timing = buffered_reads.pop(call_id)
            if buffered_tool != tool_name:
                raise ValueError("Buffered native read owner changed.")
            return result, timing
        if not call_id or not can_overlap_reads(tool_name):
            return None
        siblings = []
        for sibling_id, sibling_name, arguments in native_turn.parallel_read_prefix(
            project_bound=bool(project_context_active and project_root),
        ):
            # A result page can only see the history bound by the owning
            # reader. Never prefetch it across a possible producer.
            if ((tool_name == RESULT_READER_TOOL) != (sibling_name == RESULT_READER_TOOL)
                    or not can_overlap_reads(sibling_name)):
                break
            try:
                bound = bind_action_arguments("skill", sibling_name, arguments)
            except AgentGatewayError:
                # The owner validates and records this proposal individually.
                break
            validation = planner.validate_tool_arguments(
                sibling_name, bound, exposure_layer=current_exposure(),
            )
            if validation.get("ok") is not True:
                break
            bind_read_arguments(sibling_name, bound)
            siblings.append((sibling_id, sibling_name, bound))
        if not siblings:
            return None
        native_turn.mark_parallel_reads([identity for identity, _, _ in siblings])
        requests = [(call_id, tool_name, step_params), *siblings]
        # Each worker gets a separate Context, and only invokes a scoped read.
        # The owner drains every worker before changing session state or allowing a write.
        jobs = []
        for identity, name, arguments in requests:
            context = contextvars.copy_context()
            if identity != call_id:
                state = scan_state(identity, name, arguments)
                if is_scan_tool(name):
                    scans[identity] = state
                context.run(tool_results.material_capture.set, state[1])
            jobs.append((context, name, arguments, tool_call_trace(
                name, call_id=identity, ordinal=trace["modelReplyOrdinal"])))
        with ThreadPoolExecutor(max_workers=len(requests), thread_name_prefix="vrcforge-read") as pool:
            futures = [
                pool.submit(context.run, timed_read, name, arguments, timing, time.perf_counter())
                for context, name, arguments, timing in jobs
            ]
            with tool_interval("parallelJoin"):
                for (identity, name, arguments), future in zip(requests[1:], futures[1:]):
                    result, timing, worker_timings[identity] = future.result()
                    if requested := inspection_request(name, arguments):
                        result = {**result, "inspectionRequest": requested}
                    buffered_reads[identity] = name, result, timing
                result, timing, worker_timings[call_id] = futures[0].result()
                return result, timing

    native_turn.buffered_read_content = buffered_read_content
    return NativeReadBatch(buffered_reads, bind_read_arguments, ordinary_read, run_native_read_batch, scan_state, worker_timing)
