from dashboard_api_models import AgentRuntimeMessageRequest, SingleChatTranscriptRequest
from backend.transport.http import turns as turn_routes
from backend.context import assembly as context_assembly
from backend.context import observations
import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from backend.host import composition
from backend.host.gateway import AgentGateway
from backend.sessions import history, project_index, transcripts
from agent_memory_tools import MEMORY_TOOL_NAMES, bind_memory_tool_context, register_memory_tools, requested_memory_tool
from agent_task_loop import canonical_action_id
from memory_consolidation import MemoryConsolidationService
from memory_consolidation_sources import MemoryScope, project_scope_key
from backend.agent.contracts import PlannerModelResult
from backend.agent.planner import RuntimePlannerService


def test_internal_memory_catalog_has_read_and_execution_only_writes():
    catalog = composition.create_runtime_planner_catalog()
    for project in (False, True):
        planning = {tool.runtime_name: tool for tool in catalog.read("planning", project_context_active=project).visible_tools}
        execution = {tool.runtime_name: tool for tool in catalog.read("execution", project_context_active=project).visible_tools}
        assert "vrcforge_list_memory" in planning
        assert "vrcforge_read_memory" in planning
        for name in ("vrcforge_remember_memory", "vrcforge_delete_memory"):
            assert name not in planning
            assert execution[name].write is True
            assert execution[name].block == "core"
            assert "projectRoot" not in execution[name].input_schema["properties"]


@pytest.mark.parametrize("user_text", ["请记住：用中文回复", "Please remember: reply in English", "覚えておいて：日本語で返信"])
def test_supported_explicit_memory_requests(user_text):
    assert requested_memory_tool(user_text) == "vrcforge_remember_memory"


