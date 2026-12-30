"""Bind delegated worker execution and failure receipts to the active host."""
from functools import partial

from backend.application import subagents, worker_handoff
from backend.notifications.events import publish_sub_agent_task_status
from sub_agent_collaboration_service import SubAgentCollaborationPorts, SubAgentCollaborationService, SubAgentExecutionPorts
from sub_agent_delegate import build_sub_agent_role_handlers


def build_collaboration(owner, roles, artifact_dir, lane_budget, completion, event_bus, parent_settled, providers):
    return SubAgentCollaborationService(SubAgentCollaborationPorts(
        artifact_dir=artifact_dir,
        gateway=SubAgentExecutionPorts(
            execute=owner.runtime_skills.execute,
            run_sub_agent_llm=owner.continuations.run_sub_agent_llm,
            wait_runtime_session_idle=owner.continuations.wait_runtime_session_idle,
        ),
        lane_budget=lane_budget,
        build_roles=lambda: roles,
        build_handlers=lambda gateway: build_sub_agent_role_handlers(gateway, roles),
        task_finished=completion.task_finished,
        parent_receipt=owner.continuations.has_sub_agent_receipt,
        failure_handoff=partial(worker_handoff.failure_handoff, owner.runtime_runs.read_events,
                                owner.progress_writes.unfinished_handoff),
        recover_blocked_worker=partial(subagents.recover_blocked_worker, owner.runtime_runs.read_events,
                                       owner.approval_transactions.list_approvals),
        task_status_changed=lambda payload: publish_sub_agent_task_status(event_bus.broadcast_from_sync, payload),
        parent_delivery_settled=parent_settled,
        cancel_child_runtime=owner.turns.cancellation.request_runtime_cancel,
        child_steering=owner.turns.steering,
        defer_cancelled_parent_delivery=partial(subagents.defer_cancelled_parent_delivery, event_bus.event_loop),
        defer_projection_load=True,
        resolve_model_route=partial(subagents.resolve_model_route, providers),
    ))
