from __future__ import annotations
from backend.context import native as native_context

from agent_native_history_store import project_native_binding
import json

from backend.host.gateway import AgentGateway
from backend.agent.planner import RuntimePlannerService
from tests.test_dashboard_server import _TestRuntimePlannerCatalog, _TestRuntimePlannerDesktop
from tests.test_native_runtime_gateway import NativeModel, NativeTurn, finish
from tests.test_runtime_planner_service import FakeCatalog


def test_native_instructions_batch_independent_result_refs_with_exact_cursors():
    planner = RuntimePlannerService(
        catalog=FakeCatalog(),
        desktop=None,
    )

    request, _tools = native_context.build_native_plan_request(planner.projection,
        [{"role": "user", "content": "Read two independent result pages."}],
        observe={},
        exposure_layer="planning",
        project_context_active=False,
        project_path="",
        internal_tool_blocks=None,
        global_instructions="",
        project_instructions="",
    )

    assert "Batch ready independent reads, including supplied non-overlapping windows of the same resultRef." in request["instructions"]
    assert "Copy supplied resultRef, window and nextRequest arguments exactly." in request["instructions"]
    assert "Wait for a page when it determines the next cursor." in request["instructions"]
    assert "serializes Unity writes with approval, checkpoints and readback" in request["instructions"]
    assert "call_batch can combine reads, compatible supervised writes and post-commit observations" in request["instructions"]
    assert "planRef replaces tool and arguments, never approval" in request["instructions"]
    assert "Never replay committed steps" in request["instructions"]
    assert "earlier result field" in request["instructions"]
    assert "Wait for required evidence or a decision before choosing further actions." in request["instructions"]
    assert "Put final reply and enter_execution in separate responses." in request["instructions"]


def _multi_read_receipt():
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "read-alpha",
                "type": "function",
                "function": {
                    "name": "call_tool",
                    "arguments": json.dumps({"tool": "vrcforge_read_alpha", "arguments": {}}),
                },
            },
            {
                "id": "read-beta",
                "type": "function",
                "function": {
                    "name": "call_tool",
                    "arguments": json.dumps({"tool": "vrcforge_read_beta", "arguments": {}}),
                },
            },
        ],
    }


def test_one_native_response_runs_two_independent_reads_once_each(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    invoked = {"vrcforge_read_alpha": [], "vrcforge_read_beta": []}
    for name in invoked:
        gateway.register_tool(
            name,
            f"When to use: read {name}. When NOT to use: write data.",
            "plan/preview",
            lambda arguments, *, _name=name: invoked[_name].append(arguments) or {"name": _name},
            write=False,
        )
    config = gateway.external_config.ensure_config()
    config.enabled = True
    gateway.external_config.save_config(config)

    model = NativeModel([_multi_read_receipt(), finish])
    planner = RuntimePlannerService(
        catalog=_TestRuntimePlannerCatalog(gateway),
        desktop=_TestRuntimePlannerDesktop(gateway),
        model=model,
        turn=NativeTurn(),
    )
    gateway.bind_runtime_planner(planner)

    result = gateway.turns.run_turn({
        "message": "Read two independent records and report their names.",
        "sessionId": "two-independent-reads",
        "clientTurnId": "two-independent-reads-turn",
        "projectRoot": str(tmp_path),
        "maxAgenticTurns": 4,
    })

    assert result["ok"] is True
    assert len(model.requests) == 2
    assert invoked == {"vrcforge_read_alpha": [{}], "vrcforge_read_beta": [{}]}
    binding = project_native_binding(str(tmp_path))
    conversation = gateway.runtime_sessions.native_conversation(
        "two-independent-reads",
        binding=binding,
    )
    assert conversation is not None
    multi_call_messages = [
        message for message in conversation["messages"]
        if message.get("role") == "assistant"
        and len(message.get("tool_calls") or []) == 2
    ]
    assert len(multi_call_messages) == 1
