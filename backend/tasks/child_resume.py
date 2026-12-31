"""Resume a child conversation or deliver parent input through the active turn mailbox."""
from __future__ import annotations

import copy
import secrets
from contextlib import nullcontext
from typing import Any

from agent_command_safety import normalize_filesystem_path
from agent_runtime_input import PARENT_STEER_PREFIX


RETRYABLE_STATUSES = {"completed", "paused", "failed", "cancelled", "interrupted"}


class ChildResume:
    def _child_input_boundary(self):
        return self._child_steering.child_input_boundary() if self._child_steering else nullcontext()

    def resume_task(
        self,
        task_id: str,
        *,
        task: str,
        display_name: str | None = None,
        task_seed: dict[str, Any] | None = None,
        thinking_level: str | None = None,
        general_read_roots: tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        """Steer an active child or continue a stopped child in its original conversation."""

        new_task_text = str(task or "").strip()
        if not new_task_text:
            return {"ok": False, "error": "resume requires a new task message."}
        if task_seed is not None and not isinstance(task_seed, dict):
            return {"ok": False, "error": "resume task seed must be a trusted object."}
        with self._lock:
            source = self._tasks.get(str(task_id or "").strip())
            if source is None:
                return {"ok": False, "error": "sub-agent task was not found."}
            seed_session_id = str((task_seed or {}).get("sessionId") or "").strip()
            if seed_session_id and seed_session_id != source.parent_session_id:
                return {"ok": False, "error": "resume task seed belongs to a different parent session."}
            if task_seed is not None and "projectRoot" in task_seed:
                seed_project = str(task_seed["projectRoot"] or "")
                if (bool(seed_project) != bool(source.project_path)
                    or (seed_project and normalize_filesystem_path(seed_project) != normalize_filesystem_path(source.project_path))
                ):
                    return {"ok": False, "error": "This sub-agent belongs to a different parent project."}
        # Resolving provider capabilities can require I/O. Never hold the mailbox or registry lock here.
        level = source.thinking_level
        if task_seed:
            route = task_seed.get("subAgentRoute") or {}
            if task_seed.get("agentMode") == "orchestrator" and route:
                thinking_level = None
            configured = source.params.get("_configuredThinkingLevel")
            if (route.get("provider") in (None, "", source.provider)
                    and route.get("model") in (None, "", source.model)):
                configured = route.get("thinkingLevel") or configured
            requested = configured or thinking_level
            level = requested or task_seed.get("thinkingLevel", level)
            if level != source.thinking_level and self._resolve_model_route:
                _, _, level = self._resolve_model_route(source.provider, source.model, level, not requested)
        with self._child_input_boundary(), self._lock:
            source = self._tasks[source.id]
            if (task_seed and self._child_steering and source.status in {"queued", "running"}
                    and source.handler in {"llm_worker", "llm_readonly"} and not source.cancel_requested
                    and seed_session_id and self._is_resumable_tip_locked(source)):
                if task_seed.get("planMode") and source.tool_profile != "read-only":
                    return {"ok": False, "error": "Cannot steer an execution worker from plan mode."}
                return self._steer_child_locked(source, new_task_text, level)
            if source.status not in RETRYABLE_STATUSES:
                return {"ok": False, "error": "only stopped sub-agent tasks can be resumed."}
            if source.handler not in {"llm_readonly", "llm_worker"} or not source.child_session_id:
                return {"ok": False, "error": "this sub-agent role does not support history resume."}
            if not source.resumable:
                return {"ok": False, "error": "this child has no resumable native history."}
            if source.child_session_id in self._active_child_sessions:
                return {"ok": False, "error": "this child session already has an active turn."}
            if not self._can_resume(source):
                return {"ok": False, "error": "this child has no resumable native history."}
            if not self._is_resumable_tip_locked(source):
                return {"ok": False, "error": "this turn has been replaced; resume the latest child turn."}
            role = self.roles.get(source.role)
            if role is None or role.handler not in {"llm_readonly", "llm_worker"} or source.role not in self.handlers:
                return {"ok": False, "error": "the original child role is unavailable."}

            # A resumed turn must never dispatch the original task's automatic
            # parent continuation a second time. The explicit resume request is
            # the owner of this turn and its result stays on the child lineage.
            params = copy.deepcopy(source.params)
            params.pop("_taskSeed", None)
            params.pop("taskSeed", None)
            params.pop("_parentSteer", None)
            if source.provider:
                params["provider"] = source.provider
            if source.model:
                params["model"] = source.model
            if task_seed is not None:
                params["_taskSeed"] = copy.deepcopy(task_seed)
            return self._start_child_turn(source, new_task_text, params, level, display_name, general_read_roots)

    def _start_child_turn(self, source, new_task_text, params, level, display_name=None, general_read_roots=None):
        return self.create_task(
            role=source.role,
            task=new_task_text,
            display_name=display_name or source.display_name,
            parent_chat_id=source.parent_chat_id,
            parent_session_id=source.parent_session_id,
            project_path=source.project_path,
            params=params,
            general_read_roots=source.general_read_roots if general_read_roots is None else general_read_roots,
            _child_session_id=source.child_session_id,
            _resume_of=source.id,
            _previous_route=(source.provider, source.model, level),
        )

    def _steer_child_locked(self, source, message, level):
        steering = self._child_steering
        request = {
            "sessionId": source.child_session_id, "targetClientTurnId": source.id,
            "chatId": source.parent_chat_id,
            "subAgentRoute": {"thinkingLevel": level},
            "clientTurnId": PARENT_STEER_PREFIX + secrets.token_hex(16), "message": message,
        }
        receipt = steering.submit_runtime_steer(request)
        if receipt.get("reason") in {"turn_not_active", "mailbox_full"}:
            # Admission and retirement leave a small gap between the registry
            # and the live turn. Reserve the same durable lane in that gap.
            receipt = steering.enqueue_runtime_followup(request)
        if not receipt.get("accepted"):
            return {"ok": False, "error": receipt.get("reason") or "Child input was not queued."}
        return {"ok": True, "status": "executed", "taskId": source.id, "mode": receipt["mode"],
                "queueId": receipt["queueId"], "summary": "Parent input queued for the child conversation."}

    def _continue_pending_steer_locked(self, task):
        # The turn has already settled its steering records. Only untouched
        # pending input can start another turn. Never replay inflight or stopped input.
        steering = self._child_steering
        session = task.child_session_id
        if not steering or not session or self._shutdown or task.status not in RETRYABLE_STATUSES:
            return False
        pending = steering.list_runtime_followups(session_id=session, include_terminal=False)
        if task.cancel_requested or task.status == "cancelled":
            for item in pending:
                if item["clientTurnId"].startswith(PARENT_STEER_PREFIX) and item["status"] == "pending":
                    steering.cancel_runtime_followup(item["queueId"], session)
            return False
        if not pending or task.status != "completed" or not self._can_resume(task):
            return False
        item = pending[0]
        if item["status"] != "pending" or not item["clientTurnId"].startswith(PARENT_STEER_PREFIX):
            return False
        claimed = steering.claim_runtime_followups(session_id=session, owner_id=task.id, queue_id=item["queueId"])
        if not claimed:
            return False
        entry = claimed[0]
        lease = (entry["queueId"], session, entry["claimToken"])
        try:
            # Continue the original delegation, including its parent callback,
            # without making an extra user instruction out of the parent note.
            params = {**task.params, "_parentSteer": True}
            self._start_child_turn(task, entry["message"], params, entry.get("subAgentRoute", {}).get("thinkingLevel", task.thinking_level))
        except (RuntimeError, OSError, ValueError) as error:
            steering.release_runtime_followup(*lease)
            if task.parent_continuation_status == "pending":
                self._record_parent_delivery_locked(task, "pending", reason="child_followup_paused", error=str(error))
            return False
        self._settle_child_steer_locked(task, lease)
        return True

    def _settle_child_steer_locked(self, task, lease):
        if task.parent_continuation_status == "pending":
            self._record_parent_delivery_locked(task, "cancelled", reason="continued_in_child_session")
        self._child_steering.ack_runtime_followup(*lease)

    def _recover_child_steers_locked(self):
        """Finish a handoff interrupted between claiming the note and acknowledging its successor."""
        steering = self._child_steering
        if not steering:
            return
        for item in steering.list_runtime_followups(include_terminal=False):
            if item["status"] != "claimed" or not item["clientTurnId"].startswith(PARENT_STEER_PREFIX):
                continue
            task = self._tasks.get(item.get("claimOwner"))
            if not task or task.child_session_id != item["sessionId"]:
                continue
            lease = (item["queueId"], task.child_session_id, item["claimToken"])
            # The lane claims only its head. A durable resumeOf row already
            # owns that note, even if its first model call never started.
            successor = self._tasks.get(self._resumed_by.get(task.id))
            if successor is None:
                steering.release_runtime_followup(*lease, keep_pending=True)
            elif successor.params.get("_parentSteer") is True:
                self._settle_child_steer_locked(task, lease)
