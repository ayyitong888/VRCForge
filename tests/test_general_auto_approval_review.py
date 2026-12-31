from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent_runtime_event_projection import RUNTIME_TURN_EVENT_SCHEMA, project_runtime_turn_event
from backend.host import composition
from backend.approval.policy import write_handler_allows_future_category
from backend.providers.configuration_service import ProviderApiConfig
from backend.providers.turn_model import PreparedModel
from dashboard_api_models import AgentApprovalRevisionRequest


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

    assert decision.decision == "allow_auto"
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
    decision = composition.AGENT_GATEWAY.approval_transactions.auto_approval_reviewer(
        {"targetTool": "vrcforge_write_file", "arguments": {}}
    )
    assert decision.decision == "unavailable"


def test_dashboard_auto_review_names_the_live_permission_tier(monkeypatch) -> None:
    active = ProviderApiConfig(
        provider="openrouter", api_key="user-key", base_url="https://openrouter.ai/api/v1",
        model="deepseek/deepseek-v4-pro", api_type="auto",
    )
    observed: dict[str, str] = {}
    monkeypatch.setattr(composition._RUNTIME_PLANNER_TURN, "current_config", lambda: active)

    def review(_model, prompt):
        observed["prompt"] = prompt
        return SimpleNamespace(text='{"decision":"manual","reason":"The requested path leaves the active task."}')

    monkeypatch.setattr(PreparedModel, "review", review)
    decision = composition.AGENT_GATEWAY.approval_transactions.auto_approval_reviewer(
        {
            "permissionMode": "auto",
            "targetTool": "vrcforge_import_outfit_package",
            "riskLevel": "high",
            "arguments": {"packagePath": "C:/Workspace/SyntheticAssets/IncludedOutfit.unitypackage"},
            "preview": {
                "plan": {"source": {"path": "C:/Workspace/SyntheticAssets/IncludedOutfit.unitypackage"}},
                "importSummary": {"targetFolders": ["Assets/IncludedOutfit"],
                                  "fileCount": 352, "overwriteFiles": [],
                                  "codePayloadPaths": ["Assets/IncludedOutfit/Editor/Fixture.cs"]},
            },
            "taskContext": {
                "taskId": "synthetic-avatar-task",
                "objective": "Import the outfits that ship with this synthetic avatar project.",
                "currentWriteRequest": {
                    "inputId": "question-answer:default-outfit",
                    "text": "Native outfit",
                    "question": "Which outfit should be the default?",
                    "answerTaskId": "synthetic-avatar-task",
                    "assignmentTaskId": "synthetic-avatar-task",
                    "assignmentObjective": "Import the outfits that ship with this synthetic avatar project.",
                    "questionKind": "decision", "answerAction": "option",
                    "selectedOptionId": "native",
                    "questionOptions": [{"id": "native", "label": "Native outfit"}],
                    "openWork": [{"progressId": "wardrobe", "instanceId": "fourth",
                                  "title": "Prepare included outfits", "status": "in_progress"}],
                },
            },
        }
    )

    assert decision.decision == "manual"
    evidence = json.loads(str(observed["prompt"]).splitlines()[-1])
    assert evidence["permissionMode"] == "auto"
    assert evidence["userObjective"] == "Import the outfits that ship with this synthetic avatar project."
    assert evidence["currentAnswer"] == "Native outfit"
    assert "full permission" not in str(observed["prompt"]).lower()


def test_full_permission_followup_never_reaches_the_installed_review_provider(tmp_path, monkeypatch):
    from tests.test_native_permission_modes import _write_gateway_for_mode, _set_mode
    from tests.test_followup_write_scope import _active_context

    gateway, _, writes = _write_gateway_for_mode(tmp_path, [])
    _set_mode(gateway, "roslyn_full_auto")
    owner = gateway.approval_transactions
    owner.auto_approval_reviewer = composition.AGENT_GATEWAY.approval_transactions.auto_approval_reviewer
    monkeypatch.setattr(PreparedModel, "review", lambda *args: pytest.fail("unexpected provider request"))
    project = tmp_path / "UnityProject"
    result = owner._execute_write_request("fixture_write", {"projectRoot": str(project), "value": "changed"},
                                          "fixture", task_context=_active_context(project))
    assert result["status"] == "done" and len(writes) == 1
    assert not any(row["status"] == "pending" for row in owner.list_approvals())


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


@pytest.mark.parametrize(("action", "status"), [
    ("approve", "approved"), ("reject", "rejected"), ("request_revision", "revision_requested"),
])
def test_manual_decision_retires_pending_before_execution_or_continuation(action, status):
    context = {"sessionId": "s", "turnId": "t", "clientTurnId": "client"}
    approval = {"id": "approval", "status": status, "targetTool": "write",
                "taskContext": {**context, "usageParentTurnId": "parent", "objective": "private"}}
    decision = Mock(return_value={"ok": True, "approval": approval})
    events = []

    def record(kind, payload=None):
        events.append((kind, payload))

    def resume(*args, **kwargs):
        record("resumed")
        return {**context, "turnId": "next", "clientTurnId": "followup", "resumedApprovalId": approval["id"],
                "continuationSource": "approval_revision_requested" if action == "request_revision" else "approval_finished",
                "plan": {"nextStep": "done", "reply": "Done."}, "execution": {"private": "details"}}

    decisions = replace(composition.APPROVAL_DECISIONS, owns_external=lambda _: False, desktop=Mock(),
        goals=Mock(agent_goal_delivery_for_approval=Mock(return_value=None)),
        transactions=Mock(approve=decision, reject=decision, request_approval_revision=decision,
                          list_approvals=lambda: [approval], apply_approved=lambda _: record("executed")),
        continuations=Mock(resume_runtime_task_after_approval=resume), runs=Mock(list_runs=Mock(return_value={})),
        completion=SimpleNamespace(attach=lambda turn: turn, persist=project_runtime_turn_event, observe_continuation=None),
        events=Mock(broadcast_from_sync=record, broadcast=AsyncMock(side_effect=record)))
    request = AgentApprovalRevisionRequest(reason="Use another target.") if action == "request_revision" else None
    response = asyncio.run(getattr(decisions, action)("approval", request))
    assert events[0][0] == "agentApprovals"
    [row] = events[0][1]["approvals"]
    assert (row["id"], row["status"]) == ("approval", status)
    assert "objective" not in row["taskContext"]
    if action == "approve":
        (kind, payload), (execution, _) = events[1:3]
        assert execution == "executed" and kind == "agentRuntimeDelta"
        assert payload["phase"] == "running_tool" and payload["runningTool"] == "write"
        assert (payload["sessionId"], payload["turnId"], payload["clientTurnId"]) == ("s", "parent", "client")
        assert "objective" not in payload
    else:
        assert events[1][0] == "resumed" and all(kind != "executed" for kind, _ in events)
    [turn] = [payload for kind, payload in events if kind == "agentRuntimeTurn"]
    assert turn["schema"] == RUNTIME_TURN_EVENT_SCHEMA and turn["turnId"] == "next"
    assert "execution" not in turn
    assert response["continuation"]["resumedApprovalId"] == "approval"
