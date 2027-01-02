from __future__ import annotations
from backend.context import prompt as legacy_prompt
from backend.context.observations import RuntimePlannerDesktopObservation

from backend.host.settings import configure_paths
import json
from types import SimpleNamespace

import pytest

from backend.external.config import AgentGatewayConfig
from backend.skills.catalog import summarize_skill_registry
from agent_task_loop import AgentTaskLoop
from bundled_skill_delivery import SKILL_NAME, deliver_bundled_guide
from backend.tools.contracts import PlannerCatalogSnapshot, PlannerSkill, PlannerTool
from backend.agent.contracts import PlannerModelResult
from backend.agent.planner import RuntimePlannerService
from backend.context.native import build_native_plan_request
from backend.context.selection import ToolRecoveryScope, model_tool_payload
from backend.skills.scope import ACTIVATE_SKILL_SCHEMA


@pytest.fixture
def installed_guide(tmp_path):
    from backend.host import composition as app
    gateway = app.AGENT_GATEWAY
    previous = gateway.external_config.path, gateway.audit_dir
    configure_paths(gateway, tmp_path / "config" / "agent_gateway.json", tmp_path / "audit")
    gateway.external_config.save_config(AgentGatewayConfig(enabled=True, execution_mode="approval"))
    with app.SKILL_PACKAGE_WRITE_LOCK, gateway.skills.write_lock:
        deliver_bundled_guide(app.SKILL_PACKAGES.projection, gateway.skills.user_skills_dir, version="1.8.1")
    try:
        yield app, gateway
    finally:
        configure_paths(gateway, *previous)


def test_general_planning_provider_receives_compact_guide_metadata(installed_guide):
    app, gateway = installed_guide
    prompts = []
    planner = RuntimePlannerService(
        catalog=app.create_runtime_planner_catalog(), desktop=RuntimePlannerDesktopObservation(app.AGENT_GATEWAY.desktop.desktop_action_observation),
        model=SimpleNamespace(plan=lambda prompt: (prompts.append(prompt) or PlannerModelResult('{"action":"reply","reply":"fixture"}'))),
    )
    planner.plan_agent_turn(
        "以前能用，现在不知道哪里出了问题。请使用连接排障引导检查当前状态。只读，不修改工程。",
        {"_projectContextActive": False, "_internalToolBlocks": ["core"]}, {},
    )
    assert SKILL_NAME in prompts[0]
    assert "连接引导与日常排障" in prompts[0]
    assert "read_installed_skill" in prompts[0]
    assert "project_environment/files" in prompts[0]
    assert "Read a guide directly with read_installed_skill" in prompts[0]
    assert '{"block":"project_environment/files","tools":["read_installed_skill"]}' not in prompts[0]
    assert "# Purpose and triggering" not in prompts[0]  # Full instructions stay lazy.
    snapshot = app.create_runtime_planner_catalog().read("planning", project_context_active=False)
    names = {tool.runtime_name for tool in snapshot.visible_tools}
    assert {"vrcforge_list_installed_skills", "vrcforge_read_installed_skill"} <= names
    assert "vrcforge_register_project" not in names
    assert all(not tool.write for tool in snapshot.visible_tools)