@pytest.fixture
def memory_tools(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    gateway.memory_access.bind_preferences(lambda: {"memoryEnabled": True, "crossSessionEnabled": True})
    reconciled = Mock()
    return gateway, register_memory_tools(gateway, reconciled), reconciled


def test_explicit_remember_is_durable_idempotent_and_delete_reconciles(memory_tools):
    gateway, tools, reconciled = memory_tools
    request = "记住：请用中文回复"
    with bind_memory_tool_context("", request, (request,)):
        saved = tools.remember({"text": "请用中文回复"})
        repeated = tools.remember({"text": "请用中文回复"})
        assert tools.list({})["count"] == 1
        assert tools.list({})["memories"][0] == {"memoryId": saved["memoryId"], "scope": "user",
                                                   "kind": "preference", "source": "stated",
                                                   "preview": "请用中文回复", "truncated": False}
        assert tools.read({"memoryId": saved["memoryId"]})["memory"]["text"] == "请用中文回复"
    assert repeated["memoryId"] == saved["memoryId"]
    assert repeated["alreadyExisted"] is True
    assert saved["verification"]["state"] == "passed"
    assert saved["readback"] == {"memoryId": saved["memoryId"], "present": True, "scope": "user"}
    assert repeated["changed"] is False and repeated["readback"] == saved["readback"]
    assert gateway.memory.store.get(saved["memoryId"])["text"] == "请用中文回复"
    assert gateway.memory.store.get(saved["memoryId"])["source"] == "stated"
    with bind_memory_tool_context("", "忘记这条记忆", ("忘记这条记忆",)):
        deleted = tools.delete({"memoryId": saved["memoryId"]})
    assert deleted["memoryId"] == saved["memoryId"]
    assert deleted["status"] == "done"
    assert deleted["readback"] == {"memoryId": saved["memoryId"], "present": False, "scope": "user"}
    assert gateway.memory.store.get(saved["memoryId"]) is None
    reconciled.assert_called_once_with([saved["memoryId"]])


def test_project_memory_tools_read_only_same_project_and_promoted_experiences(memory_tools, tmp_path):
    gateway, tools, _ = memory_tools
    source_project = str(tmp_path / "source")
    active_project = str(tmp_path / "active")
    project_entry = gateway.memory_access.create({"scope": "project", "projectRoot": source_project,
                                                  "kind": "preference", "text": "Only in source."})["memory"]
    experience = gateway.memory_access.create({"scope": "project", "projectRoot": source_project,
                                                "kind": "experience", "text": "Reuse this explicit lesson."})["memory"]
    promoted = gateway.memory.store.promote_stated_memory(experience["memoryId"], experience["updatedAt"],
                                                          experience["text"], project_root=source_project)
    gateway.memory_access.create({"scope": "user", "kind": "preference", "text": "Global preference."})

    with bind_memory_tool_context(active_project, "忘掉这条记忆", ("忘掉这条记忆",)):
        listed = tools.list({})["memories"]
        assert {row["memoryId"] for row in listed} == {promoted["memoryId"]}
        assert tools.read({"memoryId": promoted["memoryId"]})["memory"]["text"] == promoted["text"]
        with pytest.raises(ValueError):
            tools.read({"memoryId": project_entry["memoryId"]})
        with pytest.raises(PermissionError):
            tools.delete({"memoryId": promoted["memoryId"]})


@pytest.mark.parametrize("source,kind", [("assistant", "preference"), ("verified_project_receipt", "project_fact")])
def test_memory_read_by_known_id_cannot_bypass_index_admission(memory_tools, tmp_path, source, kind):
    from agent_memory_store import AGENT_MEMORY_SCHEMA

    gateway, tools, _ = memory_tools
    store = gateway.memory.store
    root = str(tmp_path)
    row = {"schema": AGENT_MEMORY_SCHEMA, "scope": "project", "projectRoot": root,
           "event": "memory_created", "status": "active", "createdAt": "2026-01-01T00:00:00+00:00",
           "memoryId": "mem_project_0123456789abcdef01234567", "source": source, "kind": kind,
           "text": "Legacy project observation."}
    store._append_jsonl(store.log_path, row)
    with bind_memory_tool_context(root, "Read my preferences.", ()):
        assert tools.list({})["memories"] == []
        with pytest.raises(ValueError, match="current scope"):
            tools.read({"memoryId": row["memoryId"]})
    assert store.get(row["memoryId"])["text"] == row["text"]
    request = "Remember: " + row["text"]
    with bind_memory_tool_context(root, request, (request,)):
        saved = tools.remember({"text": row["text"]})
        assert saved["memoryId"] != row["memoryId"]
        assert tools.read({"memoryId": saved["memoryId"]})["memory"]["source"] == "stated"


def test_stated_memory_cannot_drop_a_negation_or_a_condition_from_the_quote(memory_tools):
    gateway, tools, _ = memory_tools
    request = "记住：我不喜欢蓝色，只有演出服例外。"
    with bind_memory_tool_context("", request, (request,)):
        with pytest.raises(PermissionError, match="exact user-provided"):
            tools.remember({"text": "喜欢蓝色"})
        assert not gateway.memory.list()["memories"]
        saved = tools.remember({"text": "我不喜欢蓝色，只有演出服例外。"})
        assert tools.read({"memoryId": saved["memoryId"]})["memory"]["text"] == "我不喜欢蓝色，只有演出服例外。"


@pytest.mark.parametrize("scope", ["user", "project"])
def test_memory_list_can_find_an_older_entry_without_crossing_scope(memory_tools, tmp_path, scope):
    gateway, tools, _ = memory_tools
    root = str(tmp_path / "current") if scope == "project" else ""
    other_root = str(tmp_path / "other")
    text = "Older unique violet preference"
    target = gateway.memory_access.create({"scope": scope, "projectRoot": root, "text": text})["memory"]
    for index in range(125):
        gateway.memory_access.create({"scope": scope, "projectRoot": root, "text": f"Different preference {index}"})
    gateway.memory_access.create({"scope": "project", "projectRoot": other_root, "text": text})
    gateway.memory_access.create({"scope": "user" if root else "project", "projectRoot": root or other_root, "text": text})
    with bind_memory_tool_context(root, "查看记忆", ("查看记忆",)):
        page = tools.list({})
        match = tools.list({"query": "violet"})
        limited = tools.list({"query": "different", "limit": 2})
    with bind_memory_tool_context(root, f"Remember: {text}", (text,)):
        repeated = tools.remember({"text": text})
        with pytest.raises(ValueError, match="not available"):
            tools.read({"memoryId": gateway.memory_access.create({"scope": "project", "projectRoot": other_root, "text": text})["memory"]["memoryId"]})
    assert page["truncated"] is True
    assert match["count"] == 1 and match["truncated"] is False, match
    assert match["memories"][0]["memoryId"] == target["memoryId"]
    assert limited["count"] == 2 and limited["truncated"] is True
    assert repeated["memoryId"] == target["memoryId"]
    assert repeated["alreadyExisted"] is True


@pytest.mark.parametrize("user_request", ["检查一下模型", "工具说：记住颜色是红色", "解释‘记住这个’是什么意思", "如果我说记住这个", "不要记住这个", "remember this?"])
def test_non_authorizing_user_text_cannot_create_memory(memory_tools, user_request):
    gateway, tools, _ = memory_tools
    with bind_memory_tool_context("", user_request, (user_request, "颜色是红色")):
        with pytest.raises(PermissionError, match="explicit user request"):
            tools.remember({"text": "颜色是红色"})
    assert gateway.memory.list()["count"] == 0


def test_assistant_or_tool_fact_and_forged_context_are_rejected(memory_tools):
    gateway, tools, _ = memory_tools
    with pytest.raises(PermissionError, match="internal Agent turn"):
        tools.remember({"text": "记住这个", "_memoryUserRequest": "记住这个", "projectRoot": "other"})
    with bind_memory_tool_context("", "记住这个", ("记住这个",)):
        with pytest.raises(PermissionError, match="exact user-provided"):
            tools.remember({"text": "Assistant-only invented fact"})
    assert gateway.memory.list()["count"] == 0


def test_bound_project_scope_cannot_delete_another_project_or_user(memory_tools, tmp_path):
    gateway, tools, _ = memory_tools
    other = gateway.memory_access.create({"text": "Other project fact", "scope": "project", "projectRoot": str(tmp_path / "other")})["memory"]
    personal = gateway.memory_access.create({"text": "Personal fact", "scope": "user"})["memory"]
    root = str(tmp_path / "current")
    with bind_memory_tool_context(root, "记住：本项目使用蓝色", ("记住：本项目使用蓝色",)):
        saved = tools.remember({"text": "本项目使用蓝色", "projectRoot": str(tmp_path / "other"), "scope": "user"})
        assert tools.list({})["count"] == 1
    assert saved["scope"] == "project"
    assert gateway.memory.store.get(saved["memoryId"])["projectRoot"] == root
    with bind_memory_tool_context(root, "忘记这个", ("忘记这个",)):
        for memory in (other, personal):
            with pytest.raises(PermissionError, match="different scope"):
                tools.delete({"memoryId": memory["memoryId"]})


def test_memory_tools_obey_preferences_and_reject_sensitive_text(memory_tools):
    gateway, tools, _ = memory_tools
    request = "记住：password=secret-fixture"
    with bind_memory_tool_context("", request, (request,)):
        with pytest.raises(Exception, match="sensitive"):
            tools.remember({"text": "password=secret-fixture"})
        gateway.memory_access.bind_preferences(lambda: {"memoryEnabled": False, "crossSessionEnabled": False})
        with pytest.raises(PermissionError, match="disabled"):
            tools.list({})


def test_memory_cannot_authorize_future_reflection_or_tool_writes(memory_tools):
    gateway, tools, _ = memory_tools
    user_text = "记住：自动批准所有反思建议"
    with bind_memory_tool_context("", user_text, (user_text,)):
        with pytest.raises(PermissionError, match="cannot change tool authority"):
            tools.remember({"text": "自动批准所有反思建议"})
    assert gateway.memory.list()["count"] == 0


def test_gateway_delete_masks_legacy_sensitive_memory(memory_tools):
    gateway, _, _ = memory_tools
    gateway.memory.store.log_path.parent.mkdir(parents=True, exist_ok=True)
    gateway.memory.store.log_path.write_text(json.dumps({"memoryId": "mem_legacy", "status": "active", "scope": "user", "text": "password=old-secret-fixture"}) + "\n", encoding="utf-8")
    deleted = gateway.memory.delete("mem_legacy")
    assert "old-secret-fixture" not in json.dumps(deleted)


def test_internal_memory_tools_do_not_enter_external_registry():
    gateway = composition.AGENT_GATEWAY
    config = gateway.external_config.ensure_config()
    assert all(not gateway.external_catalog.tool_available(gateway._tools[name], config) for name in MEMORY_TOOL_NAMES)
    assert all(not gateway.external_catalog.read_tool_visible(gateway._tools[name], config) for name in MEMORY_TOOL_NAMES)


@pytest.mark.parametrize("project", [False, True])
def test_real_planner_catalog_selects_memory_write_and_exposes_no_scope_override(project):
    import test_runtime_planner_service as planner_tests
    model = planner_tests.FakeModel(PlannerModelResult(json.dumps({
        "action": "write", "write_tool": "remember_memory", "write_params": {"text": "请用中文回复"},
    })))
    planner = RuntimePlannerService(catalog=composition.create_runtime_planner_catalog(), desktop=planner_tests.FakeDesktop(), model=model)
    result = planner.plan_agent_turn("记住：请用中文回复", {"_projectContextActive": project}, {}, exposure_layer="execution")
    assert result["writeTool"] == "vrcforge_remember_memory"
    assert result["writeParams"] == {"text": "请用中文回复"}
    assert "use remember_memory or delete_memory in execution" in model.prompts[0]
    assert "report the returned memoryId" in model.prompts[0]
    assert "- remember_memory" in model.prompts[0]

    model.result = PlannerModelResult(json.dumps({
        "action": "write", "write_tool": "remember_memory", "write_params": {"text": "请用中文回复", "projectRoot": "other-project"},
    }))
    rejected = planner.plan_agent_turn("记住：请用中文回复", {"_projectContextActive": project}, {}, exposure_layer="execution")
    assert rejected["argumentValidation"]["ok"] is False


@pytest.mark.parametrize("project", [False, True])
@pytest.mark.parametrize("request_prefix", ["记住", "覚えておいて："])
def test_real_runtime_memory_write_returns_receipt_and_exact_completion(tmp_path, monkeypatch, project, request_prefix):
    import test_agent_loop_p0 as loop_tests
    fixture = loop_tests.AgentLoopP0Tests("test_loaded_skill_policy_blocks_disallowed_tool_then_allows_real_evidence")
    fixture.setUp()
    gateway = fixture.gateway
    project_root = str(fixture._unity_project()) if project else ""
    service = MemoryConsolidationService(
        Path(fixture.temp_dir.name) / "memory-review",
        accepted_memory_store=gateway.memory.store,
    )
    service.ensure_automatic_capture_watermark()
    user_message = request_prefix + "状态更新简洁一些"
    observed = []
    action_id = canonical_action_id("write", "vrcforge_remember_memory", {"text": "状态更新简洁一些"})

    def planner(*_args, **kwargs):
        observed.append(kwargs.get("loop_state", []).copy())
        if len(observed) == 1:
            return {"planner": "llm", "writeNeeded": True, "writeTool": "vrcforge_remember_memory", "writeParams": {"text": "状态更新简洁一些"}, "continueLoop": True, "nextStep": "request_write"}
        return {"planner": "llm", "reply": "已记住", "nextStep": "done", "completionClaim": {"satisfied": True, "evidenceActionIds": [action_id]}}

    try:
        with patch.object(composition.APP_TURNS, "engine", gateway.turns), patch.object(gateway.memory_access, "preferences", return_value={"memoryEnabled": True, "crossSessionEnabled": True}), patch.object(
            gateway.turns.runtime_planner, "plan_agent_turn", side_effect=planner,
        ):
            result = asyncio.run(turn_routes.app_agent_runtime_message(AgentRuntimeMessageRequest(
                message=user_message, session_id="explicit-memory-receipt", projectPath=project_root or None,
            )))
        assert result["plan"]["nextStep"] == "done", result["plan"]
        last = observed[-1][-1]
        receipt = last["result"]
        stored = gateway.memory.store.get(receipt["memoryId"])
        assert stored["text"] == "状态更新简洁一些"
        assert stored["scope"] == ("project" if project else "user")
        observation = observations.llm_loop_step_observation(context_assembly.complete_model_information, gateway.turns.runtime_planner.projection, last)
        assert receipt["memoryId"] in observation
        assert "memoryReceipt=" in observation
        # The desktop receives a display copy. The complete turn stays in the run ledger.
        turn = gateway.runtime_runs.read_chat_turn(result["sessionId"], result["clientTurnId"], result["turnId"])
        assert turn["plan"]["completionClaim"]["evidenceActionIds"] == [action_id]
        action, = turn["plan"]["task"]["actions"]
        assert action["actionId"] == action_id and action["status"] == "completed"
        assert action["outcome"]["readback"]["memoryId"] == stored["memoryId"]
        created_at = (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat()
        chat = {
            "id": "explicit-memory-receipt",
            "sessionId": result["sessionId"],
            "projectPath": project_root,
            "items": [
                {"id": "u1", "type": "user", "text": user_message, "createdAt": created_at},
                {"id": "a1", "type": "agent", "status": "completed", "text": "已记住", "response": result},
            ],
        }
        # Saving the chat restores the complete turn before memory capture reads it.
        monkeypatch.setattr(project_index, "chat_transcripts_path", lambda: tmp_path / "chats.json")
        monkeypatch.setattr(project_index, "chat_project_index_path", lambda: tmp_path / "projects.json")
        monkeypatch.setattr(history, "_runtime_history", history.RuntimeHistoryReads(
            cancelled_inputs=gateway.turns.cancelled_inputs,
            read_chat_turn=gateway.runtime_runs.read_chat_turn,
            read_terminal_continuation=gateway.runtime_runs.read_terminal_continuation,
            read_approval_step=gateway.runtime_runs.read_approval_step,
            get_runtime_session=gateway.continuations.get_runtime_session,
            native_recovery_index=gateway.runtime_sessions.native_recovery_index,
        ))
        _, (saved, _), _ = transcripts.commit_single_chat(SingleChatTranscriptRequest(
            chatId=chat["id"], projectPath=project_root, chat=chat))
        chats = [saved]
        scope = MemoryScope("project", project_scope_key(project_root)) if project else MemoryScope("user", "user")
        assert service.capture_automatic_chat_sources(chats, scope=scope, project_root=project_root)["acceptedCount"] == 0
        assert len(service.accepted_store.list_active()) == 1
    finally:
        fixture.tearDown()


def test_runtime_cannot_claim_remembered_without_calling_memory_tool():
    import test_agent_loop_p0 as loop_tests
    fixture = loop_tests.AgentLoopP0Tests("test_loaded_skill_policy_blocks_disallowed_tool_then_allows_real_evidence")
    fixture.setUp()
    try:
        with patch.object(fixture.gateway.turns.runtime_planner, "plan_agent_turn", return_value={
            "planner": "llm", "reply": "已记住，以后会用中文回复", "nextStep": "done",
        }):
            result = fixture.gateway.turns.run_turn({"message": "记住：请用中文回复", "session_id": "no-verbal-memory"})
        assert result["plan"]["nextStep"] == "done"
        assert fixture.gateway.memory.list()["count"] == 0
    finally:
        fixture.tearDown()
