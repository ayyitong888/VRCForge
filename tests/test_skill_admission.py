from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from backend.agent.action_preparation import policy_rejection
from backend.agent.turn_dispatch import activate_skill
from backend.skills.catalog import build_runtime_skill_payload
from backend.skills.scope import tool_block_reason
from backend.tools.contracts import PlannerTool, ToolEffect
from agent_task_loop import AgentTaskLoop, approval_completion, approval_task_context


AUDIT = "read-only-avatar-audit"
ENCRYPTION = "avatar-encryption-liltoon-apply-request"


@pytest.fixture
def guard_gateway(tmp_path):
    from backend.host import composition
    from test_avatar_domain_skill_packages import _install_sources
    from test_external_installed_skill_registry import isolated_installed_skill_gateway

    with isolated_installed_skill_gateway(tmp_path):
        gateway = composition.AGENT_GATEWAY
        _install_sources(tmp_path, gateway, [Path(__file__).parents[1] / "examples/skill-packages" / AUDIT])
        yield gateway


def _activate(gateway, loop, name):
    loaded = gateway.runtime_skills.execute(name, {"activate": True}, "guard-test")
    assert loaded["status"] == "loaded", loaded
    activate_skill(loop, {"tool": name}, loaded, turn_id="guard-turn", steps=[],
                   native_binding=False, result_reader_tool="")
    return loaded["result"]


def test_audit_dispatch_uses_actual_effect_and_fails_closed_on_unknown_tools(guard_gateway):
    loop = AgentTaskLoop("Inspect the avatar without writes")
    _activate(guard_gateway, loop, AUDIT)
    turns = guard_gateway.turns

    def rejection(name, arguments=None):
        return policy_rejection(
            {"skillTool": name, "skillParams": arguments or {}}, "skill",
            turns.runtime_planner.catalog_view, loop, turns.tool_for_name, turns.has_write_handler,
        )

    for name in ("vrcforge_agent_desktop_action", "vrcforge_scan_project_index",
                 "vrcforge_export_interrupted_apply_incident_bundle"):
        tool = turns.tool_for_name(name)
        assert tool.write is False and tool.effective_effect is ToolEffect.WRITE
        assert rejection(name).reason == "skill_read_only"
    assert rejection("vrcforge_unregistered_tool").reason == "skill_read_only_tool_status_unknown"
    assert rejection("vrcforge_unregistered_tool", {"activate": True}).reason == "skill_read_only_tool_status_unknown"
    assert rejection("vrcforge_list_avatars") is None
    assert rejection("avatar-head-swap", {"activate": True}) is None


@pytest.mark.parametrize("effect", ["write", "read"])
def test_host_owned_poll_respects_active_audit_even_when_write_flag_is_false(tmp_path, effect):
    from backend.agent.turn_decision import ReplyDecision
    from backend.external.config import AgentGatewayConfig
    from backend.host.gateway import AgentGateway
    from test_external_installed_skill_registry import write_installed_skill
    from tests.test_dashboard_server import bind_test_runtime_planner

    gateway = AgentGateway(tmp_path / "config" / "agent_gateway.json", tmp_path / "audit")
    gateway.external_config.save_config(AgentGatewayConfig(enabled=True))
    planner = bind_test_runtime_planner(gateway, lambda _prompt: '{"action":"reply","reply":"fixture"}')
    calls = []
    poll = "vrcforge_job_probe"
    gateway.register_tool(
        poll, "Observe a job.", "read/debug",
        lambda args: calls.append(args) or {"ok": True, "status": "completed", "jobId": "job"},
        polling=True, write=False, effect=effect,
    )
    path = write_installed_skill(tmp_path, "audit-fixture", permission_mode="read_only")
    target = {"tool": poll, "arguments": {"jobId": "job", "projectPath": str(tmp_path)}}
    activate = {"planner": "llm", "skillNeeded": True, "skillTool": path.name,
                "skillParams": {"activate": True}, "continueLoop": True, "nextStep": "call_skill"}
    reply = {"planner": "llm", "reply": "Stopped", "continueLoop": False,
             "nextStep": "done", "completionClaim": {"satisfied": False}}
    with patch.object(planner, "plan_agent_turn", side_effect=[activate, reply, reply]), \
            patch.object(ReplyDecision, "prepare_poll", side_effect=[None, target, None]):
        turn = gateway.turns.run_turn({"message": "Use audit", "projectRoot": str(tmp_path), "maxAgenticTurns": 3})
    assert turn["steps"][0]["status"] == "loaded"
    assert calls == ([target["arguments"]] if effect == "read" else [])


