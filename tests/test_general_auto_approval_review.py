from __future__ import annotations

from backend.host import composition
from backend.approval.policy import write_handler_allows_future_category
from backend.providers.configuration_service import ProviderApiConfig
from backend.providers.turn_model import PreparedModel
from types import SimpleNamespace


def test_dashboard_auto_review_uses_bound_provider_and_tool_free_request(monkeypatch) -> None:
    active = ProviderApiConfig(
        provider="openrouter",
        api_key="user-key",
        base_url="https://openrouter.ai/api/v1",
        model="deepseek/deepseek-v4-pro",
        api_type="auto",
    )
    observed: dict[str, object] = {}
    monkeypatch.setattr(composition._RUNTIME_PLANNER_TURN, "current_config", lambda: active)

    def review(_model, prompt):
        observed["prompt"] = prompt
        return SimpleNamespace(text='{"decision":"allow_auto"}')

    monkeypatch.setattr(PreparedModel, "review", review)
    decision = composition.AGENT_GATEWAY.approval_transactions.auto_approval_reviewer(
        {
            "targetTool": "vrcforge_write_file",
            "riskLevel": "medium",
            "arguments": {
                "path": "C:/General/notes.txt",
                "content": "PRIVATE_CONTENT",
                "overwrite": False,
            },
        }
    )

    assert decision == "allow_auto"
    assert "PRIVATE_CONTENT" in str(observed["prompt"])
    assert "No external capabilities" in str(observed["prompt"])


def test_dashboard_auto_review_fails_closed_when_reviewer_errors(monkeypatch) -> None:
    active = ProviderApiConfig(
        provider="openrouter",
        api_key="user-key",
        base_url="https://openrouter.ai/api/v1",
        model="google/gemini-2.5-flash",
        api_type="auto",
    )
    monkeypatch.setattr(composition._RUNTIME_PLANNER_TURN, "current_config", lambda: active)

    def fail_review(_model, _prompt):
        raise RuntimeError("reviewer unavailable")

    monkeypatch.setattr(PreparedModel, "review", fail_review)
    assert composition.AGENT_GATEWAY.approval_transactions.auto_approval_reviewer(
        {"targetTool": "vrcforge_write_file", "arguments": {}}
    ) == "unavailable"


def test_general_manual_approvals_offer_once_reject_and_remembered_category() -> None:
    handlers = composition.AGENT_GATEWAY.approval_transactions._ports.state.write_handlers
    for target in (
        "vrcforge_edit_file",
        "vrcforge_write_file",
        "vrcforge_delete_path",
        "vrcforge_move_path",
        "vrcforge_apply_patch",
    ):
        handler = handlers[target]
        assert handler.allow_future_category is True
        assert handler.approval_category.startswith("general-file-")
        assert write_handler_allows_future_category(
            handler,
            {"targetTool": target, "riskLevel": "medium"},
        ) is True


def test_manual_approval_announces_the_tool_before_execution():
    import asyncio
    from dataclasses import replace
    from unittest.mock import AsyncMock, Mock

    context = {"sessionId": "s", "turnId": "t", "clientTurnId": "client"}
    approved = {"ok": True, "approval": {"targetTool": "write", "taskContext": {**context, "usageParentTurnId": "parent", "objective": "private"}}}
    events = []
    decisions = replace(composition.APPROVAL_DECISIONS, owns_external=lambda _: False, desktop=Mock(),
        goals=Mock(agent_goal_delivery_for_approval=Mock(return_value=None)),
        transactions=Mock(approve=Mock(return_value=approved), apply_approved=lambda _: events.append("executed")),
        continuations=Mock(resume_runtime_task_after_approval=Mock(return_value=None)),
        events=Mock(broadcast_from_sync=lambda kind, payload: events.append((kind, payload))))
    decisions.publish = AsyncMock()
    asyncio.run(decisions.approve("approval"))
    (kind, payload), execution = events
    assert execution == "executed" and kind == "agentRuntimeDelta"
    assert payload["phase"] == "running_tool" and payload["runningTool"] == "write"
    assert (payload["sessionId"], payload["turnId"], payload["clientTurnId"]) == ("s", "parent", "client")
    assert "objective" not in payload
