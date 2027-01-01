from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from backend.tools.contracts import AgentGatewayError
from backend.host.gateway import AgentGateway
from agent_question_service import AgentQuestionServiceError
from execution_target import EXECUTION_TARGET_SCHEMA, canonical_namespace
from tests.execution_target_fixtures import project_identity
from tests.test_agent_question_service import HANDOFF
from tests.test_dashboard_server import bind_test_runtime_planner
from tests.test_native_runtime_gateway import call, setup_gateway


def _target(root: Path) -> dict[str, object]:
    project_root = str(root.resolve())
    target: dict[str, object] = {
        "schema": EXECUTION_TARGET_SCHEMA,
        "scope": "project",
        "project": {"root": project_root, "projectId": project_identity(project_root)},
        "editor": {
            "unityPid": 1234,
            "processStartTime": "2026-09-02T00:00:00Z",
            "coreInstanceId": "core-1",
        },
    }
    target["namespace"] = canonical_namespace(target)
    return target


def _gateway(tmp_path: Path) -> AgentGateway:
    gateway = AgentGateway(tmp_path / "config" / "agent_gateway.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    gateway.external_config.save_config(config)
    _register_call_user(gateway)
    return gateway


def _register_call_user(gateway: AgentGateway) -> None:
    gateway.register_tool(
        "vrcforge_call_user",
        "when-to-use: request human visual acceptance. when-NOT-to-use: routine checks.",
        "plan/preview",
        gateway.continuations.call_user,
        effect="session",
    )


@pytest.mark.parametrize("field", tuple(HANDOFF))
@pytest.mark.parametrize("invalid", [None, " \n ", 42])
def test_call_user_rejects_incomplete_handoff_before_persisting(tmp_path, field, invalid):
    gateway = _gateway(tmp_path)
    arguments = {"question": "Can you finish the setup?", **HANDOFF}
    if invalid is None:
        del arguments[field]
    else:
        arguments[field] = invalid
    with pytest.raises(AgentQuestionServiceError, match=field):
        gateway.continuations.call_user(arguments)
    assert not gateway.questions.log_path.exists()


def test_visual_checkpoint_needs_only_the_review_question_and_still_waits_for_the_user(tmp_path):
    arguments = {"kind": "visual_checkpoint", "question": "Does the outfit fit?"}
    gateway, model, _ = setup_gateway(tmp_path, [call("review", "vrcforge_call_user", arguments)])
    _register_call_user(gateway)
    response = gateway.turns.run_turn({
        "message": "Review the current result.", "sessionId": "review",
        "clientTurnId": "review-turn", "projectPath": str(tmp_path),
    })
    plan = response["plan"]
    assert plan["nextStep"] == "needs_user_action" and len(model.requests) == 1
    status = plan["businessStatus"]
    question = gateway.questions.get_public(status["questionId"])
    assert question["status"] == "pending" and question["kind"] == "visual_checkpoint"
    assert question["purpose"] == "visual_review"
    assert "userActionSummary" not in question and "userActionSummary" not in status
    assert [choice["resolution"] for choice in question["options"]] == ["pass", "fail"]


@pytest.mark.parametrize("native", [False, True])
def test_blocking_call_user_persists_waiting_boundary_and_replays_exact_handoff(tmp_path, native):
    arguments = {"question": "Can you finish the setup?", **HANDOFF}
    if native:
        gateway, model, _invocations = setup_gateway(tmp_path, [call("handoff", "vrcforge_call_user", arguments)])
        _register_call_user(gateway)
    else:
        gateway = _gateway(tmp_path)
        bind_test_runtime_planner(gateway, lambda _prompt: {"text": json.dumps({
            "action": "skill", "skill_tool": "vrcforge_call_user", "skill_params": arguments,
            "reply": "I opened the setup window.",
        })})
    response = gateway.turns.run_turn({
        "message": "Set up the fixture.", "sessionId": "setup",
        "clientTurnId": "setup-turn", "projectPath": str(tmp_path),
    })
    status = response["plan"]["businessStatus"]
    qid = status["questionId"]
    assert response["status"] == "blocked" and response["plan"]["nextStep"] == "needs_user_action"
    assert response["plan"]["completionGate"] == {
        "status": "needs_user_action", "reason": "question_pending", "questionId": qid,
    }
    assert status["userActionSummary"] == HANDOFF
    assert "completedAt" not in response
    assert not any(item["payload"].get("phase") == "final_answer" for item in response["timeline"])

    if native:
        assert len(model.requests) == 1
    restarted = AgentGateway(tmp_path / "restart.json", tmp_path / "audit")
    persisted = restarted.questions.get_scoped(qid, session_id="setup", project_root=str(tmp_path))
    assert persisted["status"] == "pending" and persisted["userActionSummary"] == HANDOFF
    assert persisted["purpose"] == "user_action"
    assert HANDOFF["afterUserAction"] in restarted.questions._continuation_prompt(persisted, answer_text="Done.")
    event = restarted.runtime_runs.read_events()[-1]
    assert event["event"] == "runtime_turn_waiting_user" and event["status"] == "blocked"
    assert "completedAt" not in event
    replay = restarted.continuations.get_runtime_session("setup", client_turn_id="setup-turn")["response"]
    assert replay["status"] == "blocked" and replay["plan"]["businessStatus"] == status
    assert "completedAt" not in replay


def test_external_call_user_is_visible_and_uses_project_root_from_execution_target(tmp_path: Path) -> None:
    gateway = _gateway(tmp_path)
    listed = gateway.build_external_mcp_tools("execution", ["*"])
    desc = next(item for item in listed if item["name"] == "vrcforge_call_user")
    assert desc["inputSchema"]["required"] == ["question"]
    assert set(desc["inputSchema"]["else"]["required"]) == set(HANDOFF)

    project = tmp_path / "UnityProject"
    project.mkdir()
    target = _target(project)
    start = "2026-01-01T00:00:00Z"
    (project / "Library" / "VRCForge").mkdir(parents=True)
    (project / "Library" / "VRCForge" / "mcp-core.json").write_text(json.dumps({
        "projectPath": str(project.resolve()), "projectId": project_identity(str(project.resolve())),
        "processId": os.getpid(), "processStartTime": start, "instanceId": "core-1",
    }), encoding="utf-8")
    target["editor"] = {"unityPid": os.getpid(), "processStartTime": start, "coreInstanceId": "core-1"}
    target["namespace"] = canonical_namespace(target)
    with gateway.resources.resource_context("external:trusted-chat"):
        result = gateway.external_tools.call_external_mcp_tool(
            "vrcforge_call_user",
            {
                "kind": "visual_checkpoint",
                "question": "Confirm the current visual checkpoint",
                "projectRoot": str(project),
                "executionTarget": target,
                **HANDOFF,
            },
        )
    assert result["status"] == result["outcome"]["status"] == "awaiting_approval"
    question = result["result"]["question"]
    assert question["projectRoot"] == str(project.resolve())
    assert question["sessionId"] == "external:trusted-chat"
    assert question["sourceTool"] == "call_user"
    assert "userActionSummary" not in question
    assert [option["id"] for option in question["options"]] == ["pass", "fail"]


def test_external_call_user_rejects_unbound_or_forged_scope(tmp_path: Path) -> None:
    gateway = _gateway(tmp_path)
    project = tmp_path / "UnboundProject"
    project.mkdir()
    with gateway.resources.resource_context("external:unbound-chat"):
        with pytest.raises(AgentGatewayError, match="authenticated project binding"):
            gateway.external_tools.call_external_mcp_tool(
                "vrcforge_call_user",
                {"question": "Cannot claim this project", "projectRoot": str(project), **HANDOFF},
            )


def test_external_call_user_uses_existing_non_unity_project_binding(tmp_path: Path) -> None:
    gateway = _gateway(tmp_path)
    project = tmp_path / "ChatProject"
    project.mkdir()
    gateway.workspace_guard.register_runtime_project_scope(str(project))
    with gateway.resources.resource_context("external:chat-only"):
        result = gateway.external_tools.call_external_mcp_tool(
            "vrcforge_call_user",
            {"question": "Need a human visual check", "projectRoot": str(project), **HANDOFF},
        )
    question = result["result"]["question"]
    assert question["sessionId"] == "external:chat-only"
    assert question["projectRoot"] == str(project.resolve())


def test_external_call_user_rejects_missing_handoff_when_scope_is_valid(tmp_path: Path) -> None:
    gateway = _gateway(tmp_path)
    project = tmp_path / "ChatProject"
    project.mkdir()
    gateway.workspace_guard.register_runtime_project_scope(str(project))
    with gateway.resources.resource_context("external:chat-only"):
        result = gateway.external_tools.call_external_mcp_tool(
            "vrcforge_call_user", {"question": "Need a human check", "projectRoot": str(project)},
        )
    assert (result["status"], result["reason"], result["errorCode"]) == (
        "failed", "invalid_arguments", "external_tool_arguments_invalid",
    )
    assert result["errorDetails"]["toolRoutingStarted"] is False
    assert not gateway.questions.log_path.exists()