@pytest.mark.parametrize("order", [(AUDIT, ENCRYPTION), (ENCRYPTION, AUDIT)])
@pytest.mark.parametrize("first_exit", [AUDIT, ENCRYPTION])
def test_each_guard_can_exit_independently_after_approval_resume(guard_gateway, order, first_exit):
    loop = AgentTaskLoop("Inspect references and check the encryption request", session_id="guard-test")
    loaded = {name: _activate(guard_gateway, loop, name) for name in order}
    blocked = loaded[ENCRYPTION]["disallowedTools"]
    assert blocked
    context = approval_task_context(loop.approval_seed(requested_tool="inspect"), tool="inspect", arguments={})
    completion = approval_completion(context, raw_result={"ok": True}, outcome={"status": "ok"})
    resumed = AgentTaskLoop.from_approval_context(context, completion)
    remaining = ENCRYPTION if first_exit == AUDIT else AUDIT
    assert resumed.skill_policy_block_reason(blocked[0], is_write=True) == "skill_tool_disallowed"
    assert resumed.skill_policy_block_reason("other-write", is_write=True) == "skill_read_only"

    def leave(name):
        with guard_gateway.turns.scope._bind_runtime_skill_scope(resumed):
            result = guard_gateway.runtime_skills.execute(
                "vrcforge_exit_skill", {"name": name, "reason": "Done with this guard."}, "guard-test",
            )
        assert result["status"] == "executed", result
        assert result["result"]["name"] == name

    leave(first_exit)
    projection = resumed.planner_projection()
    policy = projection["skillPolicy"]
    assert projection["skillContext"]["name"] == remaining
    assert policy["activeGuards"] == [{
        "name": remaining, "permissionMode": loaded[remaining]["permissionMode"],
        "disallowedTools": [] if remaining == AUDIT else blocked,
    }]
    assert policy["permissionMode"] == loaded[remaining]["permissionMode"]
    assert policy["disallowedTools"] == ([] if remaining == AUDIT else blocked)
    assert resumed.skill_policy_block_reason("other-write", is_write=True) == (
        "skill_read_only" if remaining == AUDIT else ""
    )
    assert resumed.skill_policy_block_reason(blocked[0], is_write=True) == (
        "skill_read_only" if remaining == AUDIT else "skill_tool_disallowed"
    )
    leave(remaining)
    assert resumed.planner_projection()["skillPolicy"] == {}
    assert [guard["name"] for guard in context["skillPolicy"]["activeGuards"]] == list(order)


def test_old_saved_allowlist_does_not_restrict_new_tools() -> None:
    policy = {"name": "avatar-authoring", "allowedTools": ["vrcforge_list_avatars"]}
    assert not tool_block_reason(policy, "vrcforge_execute_transaction", is_write=True)


def test_read_only_uses_live_tool_effect_and_explicit_blacklist() -> None:
    policy = {
        "name": "avatar-audit",
        "permissionMode": "read_only",
        "disallowedTools": ["vrcforge_shell_process"],
    }
    read = PlannerTool("new-read", "New read", "inspect", "vrcforge_new_read", write=False)
    write = PlannerTool("new-write", "New write", "write", "vrcforge_new_write", write=True)
    assert tool_block_reason(policy, read) == ""
    assert tool_block_reason(policy, write) == "skill_read_only"
    assert tool_block_reason(policy, "vrcforge_new_write") == "skill_read_only_tool_status_unknown"
    assert tool_block_reason(policy, "vrcforge_new_read", is_write=False) == ""
    assert tool_block_reason(policy, "vrcforge_new_write", is_write=True) == "skill_read_only"
    assert tool_block_reason(policy, "vrcforge_shell_process", is_write=False) == "skill_tool_disallowed"


def test_ordinary_skill_activation_stacks_without_releasing_an_active_guard() -> None:
    loop = AgentTaskLoop("Audit then use additional guidance")
    loop.activate_skill_policy(
        name="read-only-audit", permission_mode="read_only",
        disallowed_tools=["vrcforge_shell_process"],
    )

    # Ordinary knowledge activation supplies recommendations but no lock fields.
    loop.activate_skill_policy(name="additional-guidance", recommended_tools=["vrcforge_list_avatars"])

    policy = loop.planner_projection()["skillPolicy"]
    assert policy["name"] == "read-only-audit"
    assert policy["permissionMode"] == "read_only"
    assert policy["disallowedTools"] == ["vrcforge_shell_process"]
    assert loop.skill_policy_block_reason("vrcforge_shell_process", is_write=False) == "skill_tool_disallowed"
    assert loop.skill_policy_block_reason("vrcforge_create_gameobject", is_write=True) == "skill_read_only"

    loop.exit_skill(name="read-only-audit", reason="The audit is complete.")
    assert loop.skill_policy_block_reason("vrcforge_create_gameobject", is_write=True) == ""


