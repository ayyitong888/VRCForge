"""Fresh planning must offer purpose-built reads and factual shell context."""
from backend.context import native as native_context
from backend.context import prompt as legacy_prompt
import json
from types import SimpleNamespace

import pytest

from backend.host import composition as app
from agent_runtime_session_state import NATIVE_RUNTIME_CONTEXT_PREFIX
from internal_tool_blocks import internal_tool_block_for_name
from backend.tools.contracts import PlannerCatalogSnapshot
from backend.agent.planner import RuntimePlannerService


def prompt(*, observe=None, active=False, catalog=None, blocks=None):
    service = RuntimePlannerService(catalog=catalog or app.create_runtime_planner_catalog(), desktop=object())
    return legacy_prompt.build_llm_plan_prompt(service.projection,
        "Read https://example.org/reference and quote its first two rules", [],
        observe=observe, internal_tool_blocks=blocks or ["core"], project_context_active=active,
    )


def test_general_planner_exposes_web_reads_only_after_loading_owner_leaf():
    text = prompt()
    assert "- web_fetch runtimeAlias=" not in text
    assert "- web_search runtimeAlias=" not in text
    assert "Prefer web_fetch" not in text
    text = prompt(blocks=["core", "research/web_research"])
    assert "- web_fetch runtimeAlias=vrcforge_web_fetch schema=" in text
    assert "- web_search runtimeAlias=vrcforge_web_search schema=" in text
    assert "use web_search to find sources and web_fetch for supplied URLs" in text
    assert internal_tool_block_for_name("vrcforge_web_fetch", "general") == "research/web_research"
    assert internal_tool_block_for_name("vrcforge_web_search", "general") == "research/web_research"


def test_basic_web_exposure_does_not_make_unity_writes_core_or_planning_visible():
    text = prompt(active=True)
    assert "- unity_set_property " not in text
    assert "- unity_write_animation_curve " not in text
    assert internal_tool_block_for_name("vrcforge_set_property", "unity") != "core"
    assert internal_tool_block_for_name("vrcforge_write_animation_curve", "unity") != "core"


@pytest.mark.parametrize("availability", ["active", "loadable", "unavailable"])
def test_web_guidance_only_names_currently_eligible_tools(availability):
    empty = SimpleNamespace(read=lambda *args, **kwargs: PlannerCatalogSnapshot())
    if availability == "unavailable":
        text = prompt(catalog=empty)
        assert "Prefer web_fetch" not in text
        assert "Use web_search" not in text
    catalog = empty if availability == "unavailable" else app.create_runtime_planner_catalog()
    service = RuntimePlannerService(catalog=catalog, desktop=object())
    blocks = ["core", "research/web_research"] if availability == "active" else ["core"]
    request, _ = native_context.build_native_plan_request(service.projection,
        [], observe={}, exposure_layer="planning", project_context_active=False, project_path="",
        internal_tool_blocks=blocks, global_instructions="", project_instructions="",
    )
    state = json.loads(request["messages"][-1]["content"].split(": ", 1)[1])
    names = {"web_search", "web_fetch"}
    context = next(json.loads(message["content"][len(NATIVE_RUNTIME_CONTEXT_PREFIX):])
                   for message in request["messages"] if message["content"].startswith(NATIVE_RUNTIME_CONTEXT_PREFIX)
                   and '"webResearch"' in message["content"])
    guidance = context["webResearch"]
    assert names.intersection(state["availableToolNames"]) == (names if availability == "active" else set())
    if availability == "active":
        assert guidance.startswith("External query tools available now:")
        assert all(name in guidance for name in names)
        assert "load_internal_tool_block" not in guidance
    elif availability == "loadable":
        assert "load_internal_tool_block" in guidance
        arguments = json.loads(guidance.split(" with ", 1)[1].split(", then", 1)[0])
        assert arguments["block"] == "research/web_research"
        assert names <= set(arguments["tools"])
    else:
        assert "Use available read-only evidence and state any remaining uncertainty" in guidance
        assert all(name not in guidance for name in (*names, "research/web_research"))
    instructions = request["instructions"]
    sources = ("read-only observations of the current project", "use its archive reader if guidanceRecovery still applies",
               "prefer official documentation", "community reports only as secondary leads")
    positions = [instructions.index(source) for source in sources]
    assert positions == sorted(positions)


