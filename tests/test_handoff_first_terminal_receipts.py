from tests.compaction_fixture import make_compactor
import json
from types import SimpleNamespace

from backend.agent.contracts import PlannerModelResult
from backend.host.gateway import AgentGateway
from agent_handoff_folding import pack_native_handoff
from agent_handoff_graph import parse_handoff_graph, serialize_handoff_graph
from agent_native_handoff_blocks import NATIVE_MACHINE_HANDOFF_ID
from tests.test_native_context_compaction import fixture
from tests.test_native_model_handoff import _request


def test_first_compaction_indexes_completed_native_receipts_and_archives_older_pages(tmp_path, monkeypatch):
    from backend.host import composition

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    monkeypatch.setattr(composition, "AGENT_GATEWAY", gateway)

    class SummaryModel:
        def plan(self, _prompt, *, _purpose, **_kwargs):
            assert _purpose == "summary"
            return PlannerModelResult(text=json.dumps({"reply": "Retained the observed desktop work."}),
                                      finish_reason="stop")

    config = SimpleNamespace(provider="openai", model="fixture", base_url="", api_type="", api_key="fixture")
    compactor = make_compactor(
        SimpleNamespace(current_config=lambda: config), SummaryModel(),
        gateway,
    )
    state, planner, _, turn = fixture(compactor, prior=False, limit=80_000)
    call_ids = [f"desktop-call-{index}" for index in range(100)]
    tool = "vrcforge_agent_desktop_action"
    for call_id in call_ids:
        state.append_native_assistant("s", binding="b", message={
            "role": "assistant",
            "tool_calls": [{"id": call_id, "type": "function", "function": {
                "name": "call_tool",
                "arguments": json.dumps({"tool": tool, "arguments": {
                    "params": {"operation": "list_windows"},
                }}),
            }}],
        })
        state.settle_native_call("s", binding="b", call_id=call_id, content=json.dumps({
            "observations": [{"runtimeTool": tool, "kind": "skill", "outcome": {"status": "ok"}}],
        }))
    state.append_native_assistant("s", binding="b", message={"role": "assistant", "content": "Desktop checks finished."})

    before = turn.snapshot()
    assert not before.get("handoffArchive")
    with planner.turn_scope.bind({}):
        planner.native_compaction.compact(_request(planner, before), turn, force=True, expected_snapshot=before)
    assert turn.compaction["applied"] is True
    after = turn.snapshot()
    archive = after["handoffArchive"]
    graph_text = archive[NATIVE_MACHINE_HANDOFF_ID]["text"]
    graph = parse_handoff_graph(graph_text)
    assert graph is not None
    [index] = [node for node in graph["nodes"].values() if node.get("settledOperationIndex")]
    assert not any(node.get("operationRef") for node in graph["nodes"].values())
    from agent_handoff_folding import settled_operation_rows

    def record(row):
        return json.loads(state.native_handoff_archive("s", binding="b", message_id=row["messageId"])["text"])

    recent = list(settled_operation_rows(index))
    assert [record(row)["node"]["operationRef"]["callId"] for row in recent] == call_ids[-40:]
    older = []
    page = index["settledPage"]
    first_archived_operation = None
    while page:
        payload = json.loads(state.native_handoff_archive("s", binding="b", message_id=page)["text"])
        rows = [record(row) for row in payload["operations"]]
        older[:0] = [row["node"]["operationRef"]["callId"] for row in rows]
        first_archived_operation = rows[0]
        page = payload["previousPage"]
    assert older == call_ids[:-40]

    # The same archived receipt can be present again in a continuation prefix.
    # Replaying it cannot claim the newest position or create another page.
    size = len(archive)
    graph["nodes"][first_archived_operation["id"]] = first_archived_operation["node"]
    assert pack_native_handoff(serialize_handoff_graph(graph), archive) == graph_text
    assert len(archive) == size