def test_runtime_package_references_are_pointers_but_other_files_stay_loaded() -> None:
    skill = {
        "name": "sample-skill",
        "skillType": "package",
        "source": "user",
        "instructions": "Use the package knowledge.",
        "allowedTools": ["read-this"],
        "supportFiles": ["references/advanced.md", "workflows/legacy.json"],
    }
    files = [
        {"path": "references/advanced.md", "content": "Detailed reference."},
        {"path": "workflows/legacy.json", "content": '{"steps":[]}'},
    ]
    payload = build_runtime_skill_payload(skill, {}, support_files=files)
    assert payload["recommendedTools"] == ["read-this"]
    assert "allowedTools" not in payload
    assert payload["supportFiles"] == [
        {"path": "references/advanced.md"},
        {"path": "workflows/legacy.json", "content": '{"steps":[]}'},
    ]


def test_non_package_support_files_keep_their_readable_contents() -> None:
    payload = build_runtime_skill_payload(
        {"name": "group-skill", "skillType": "group", "source": "builtin", "instructions": "Guide."},
        {},
        support_files=[{"path": "references/detail.md", "content": "Read this."}],
    )
    assert payload["supportFiles"] == [{"path": "references/detail.md", "content": "Read this."}]


def test_builtin_recommendation_visibility_does_not_disable_knowledge(tmp_path: Path, monkeypatch) -> None:
    from test_agent_skill_registry_service import _service

    service, _audits = _service(tmp_path)
    monkeypatch.setattr(type(service), "_skill_dependency_visible", lambda _self, *_args: False)
    group = {
        "name": "optional-runtime-skill",
        "allowedTools": ["vrcforge_build_test_avatar"],
        "instructions": "The knowledge stays useful when runtime support is absent.",
    }
    row = service._skill_from_builtin_group(group, service._ports.ensure_config())
    assert row["available"] is True
    assert row["allowedTools"] == []
    assert row["recommendedTools"] == ["vrcforge_build_test_avatar"]
    assert row["availabilityReasons"] == [
        "recommended runtime tool is unavailable: vrcforge_build_test_avatar"
    ]


def test_three_head_skills_complete_native_activation_and_unlocked_admission() -> None:
    from backend.context.native import build_native_plan_request
    from backend.context.selection import model_tool_payload
    from backend.host import composition

    names = (
        "avatar-head-swap",
        "avatar-head-swap-face-tracked",
        "avatar-head-swap-gesture-only",
    )
    gateway = composition.AGENT_GATEWAY
    catalog = composition.create_runtime_planner_catalog().read("execution", project_context_active=True)
    registry = {skill["name"]: skill for skill in gateway.skills.build_skill_registry()["skills"]}

    for name in names:
        registered = registry[name]
        assert registered["skillType"] == "group"
        assert registered["available"] is True
        assert registered["allowedTools"] == []
        assert registered["recommendedTools"]

        task_loop = AgentTaskLoop(f"Use {name}", session_id=f"admission-{name}", turn_id="turn")
        _request, native_tools = build_native_plan_request(
            composition.RUNTIME_PLANNER.projection,
            [],
            observe=task_loop.planner_projection(),
            exposure_layer="execution",
            project_context_active=True,
            project_path="",
            internal_tool_blocks=["core", "avatar", "materials", "integrations/gesture-manager", "diagnostics"],
            global_instructions="",
            project_instructions="",
        )
        action, rejection = model_tool_payload(
            "activate_skill", {"name": name}, native_tools, catalog=catalog,
        )
        assert rejection is None and action["skill_tool"] == name

        loaded = gateway.runtime_skills.execute(name, action["skill_params"], "skill-admission-test")
        assert loaded["status"] == "loaded", loaded
        assert not loaded.get("entrypointTool"), loaded
        receipt_id, instructions = activate_skill(
            task_loop,
            {"tool": name},
            loaded,
            turn_id="turn",
            steps=[],
            native_binding=False,
            result_reader_tool="",
        )
        assert receipt_id.startswith("skill-activation:")
        assert instructions == loaded["result"]["instructions"]
        assert "one Play session" in instructions and "equivalent observations" in instructions
        evidence = loaded["result"]["dynamicAcceptance"]
        assert "clear angled or downward view" in evidence["visualEvidence"]
        assert "occlusion or an unseen region cannot pass" in evidence["visualEvidence"]
        assert "no opening" in evidence["motionEvidence"]
        assert "restoration is unverified" in evidence["parameterRestoration"]
        assert task_loop.planner_projection()["skillPolicy"]["recommendedTools"] == registered["recommendedTools"]

        _active_request, active_tools = build_native_plan_request(
            composition.RUNTIME_PLANNER.projection,
            [],
            observe=task_loop.planner_projection(),
            exposure_layer="execution",
            project_context_active=True,
            project_path="",
            internal_tool_blocks=["core", "avatar", "materials", "integrations/gesture-manager", "diagnostics"],
            global_instructions="",
            project_instructions="",
        )
        by_runtime_name = {tool.name: tool for tool in active_tools}
        by_runtime_name.update({tool.runtime_name: tool for tool in active_tools if tool.runtime_name})
        admitted = (
            "call_batch",
            "vrcforge_execute_transaction",
            "vrcforge_start_runtime_observation",
            "vrcforge_get_runtime_observation",
            "vrcforge_capture_multi_screenshot",
            "vrcforge_query_engram",
        )
        for tool_name in admitted:
            assert tool_name in by_runtime_name, tool_name
            assert task_loop.skill_policy_block_reason(by_runtime_name[tool_name]) == "", tool_name
        assert "call_batch" not in registered["recommendedTools"]
        assert task_loop.skill_policy_block_reason("vrcforge_install_vpm_package", is_write=True) == ""
        assert task_loop.skill_policy_block_reason("vrcforge_exit_skill") == ""