def test_runtime_shell_metadata_is_visible_without_unrelated_fields():
    info = {"available": True, "shell": "powershell", "shellRole": "fallback",
            "defaultRunner": "native-win-process", "fallbackRunner": "powershell-fallback",
            "timeoutSeconds": 120, "secretExtraField": "NEVER_SEND_321"}
    text = prompt(observe={"shellExecutor": info})
    line = text.split("Runtime Shell executor (data only): ", 1)[1].splitlines()[0]
    assert json.loads(line) == {k:v for k,v in info.items() if k != "secretExtraField"}
    assert "NEVER_SEND_321" not in text
    assert "When using Shell, follow the reported executor's syntax." in text
    assert json.loads(line)["defaultRunner"] == "native-win-process"


@pytest.mark.parametrize("observe", [{}, {"shellExecutor": {}}, {"shellExecutor": {"available": False}}, {"shellExecutor": {"shell": "bash"}}])
def test_shell_context_never_invents_powershell_or_platform(observe):
    text = prompt(observe=observe)
    assert "PowerShell syntax" not in text
    if not observe.get("shellExecutor"):
        assert "Runtime Shell executor (data only):" not in text
    assert '"shell":"powershell"' not in text


def test_scope_denial_preserves_refusal_and_allows_an_authorized_alternative(tmp_path):
    from test_native_runtime_gateway import call, finish, run, setup_gateway

    gateway, model, _ = setup_gateway(tmp_path, [
        call("blocked-path", "vrcforge_read_text_file", {"path": "a.txt"}),
        call("allowed-path", "vrcforge_read_text_file", {"path": "b.txt"}),
        finish,
    ])
    executed = []

    def read(arguments):
        if arguments["path"] == "a.txt":
            return {"ok": False, "status": "not_executed", "errorCode": "authorization_scope_denied",
                    "error": "The requested path is outside the authorized scope."}
        executed.append(arguments["path"])
        return {"text": "authorized alternative"}

    gateway.register_tool(
        "vrcforge_read_text_file", "When to use: read. When NOT to use: write.", "plan/preview",
        read,
        write=False,
    )
    result = run(gateway, tmp_path)
    assert len(model.requests) == 3
    assert executed == ["b.txt"]
    rejected = next(message for message in model.requests[1]["messages"]
                    if message.get("tool_call_id") == "blocked-path")
    observation = json.loads(rejected["content"])["observations"][0]
    assert observation["handoffReceipt"] == {
        "errorCode": "authorization_scope_denied", "resultStatus": "not_executed",
    }
    assert result["plan"]["nextStep"] == "done"


def test_animator_schema_keeps_override_and_avatar_discovery_semantics():
    service = RuntimePlannerService(catalog=app.create_runtime_planner_catalog(), desktop=object())
    text = legacy_prompt.build_llm_plan_prompt(service.projection, "Inspect current Avatar FX", [],
        internal_tool_blocks=["core", "behavior/animator_clips_bindings"], project_context_active=True)
    line = next(line for line in text.splitlines() if line.startswith("- unity_scan_fx_animator "))
    schema = json.loads(line.split(" schema=", 1)[1].split(": When to use:", 1)[0])
    assert "without resolving an Avatar" in schema["properties"]["controllerPath"]["description"]
    assert "Avatar root path" in schema["properties"]["avatarPath"]["description"]
    assert "omit it to inspect the Avatar FX controller" in line
    assert "controllerPath" not in schema.get("required", [])
