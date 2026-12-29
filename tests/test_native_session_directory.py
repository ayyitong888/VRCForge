"""Offline developer-prefix projection across native conversation boundaries."""
import json
import threading

from agent_native_history_store import NativeHistoryStore
from agent_runtime_native_turn import NativeRuntimeTurn
from agent_runtime_session_state import AgentRuntimeSessionState, AgentRuntimeSessionStatePorts
from backend.context.instructions import _owned_runtime_context
from backend.context.native import build_native_plan_request
from backend.host import composition
from tests.test_native_runtime_state_prefix import wire


def preview(turn, *, foreground, observe=None, instructions=""):
    history = turn.snapshot()["messages"]
    with composition.AGENT_GATEWAY.desktop.runtime_turn_context(
        {"sessionId": turn.session_id, "clientTurnId": "fixture"}, browser_available=foreground,
    ):
        request, tools = build_native_plan_request(
            composition.RUNTIME_PLANNER.projection, history, observe=observe or {},
            exposure_layer="execution", project_context_active=True, project_path=None,
            internal_tool_blocks=["core"], global_instructions=instructions, project_instructions="",
            directory_cache=turn.directory_cache,
        )
    return request, tools, len(history)


def project(turn, **kwargs):
    request, tools, start = preview(turn, **kwargs)
    turn.persist_following_context(request["messages"][start:-1])
    turn.persist_runtime_state(request["messages"][-1])
    changes = [row["directoryChanges"] for message in request["messages"][start:]
               if "directoryChanges" in (row := _owned_runtime_context(message))]
    return wire(request), {tool.name for tool in tools}, changes


def test_unloaded_unity_groups_expose_inputs_without_granting_writes():
    def entries(layer):
        request, tools = build_native_plan_request(
            composition.RUNTIME_PLANNER.projection, [{"role": "user", "content": "Inspect the current scene."}],
            observe={"agentMode": "execute" if layer == "execution" else "plan"},
            exposure_layer=layer, project_context_active=True, project_path=None,
            internal_tool_blocks=["core"], global_instructions="", project_instructions="",
        )
        return {tool.name: (tool, line) for tool in tools for line in request["instructions"].splitlines()
                if line.startswith(("W " + tool.name + "(", "R " + tool.name + "(", "RW " + tool.name + "("))}

    execution = entries("execution")
    transaction, row = execution["unity_execute_transaction"]
    assert "steps:array" in row and "properties" in row
    assert "properties" in transaction.input_schema["properties"]["steps"]["items"]["properties"]["op"]["enum"]
    observation, row = execution["unity_start_runtime_observation"]
    assert "stateBatch" in row and "states" in row
    assert "states" in observation.input_schema["properties"]["stateBatch"]["properties"]
    planning = entries("planning")
    assert "unity_start_runtime_observation" not in planning
    assert planning["unity_execute_transaction"][0].input_schema["properties"]["mode"]["enum"] == ["preview"]


def test_unadmitted_projection_does_not_seed_the_directory_for_a_retry():
    state = AgentRuntimeSessionState(AgentRuntimeSessionStatePorts(threading.RLock()))
    turn = NativeRuntimeTurn(state, None, "s", "user", "b", "Inspect.", [], None, None, None)
    before = turn.snapshot()
    candidate, _, _ = preview(turn, foreground=True)
    assert " browser(" in candidate["instructions"]
    assert turn.snapshot() == before
    admitted, _, changes = project(turn, foreground=False)
    assert " browser(" not in admitted[0]["content"]
    assert not changes
    answer = NativeRuntimeTurn(state, None, "s", "answer", "b", "Continue.", [], None, None, None)
    resumed, _, changes = project(answer, foreground=True)
    assert resumed[0] == admitted[0] and changes[0]["addedOrReplaced"]


def test_foreground_directory_survives_subagent_result_restart_and_compaction(tmp_path):
    store = NativeHistoryStore(tmp_path / "native")

    def reopen():
        return AgentRuntimeSessionState(AgentRuntimeSessionStatePorts(threading.RLock(), store))

    state = reopen()
    user = NativeRuntimeTurn(state, None, "s", "user", "b", "Inspect.", [], None, None, None)
    original, visible, _ = project(user, foreground=True)
    assert "browser" in visible
    state.append_native_assistant("s", binding="b", message={
        "role": "assistant", "content": None, "tool_calls": [{
            "id": "child", "type": "function", "function": {"name": "delegate_subagent", "arguments": "{}"},
        }],
    })
    seed = {"_nativeConversation": user.snapshot(), "_nativeCallId": "child"}
    continuation = NativeRuntimeTurn(reopen(), None, "s", "callback", "b", "", [], seed, None, None,
        subagent_batch=[{"context": seed, "completion": {"status": "completed"}, "plannerObservation": None}])
    resumed, visible, changes = project(continuation, foreground=False)
    assert resumed[:len(original)] == original
    assert "browser" not in visible
    assert changes == [{"unavailable": ["browser"]}]
    continuation.replace_compacted_history(continuation.snapshot(), "Earlier inspection.")
    background = NativeRuntimeTurn(reopen(), None, "s", "background", "b", "Continue.", [], None, None, None)
    compacted, visible, changes = project(background, foreground=False)
    assert compacted[0] == original[0] and "browser" not in visible
    assert changes == [{"unavailable": ["browser"]}]
    assert "call_batch or call_tool without loading" in compacted[0]["content"]
    access = next(json.loads(row["content"].split(": ", 1)[1]) for row in reversed(compacted)
                  if '"directoryChanges"' in str(row.get("content", "")))
    assert "availableToolNames" in access["directoryAccess"]
    assert "unavailable removes only the listed names" in access["directoryAccess"]
    answer = NativeRuntimeTurn(reopen(), None, "s", "answer", "b", "My answer.", [], None, None, None)
    answered, visible, changes = project(answer, foreground=True)
    assert answered[:len(compacted)] == compacted
    assert "browser" in visible and changes == [None]


def test_background_first_adds_signatures_without_freezing_language_or_plan_permissions():
    state = AgentRuntimeSessionState(AgentRuntimeSessionStatePorts(threading.RLock()))

    def turn(index):
        return NativeRuntimeTurn(state, None, "s", str(index), "b", "Inspect.", [], None, None, None)

    initial, _, _ = project(turn(1), foreground=False)
    current, visible, changes = project(turn(2), foreground=True)
    assert current[0] == initial[0]
    assert "browser" in visible
    assert any(" browser(" in line for _, line in changes[0]["addedOrReplaced"])
    restricted, visible, _ = project(turn(3), foreground=False, observe={"planMode": True},
                                     instructions="Reply in Spanish.")
    assert "Reply in Spanish." in restricted[0]["content"]
    assert "\nW " in initial[0]["content"] and "\nW " not in restricted[0]["content"]
    assert "browser" not in visible