def test_face_merge_remains_activatable_when_optional_build_tool_is_hidden(monkeypatch) -> None:
    from dataclasses import replace
    from backend.context.native import build_native_plan_request
    from backend.context.selection import model_tool_payload
    from backend.host import composition

    name = "face-tracking-four-piece-merge"
    gateway = composition.AGENT_GATEWAY
    service = gateway.skills
    ports = service._ports

    def hide_optional_build(tool_name, config):
        if tool_name == "vrcforge_build_test_avatar":
            return False
        return ports.write_handler_visible(tool_name, config)

    monkeypatch.setattr(service, "_ports", replace(ports, write_handler_visible=hide_optional_build))
    registered = next(skill for skill in service.build_skill_registry()["skills"] if skill["name"] == name)
    assert registered["available"] is True
    assert registered["validation"]["status"] == "warning"
    assert "recommended runtime tool is unavailable: vrcforge_build_test_avatar" in registered["availabilityReasons"]

    task_loop = AgentTaskLoop("Merge face tracking", session_id="admission-face-merge", turn_id="turn")
    _request, native_tools = build_native_plan_request(
        composition.RUNTIME_PLANNER.projection,
        [],
        observe=task_loop.planner_projection(),
        exposure_layer="execution",
        project_context_active=True,
        project_path="",
        internal_tool_blocks=["core", "avatar", "integrations/gesture-manager", "diagnostics"],
        global_instructions="",
        project_instructions="",
    )
    action, rejection = model_tool_payload(
        "activate_skill", {"name": name}, native_tools,
        catalog=composition.create_runtime_planner_catalog().read("execution", project_context_active=True),
    )
    assert rejection is None and action["skill_tool"] == name
    loaded = gateway.runtime_skills.execute(name, action["skill_params"], "skill-admission-test")
    assert loaded["status"] == "loaded", loaded
    payload = loaded["result"]
    assert "recommended runtime tool is unavailable: vrcforge_build_test_avatar" in payload["availabilityReasons"]
    assert payload["runtimeAcceptance"]["separateFromInstallation"] is True
    assert payload["runtimeAcceptance"]["installationDefault"] == "serialized_configuration_only"
    assert payload["runtimeAcceptance"]["runtimeUnverifiedWithoutSelection"] is True
    acceptance = " ".join(payload["acceptance"]).casefold()
    assert "runtime effects remain explicitly unverified for an installation-only request" in acceptance
    assert "accept only when" not in acceptance

    activation_step = {"tool": name}
    _receipt_id, instructions = activate_skill(
        task_loop,
        activation_step,
        loaded,
        turn_id="turn",
        steps=[],
        native_binding=False,
        result_reader_tool="",
    )
    assert "runtime effects remain explicitly unverified for an installation-only request" in instructions.casefold()
    assert task_loop.planner_projection()["skillPolicy"]["permissionMode"] == "approval_required"