@pytest.mark.parametrize("file", [None, "references/repair-guide.md", "references/zero-start.md"])
def test_actual_skill_reader_content_reaches_next_provider_turn(installed_guide, file):
    app, gateway = installed_guide
    params = {"name": SKILL_NAME, **({"file": file} if file else {})}
    read = gateway.runtime_skills.execute("vrcforge_read_installed_skill", params, "test")
    assert read["status"] == "executed", read
    content = read["result"]["content" if file else "instructions"]
    assert len(content) > 600
    prompts = []
    planner = RuntimePlannerService(
        catalog=app.create_runtime_planner_catalog(), desktop=RuntimePlannerDesktopObservation(app.AGENT_GATEWAY.desktop.desktop_action_observation),
        model=SimpleNamespace(plan=lambda prompt: (prompts.append(prompt) or PlannerModelResult('{"action":"reply","reply":"fixture"}'))),
    )
    planner.plan_agent_turn(
        "继续按刚读的引导诊断，不修改。",
        {"_projectContextActive": False, "_internalToolBlocks": ["project_environment/files"]}, {},
        loop_state=[{"tool": "vrcforge_read_installed_skill", "status": "executed", "result": read["result"]}],
    )
    # Both beginning and final acceptance guidance survive the model boundary.
    assert content.splitlines()[0] in prompts[0]
    assert content.splitlines()[-1] in prompts[0]
    assert "SkillReadPolicy=" in prompts[0]

    wire_output = json.dumps(planner.projection.observe_result(
        {"tool": "vrcforge_read_installed_skill", "status": "executed", "result": read["result"]},
    ), ensure_ascii=False)
    native = json.loads(wire_output)
    native_content = native["installedSkillRead"]["content" if file else "instructions"]
    assert native_content.splitlines() == content.splitlines()
    assert "installedSkillRead=" not in native["observation"]
    assert "SkillReadPolicy=" in native["observation"]


def test_loaded_real_guide_explicit_exit_restores_task_scope_not_user_permissions(installed_guide):
    app, gateway = installed_guide
    loaded = gateway.runtime_skills.execute(SKILL_NAME, {}, "test")
    assert loaded["status"] == "loaded"
    audit_before = gateway.audit.path.read_text(encoding="utf-8")
    assert "runtime_skill_package_loaded" in audit_before and SKILL_NAME in audit_before
    loop = AgentTaskLoop("Repair Core then inspect wardrobe")
    loop.activate_skill_policy(name=SKILL_NAME,
                               allowed_tools=loaded["result"].get("recommendedTools"), disallowed_tools=[])
    assert loop.skill_policy_block_reason("vrcforge_install_unity_core") == ""
    assert loop.skill_policy_block_reason("vrcforge_scan_wardrobe") == ""
    assert loop.skill_policy_block_reason("vrcforge_exit_skill") == ""
    before = gateway.external_config.ensure_config()
    with gateway.turns.scope._bind_runtime_skill_scope(loop):
        result = gateway.runtime_skills.execute("vrcforge_exit_skill", {"name": SKILL_NAME, "reason": "Return to the original wardrobe task."}, "test")
    assert result["status"] == "executed", result
    assert result["result"]["completionVerified"] is False
    assert loop.skill_policy_block_reason("vrcforge_scan_wardrobe") == ""
    assert not loop.approval_seed().get("skillPolicy")
    assert gateway.external_config.ensure_config() == before
    audit_after = gateway.audit.path.read_text(encoding="utf-8")
    assert audit_after.startswith(audit_before)
    assert "vrcforge_exit_skill" in audit_after
    # Caller-supplied names/session IDs cannot acquire another turn's loop.
    outside = gateway.runtime_skills.execute("vrcforge_exit_skill", {"name": SKILL_NAME, "reason": "outside"}, "test")
    assert outside["status"] == "failed"


def test_model_skill_activation_requires_intent_and_exposes_effective_scope(installed_guide):
    app, _gateway = installed_guide
    planner = RuntimePlannerService(catalog=app.create_runtime_planner_catalog(), desktop=None)
    loop = AgentTaskLoop("Inspect installed guides")

    def request(layer="execution"):
        return build_native_plan_request(
            planner.projection, [], observe=loop.planner_projection(), exposure_layer=layer,
            project_context_active=True, project_path="", internal_tool_blocks=["core"],
            global_instructions="", project_instructions="",
        )

    before, tools = request()
    activation_tools = [tool for tool in tools if tool.category == "runtime/skill"]
    assert [tool.name for tool in activation_tools] == ["activate_skill"]
    activated_definitions = []
    for message in before.get("messages", []):
        content = message.get("content")
        if isinstance(content, str) and "activatedToolDefinitions" in content:
            activated_definitions.extend(json.loads(content.split(": ", 1)[-1]).get("activatedToolDefinitions", []))
    activated_names = {definition["name"] for definition in activated_definitions}
    skill_catalog = planner.catalog_view.read("execution", project_context_active=True)
    skill_names = {skill.name for skill in skill_catalog.skills}
    assert "activate_skill" in activated_names
    assert not skill_names.intersection(activated_names)
    assert len(json.dumps(activated_definitions, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) < 1000
    reader = next(tool for tool in tools if tool.runtime_name == "vrcforge_read_installed_skill")
    assert reader.block == "core"

    activation, rejection = model_tool_payload(
        "activate_skill", {"name": SKILL_NAME, "arguments": {"source": "explicit"}}, tools,
        catalog=skill_catalog,
    )
    assert not rejection
    assert activation["skill_tool"] == SKILL_NAME
    assert activation["skill_params"] == {"activate": True, "arguments": {"source": "explicit"}}
    policy_scope = ToolRecoveryScope(skill_catalog, {"disallowedTools": [SKILL_NAME]})
    _, rejection = model_tool_payload("activate_skill", {"name": SKILL_NAME}, tools, catalog=policy_scope)
    assert rejection and rejection["issues"][0]["code"] == "tool_not_visible"
    registered = PlannerTool("activate_skill", "Registered read operation.", "read/debug", write=False,
                             input_schema=ACTIVATE_SKILL_SCHEMA)
    registered_action, rejection = model_tool_payload("activate_skill", {"name": "custom-target"}, [registered],
                                                       catalog=skill_catalog)
    assert not rejection
    assert registered_action["skill_tool"] == "activate_skill"
    assert registered_action["skill_params"] == {"name": "custom-target"}

    loader = next(tool for tool in tools if tool.name == "load_internal_tool_block")
    _, rejection = model_tool_payload("call_tool", {"tool": loader.runtime_name, "arguments": {"tools": []}}, tools)
    assert rejection["issues"][0]["code"] == "tool_not_visible"
    for args in ({}, {"name": ""}, {"name": SKILL_NAME, "arguments": None}):
        _, rejection = model_tool_payload("activate_skill", args, tools, catalog=skill_catalog)
        assert rejection
    _, rejection = model_tool_payload("activate_skill", {"name": "missing-skill"}, tools, catalog=skill_catalog)
    assert rejection and rejection["issues"][0]["path"] == "name"
    assert SKILL_NAME not in {tool.name for tool in request("planning")[1]}
    loop.activate_skill_policy(name=SKILL_NAME, allowed_tools=["vrcforge_list_directory"],
                               recommended_tools=["vrcforge_list_directory"], disallowed_tools=[])
    active, _ = request()
    available = json.loads(active["messages"][-1]["content"].split(": ", 1)[1])["availableToolNames"]
    assert "list_directory" in available and "exit_skill" in available
    assert "load_internal_tool_block" in available and "delegate_subagent" in available
    assert active["tools"] == before["tools"]
    loop.exit_skill(name=SKILL_NAME, reason="Switch reference")
    assert request()[0]["tools"] == before["tools"]

    for args, admitted in (({}, False), ({"activate": False}, False), ({"activate": True}, True)):
        reply = {"action": "skill", "skill_tool": SKILL_NAME, "skill_params": args}
        legacy = RuntimePlannerService(
            catalog=app.create_runtime_planner_catalog(), desktop=None,
            model=SimpleNamespace(plan=lambda _prompt: PlannerModelResult(json.dumps(reply))),
        )
        plan = legacy.plan_agent_turn("Consult the guide", {"_projectContextActive": True}, {}, exposure_layer="execution")
        assert bool(plan.get("skillNeeded")) == admitted


def test_disabled_unavailable_and_model_hidden_skills_are_not_advertised():
    catalog = PlannerCatalogSnapshot(
        visible_tools=(PlannerTool(name="read_installed_skill", runtime_name="vrcforge_read_installed_skill", description="Read", category="read/debug", write=False),),
        skills=tuple(
            PlannerSkill(name=name, source="user", skill_type="package", **flags)
            for name, flags in (
                ("visible-guide", {}), ("disabled-guide", {"enabled": False}),
                ("invalid-guide", {"available": False}), ("manual-only-guide", {"disable_model_invocation": True}),
            )
        ),
    )
    planner = RuntimePlannerService(catalog=SimpleNamespace(read=lambda *_args, **_kwargs: catalog), desktop=SimpleNamespace())
    prompt = legacy_prompt.build_llm_plan_prompt(planner.projection, "Help", [], internal_tool_blocks=["core"])
    assert "visible-guide" in prompt
    assert all(name not in prompt for name in ("disabled-guide", "invalid-guide", "manual-only-guide"))


def test_execution_request_activates_only_instruction_groups_with_real_body(installed_guide):
    app, gateway = installed_guide
    skill_rows = gateway.skills.build_skill_registry(
        gateway.external_config.ensure_config()
    )["skills"]
    groups = [row for row in skill_rows if row.get("skillType") == "group"]
    empty_groups = {
        row["name"]
        for row in groups
        if not str(row.get("instructions") or "").strip()
    }
    assert "project-golden-path-preflight" in empty_groups

    planner = RuntimePlannerService(catalog=app.create_runtime_planner_catalog(), desktop=None)
    request, _tools = build_native_plan_request(
        planner.projection,
        [],
        observe=AgentTaskLoop("Inspect installed skills").planner_projection(),
        exposure_layer="execution",
        project_context_active=True,
        project_path="",
        internal_tool_blocks=["core"],
        global_instructions="",
        project_instructions="",
    )
    activated = []
    for message in request.get("messages", []):
        content = message.get("content")
        if isinstance(content, str) and "activatedToolDefinitions" in content:
            payload = json.loads(content.split(": ", 1)[-1])
            activated.extend(payload.get("activatedToolDefinitions", []))

    activated_names = {row["name"] for row in activated}
    assert empty_groups.isdisjoint(activated_names)
    assert "activate_skill" in activated_names
    assert not ({skill["name"] for skill in skill_rows} & activated_names)


def test_readable_metadata_does_not_enable_general_mode_package_execution(installed_guide):
    app, _gateway = installed_guide
    planner = RuntimePlannerService(
        catalog=app.create_runtime_planner_catalog(), desktop=RuntimePlannerDesktopObservation(app.AGENT_GATEWAY.desktop.desktop_action_observation),
        model=SimpleNamespace(plan=lambda _prompt: PlannerModelResult(
            '{"action":"skill","skill_tool":"vrcforge-first-run-guide","skill_params":{}}'
        )),
    )
    plan = planner.plan_agent_turn(
        "Read the guide", {"_projectContextActive": False}, {}, exposure_layer="execution",
    )
    assert not plan.get("skillNeeded"), plan


@pytest.mark.parametrize("name,arguments", [
    ("vrcforge_load_internal_tool_block", {"tools": []}),
    ("vrcforge_read_installed_skill", {"name": SKILL_NAME}),
])
def test_shared_skill_runtime_names_route_through_registered_internal_alias(installed_guide, name, arguments):
    app, gateway = installed_guide
    read = gateway.runtime_skills.execute("vrcforge_read_installed_skill", {"name": SKILL_NAME}, "test")
    assert read["status"] == "executed"
    prompts = []
    planner = RuntimePlannerService(
        catalog=app.create_runtime_planner_catalog(), desktop=RuntimePlannerDesktopObservation(app.AGENT_GATEWAY.desktop.desktop_action_observation),
        model=SimpleNamespace(plan=lambda prompt: (prompts.append(prompt) or PlannerModelResult(json.dumps({
            "action": "skill", "skill_tool": name, "skill_params": arguments,
        })))),
    )
    plan = planner.plan_agent_turn(
        "Continue the read-only guide", {"_projectContextActive": False, "_internalToolBlocks": ["core"]}, {},
        loop_state=[{"tool": "vrcforge_read_installed_skill", "status": "executed", "result": read["result"]}],
    )
    assert plan.get("skillNeeded"), plan
    assert plan["skillTool"] == name
    assert not plan.get("writeNeeded")
    assert f"runtimeAlias={name}" in prompts[0]
    result = gateway.runtime_skills.execute(plan["skillTool"], {**plan["skillParams"], "sessionId": "skill-alias-test"}, "test")
    assert result["status"] == "executed", result


@pytest.mark.parametrize("requested,visible", [
    ("vrcforge_hidden", ()),
    ("vrcforge_unknown", (PlannerTool(name="unknown", description="read", category="read/debug", write=False),)),
    ("vrcforge_shared", (
        PlannerTool(name="one", runtime_name="vrcforge_shared", description="read", category="read/debug", write=False),
        PlannerTool(name="two", runtime_name="vrcforge_shared", description="read", category="read/debug", write=False),
    )),
    ("vrcforge_write", (PlannerTool(name="write_alias", runtime_name="vrcforge_write", description="write", category="write", write=True),)),
])
def test_runtime_alias_never_exposes_hidden_inferred_ambiguous_or_write_tools(requested, visible):
    catalog = PlannerCatalogSnapshot(visible_tools=visible, routable_tools=(
        PlannerTool(name="hidden", runtime_name="vrcforge_hidden", description="hidden", category="read/debug", write=False),
    ))
    planner = RuntimePlannerService(
        catalog=SimpleNamespace(read=lambda *_args, **_kwargs: catalog), desktop=SimpleNamespace(),
        model=SimpleNamespace(plan=lambda _prompt: PlannerModelResult(json.dumps({
            "action": "skill", "skill_tool": requested, "skill_params": {},
        }))),
    )
    plan = planner.plan_agent_turn("Read only", {"_projectContextActive": False}, {})
    assert not plan.get("skillNeeded"), plan
    assert not plan.get("writeNeeded"), plan


@pytest.mark.parametrize("requested", ["registered_reader", " registered_reader "])
@pytest.mark.parametrize("before,after", [(False, False), (False, True), (True, False), (True, True)])
def test_runtime_alias_requires_activation_at_prompt_and_dispatch(before, after, requested):
    tool = PlannerTool("inspect", "Read", "read", runtime_name="registered_reader",
                       requires_user_activation=True, write=False)
    catalog = PlannerCatalogSnapshot(visible_tools=(tool,), computer_use_model_invocable=before)

    def respond(prompt):
        nonlocal catalog
        assert ("runtimeAlias=registered_reader" in prompt) is before
        catalog = PlannerCatalogSnapshot(visible_tools=(tool,), computer_use_model_invocable=after)
        return PlannerModelResult(json.dumps({"action": "skill", "skill_tool": requested, "skill_params": {}}))

    planner = RuntimePlannerService(catalog=SimpleNamespace(read=lambda *_args, **_kwargs: catalog),
                                    desktop=None, model=SimpleNamespace(plan=respond))
    plan = planner.plan_agent_turn("Inspect", {}, {})
    assert not plan.get("writeNeeded")
    if before and after:
        assert plan["skillNeeded"] and plan["skillTool"] == tool.runtime_name
        assert plan["skillDisplayTool"] == tool.name
    else:
        assert not plan.get("skillNeeded")
        assert plan["argumentValidation"]["issues"][0]["code"] == "tool_not_visible"


@pytest.mark.parametrize("observe,arguments,issue", [
    ({"skillPolicy": {"disallowedTools": ["registered_reader"]}}, {"path": "a"}, "tool_not_visible"),
    ({"unloadedToolBlocks": ["core"]}, {"path": "a"}, "tool_not_visible"),
    ({}, {"path": 1}, "wrong_type"),
])
def test_runtime_alias_respects_current_scope_and_schema(observe, arguments, issue):
    tool = PlannerTool("inspect", "Read", "read", runtime_name="registered_reader", write=False,
                       input_schema={"type": "object", "properties": {"path": {"type": "string"}}})
    catalog = PlannerCatalogSnapshot(visible_tools=(tool,))
    reply = {"action": "skill", "skill_tool": tool.runtime_name, "skill_params": arguments}
    planner = RuntimePlannerService(catalog=SimpleNamespace(read=lambda *_args, **_kwargs: catalog),
        desktop=None, model=SimpleNamespace(plan=lambda _: PlannerModelResult(json.dumps(reply))))
    plan = planner.plan_agent_turn("Inspect", {}, observe)
    assert not plan.get("skillNeeded") and not plan.get("writeNeeded")
    assert plan["argumentValidation"]["issues"][0]["code"] == issue


@pytest.mark.parametrize("use_alias", [False, True])
def test_activated_bundled_guide_allows_its_readonly_discovery_and_support_reads(installed_guide, use_alias):
    app, gateway = installed_guide
    loaded = gateway.runtime_skills.execute(SKILL_NAME, {}, "test")
    assert loaded["status"] == "loaded"
    loop = AgentTaskLoop("Follow the connection guide")
    loop.activate_skill_policy(name=SKILL_NAME,
                               allowed_tools=loaded["result"].get("recommendedTools"),
                               recommended_tools=loaded["result"].get("recommendedTools"), disallowed_tools=[])
    for name, runtime_name, arguments in (
        ("load_internal_tool_block", "vrcforge_load_internal_tool_block", {"tools": []}),
        ("read_installed_skill", "vrcforge_read_installed_skill", {"name": SKILL_NAME}),
        ("read_installed_skill", "vrcforge_read_installed_skill", {"name": SKILL_NAME, "file": "references/repair-guide.md"}),
    ):
        planner = RuntimePlannerService(
            catalog=app.create_runtime_planner_catalog(), desktop=RuntimePlannerDesktopObservation(app.AGENT_GATEWAY.desktop.desktop_action_observation),
            model=SimpleNamespace(plan=lambda _prompt: PlannerModelResult(json.dumps({
                "action": "skill", "skill_tool": runtime_name if use_alias else name, "skill_params": arguments,
            }))),
        )
        plan = planner.plan_agent_turn("Follow the guide", {
            "_projectContextActive": True, "_internalToolBlocks": gateway.runtime_sessions.internal_tool_blocks("guide-policy-test"),
        }, loop.planner_projection(), exposure_layer="execution")
        assert plan.get("skillNeeded"), plan
        assert plan["skillTool"] == runtime_name
        assert loop.skill_policy_block_reason(plan["skillTool"]) == ""
        result = gateway.runtime_skills.execute(plan["skillTool"], {**plan["skillParams"], "sessionId": "guide-policy-test"}, "test")
        assert result["status"] == "executed", result
    # The guide now permits host downloads; the Shell's own authorization and
    # Unity-write checks still apply after this instruction-scope decision.
    assert loop.skill_policy_block_reason("vrcforge_execute_shell") == ""
    assert loop.skill_policy_block_reason("vrcforge_delete_path") == ""


def test_observe_summary_keeps_installed_guides_after_large_builtin_catalogue():
    registry = {"skills": [
        *[{"name": f"builtin-{index}", "source": "builtin", "skillType": "tool"} for index in range(325)],
        {"name": SKILL_NAME, "source": "user", "skillType": "package", "description": "Connection repair"},
    ]}
    summary = summarize_skill_registry(registry)
    assert summary["skills"][0]["name"] == SKILL_NAME
    assert summary["skills"][0]["description"] == "Connection repair"
    assert summary["truncated"] and summary["shownCount"] == 80


def test_bundled_guide_does_not_reintroduce_hidden_directory_entry(installed_guide):
    _app, gateway = installed_guide
    loaded = gateway.runtime_skills.execute(SKILL_NAME, {}, "test")
    assert loaded["status"] == "loaded"
    assert "vrcforge_read_installed_skill" in loaded["result"]["recommendedTools"]
    assert "vrcforge_load_internal_tool_block" not in loaded["result"]["recommendedTools"]
    assert "vrcforge_list_internal_tool_blocks" not in loaded["result"]["recommendedTools"]


def test_previous_directory_handler_remains_directly_callable(installed_guide):
    _app, gateway = installed_guide
    result = gateway.runtime_skills.execute("vrcforge_list_internal_tool_blocks", {"sessionId": "old-directory-compat"}, "test")
    assert result["status"] == "executed"
