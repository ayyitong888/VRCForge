import json
import pytest
from contextlib import nullcontext
from unittest.mock import patch

from backend.tools.contracts import AgentGatewayError
from context_compaction import compact_context
from agent_tool_result_reader import TOOL_NAME
from test_agent_loop_p0 import AgentLoopP0Tests as _Fixture

_Fixture.__test__ = False


def test_native_turns_only_open_the_requested_recovery_blob(tmp_path, monkeypatch):
    from agent_native_history_store import NativeHistoryStore
    from tests.test_native_runtime_gateway import call, run, setup_gateway

    archives = [compact_context([{"role": "user", "text": source}],
                                summarizer=lambda _: "previous turn")["recovery"]
                for source in ("first source", "second source")]
    opened = []
    original_read = NativeHistoryStore.read_recovery

    def track_read(store, session, binding, entry):
        opened.append(entry["sourceDigest"])
        return original_read(store, session, binding, entry)

    monkeypatch.setattr(NativeHistoryStore, "read_recovery", track_read)
    done = {"role": "assistant", "content": "done"}
    selected = archives[1]["sourceDigest"]
    gateway, model, _ = setup_gateway(tmp_path, [done, done,
        call("open-original", TOOL_NAME, {"archiveId": selected + ":0"}), done])
    run(gateway, tmp_path, clientTurnId="import", compactionRecovery=archives)
    run(gateway, tmp_path, clientTurnId="ordinary")
    assert opened == []
    run(gateway, tmp_path, clientTurnId="lookup")
    assert opened == [selected]
    assert "second source" in next(msg["content"] for msg in reversed(model.requests[-1]["messages"])
                                   if msg["role"] == "tool")


def test_compacted_route_omitted_from_summary_is_searchable_and_readable_by_source(tmp_path):
    from tests.test_native_runtime_gateway import call, run, runtime_state, setup_gateway

    source = r"  Original manual: Route C supports tracking from E:\fixture\Assets\Face.prefab. password=FIXTURE_VALUE"
    recovery = compact_context([
        {"role": "tool", "text": source},
        {"role": "assistant", "text": "There are two tracking routes, A and B."},
    ], summarizer=lambda _: "Two routes, A and B.")["recovery"]

    def search(request):
        catalog, = runtime_state(request)["compactionRecoveryInformation"]
        assert "historyQuery" in catalog and "Route C" not in catalog
        return call("search-" + str(len(model.requests)), TOOL_NAME, {"historyQuery": r"E:\fixture\Assets\Face.prefab"})

    def last_page(request):
        tool = next(msg for msg in reversed(request["messages"]) if msg["role"] == "tool")
        observation, = json.loads(tool["content"])["observations"]
        page = json.loads(observation["observation"].split("; retainedResultPage=", 1)[1])
        assert page["authority"] == "historical_context_data"
        return page

    def open_source(request):
        page = last_page(request)
        hit = next(item for item in page["items"] if item["role"] == "tool")
        assert hit["archiveId"] == recovery["sourceDigest"] + ":0"
        assert "Route C" in hit["excerpt"]
        return call("original-" + str(len(model.requests)), TOOL_NAME, {
            "archiveId": hit["archiveId"], "textOffset": hit["textOffset"]})

    def answer(request):
        page = last_page(request)
        assert page["text"] == source[page["textOffset"]:]
        return {"role": "assistant", "content": "The original manual also documents route C."}

    gateway, model, _ = setup_gateway(tmp_path, [search, open_source, answer] * 2)
    for turn, params in enumerate([{"compactionRecovery": [recovery]}, {}]):
        response = run(gateway, tmp_path, message="Compare the tracking routes", clientTurnId=str(turn), **params)
        assert response["plan"]["reply"] == "The original manual also documents route C."
    assert len(model.requests) == 6


def test_native_gateway_can_follow_history_hit_to_exact_ledger_receipt(tmp_path):
    from tests.test_native_runtime_gateway import call, run, setup_gateway

    source = "Archive original line: Product_ExtraVariant.unitypackage"
    receipt_id = "action_exact_history_fixture"

    def search(_request):
        return call("search-owned-receipt", TOOL_NAME, {"historyQuery": "ExtraVariant Product"})

    def page(request):
        tool = next(message for message in reversed(request["messages"]) if message["role"] == "tool")
        observation, = json.loads(tool["content"])["observations"]
        return json.loads(observation["observation"].split("; retainedResultPage=", 1)[1])

    def read(request):
        hit, = page(request)["items"]
        assert hit["receiptId"] == receipt_id
        assert hit["nextRequest"]["arguments"]["receiptId"] == receipt_id
        return call("read-owned-receipt", TOOL_NAME, {"receiptId": hit["receiptId"]})

    def answer(request):
        assert page(request)["text"] == source
        return {"role": "assistant", "content": "Recovered by exact receipt ID."}

    gateway, _, _ = setup_gateway(tmp_path, [search, read, answer])
    gateway.runtime_runs.append({"event": "runtime_turn_completed", "sessionId": "history-lookup", "projectRoot": str(tmp_path),
        "turnId": "original", "clientTurnId": "old", "steps": [{"actionId": receipt_id, "tool": "shell",
            "modelInformation": {"retainedBy": "agent_tool_result_reader", "payload": {"text": source}},
            "modelInformationRead": {"source": "owner_model"},
        }]})
    response = run(gateway, tmp_path, message="Recall the older package", sessionId="history-lookup")
    assert response["plan"]["reply"] == "Recovered by exact receipt ID."


def test_stored_compaction_source_is_rebound_and_readable_in_each_turn():
    from backend.agent.contracts import PlannerTurnMetadata

    fixture = _Fixture("test_loaded_skill_policy_blocks_disallowed_tool_then_allows_real_evidence")
    fixture.setUp()
    gateway = fixture.gateway
    tail = "ARCHIVED_HISTORY_FINAL_FACT"
    recovery = compact_context(
        [{"role": "user", "text": "original fact " * 2500 + tail}],
        summarizer=lambda _: "Short continuity summary",
    )["recovery"]
    references = []
    archive_parts = []
    phase = {"value": "catalog"}

    def plan(*args, **kwargs):
        state = kwargs.get("loop_state") or []
        if not state:
            text = args[2]["compactionRecoveryInformation"][0]
            manifest = json.loads(text.split("catalog (data):\n", 1)[1])
            assert "ARCHIVED_HISTORY_FINAL_FACT" not in text
            assert manifest["archiveCount"] == 1
            phase["value"] = "catalog"
            request = manifest["reader"]["nextRequest"]
        else:
            page = state[-1]["result"]
            if phase["value"] == "catalog":
                archive_item = next(item for item in page.get("items", [])
                                    if isinstance(item, dict) and item.get("jsonPointer") == "/archives")
                entries = archive_item["value"]
                assert entries and entries[0]["sourceEntryCount"] == len(recovery["sourceEntries"])
                archive_reader = entries[0]["reader"]
                references.append(archive_reader["resultRef"])
                phase["value"] = "archive"
                archive_parts.clear()
                request = {"tool": TOOL_NAME, "arguments": {
                    "resultRef": archive_reader["resultRef"], "source": "owner_model",
                    "jsonPointer": "/text", "offset": 0, "limit": 6,
                }}
            else:
                entry_items = [item for item in page.get("items", [])
                               if isinstance(item, dict) and item.get("jsonPointer") == "/text"]
                archive_parts.extend(item["value"] for item in entry_items)
                if not page.get("hasMore"):
                    assert json.loads("".join(archive_parts)) == recovery
                    return {"planner": "llm", "reply": "Recovered prior context.", "nextStep": "done",
                            "completionClaim": {"satisfied": True, "evidenceActionIds": [state[-1]["actionId"]]}}
                request = page["nextRequest"]
        assert request["tool"] in {TOOL_NAME, "read_tool_result"}
        return {"planner": "llm", "skillNeeded": True, "skillTool": TOOL_NAME,
                "skillParams": request["arguments"], "continueLoop": True, "nextStep": "call_skill"}

    try:
        with patch.object(gateway.turns.runtime_planner, "plan_agent_turn", side_effect=plan):
            # The second provider reads the same session's native record by
            # identity after switching to a route with no native binding.
            ref = {field: recovery[field] for field in ("sourceDigest", "summaryDigest", "summarySource")}
            for payload, metadata in [
                ({"compactionRecovery": [recovery]}, PlannerTurnMetadata(native_binding="fixture-native")),
                ({"compactionRecoveryRefs": [ref]}, PlannerTurnMetadata()),
            ]:
                with patch.object(gateway.turns.runtime_planner.turn_scope.binding, "bind", return_value=nullcontext(metadata)):
                    response = gateway.turns.run_turn({"message": "Recall the earlier facts",
                        "session_id": "recovery-reader", **payload})
                assert response["plan"]["nextStep"] == "done"
                assert response["plan"]["completionClaim"]["evidenceActionIds"] == [response["plan"]["task"]["actions"][-1]["actionId"]]
                assert all(row["tool"] != "runtime_context_information" for row in response.get("steps", []))
        assert len(set(references)) == 2
    finally:
        fixture.tearDown()


def test_gateway_state_has_one_bounded_catalog_and_all_twenty_entries_are_pageable():
    fixture = _Fixture("test_loaded_skill_policy_blocks_disallowed_tool_then_allows_real_evidence")
    fixture.setUp()
    gateway = fixture.gateway
    recoveries = [compact_context([{"role": "user", "text": f"archive-{i}"}], summarizer=lambda _: f"summary-{i}")["recovery"] for i in range(20)]
    catalog_entries = []
    state_lengths = []

    def plan(*args, **kwargs):
        state = kwargs.get("loop_state") or []
        if not state:
            text = args[2]["compactionRecoveryInformation"][0]
            state_lengths.append(len(text))
            assert "archive-0" not in text
            manifest = json.loads(text.split("catalog (data):\n", 1)[1])
            request = manifest["reader"]["nextRequest"]
            request["arguments"]["limit"] = 3
        else:
            page = state[-1]["result"]
            for item in page.get("items", []):
                if not isinstance(item, dict):
                    continue
                pointer = str(item.get("jsonPointer", ""))
                if pointer == "/archives" and isinstance(item.get("value"), list):
                    catalog_entries.extend(item["value"])
                elif pointer.startswith("/archives/"):
                    catalog_entries.append(item["value"])
            if not page.get("hasMore"):
                assert len(catalog_entries) == 20
                return {"planner": "llm", "reply": "catalog read", "nextStep": "done",
                        "completionClaim": {"satisfied": True, "evidenceActionIds": [state[-1]["actionId"]]}}
            request = page["nextRequest"]
        assert request["tool"] in {TOOL_NAME, "read_tool_result"}
        return {"planner": "llm", "skillNeeded": True, "skillTool": TOOL_NAME,
                "skillParams": request["arguments"], "continueLoop": True, "nextStep": "call_skill"}

    try:
        with patch.object(gateway.turns.runtime_planner, "plan_agent_turn", side_effect=plan):
            response = gateway.turns.run_turn({"message": "Read the recovery catalog", "session_id": "catalog-reader",
                                                "compactionRecovery": recoveries})
            assert response["plan"]["nextStep"] == "done"
            assert response["plan"]["completionClaim"]["evidenceActionIds"] == [response["plan"]["task"]["actions"][-1]["actionId"]]
        assert state_lengths and state_lengths[0] < 5000
    finally:
        fixture.tearDown()


def test_recovery_survives_http_request_projection_without_entering_history():
    from dashboard_api_models import AgentRuntimeMessageRequest
    from backend.application.turns import agent_runtime_request_payload

    recovery = compact_context([{"role": "user", "text": "original fact"}])["recovery"]
    request = AgentRuntimeMessageRequest(message="recall", compactionRecovery=[recovery])
    payload = agent_runtime_request_payload(request)
    assert payload["compactionRecovery"] == [recovery]
    assert not payload["history"]


@pytest.mark.parametrize("archive", [{}, [{"sourceDigest": "wrong"}]])
def test_invalid_archive_is_rejected_before_model_call(archive):
    fixture = _Fixture("test_loaded_skill_policy_blocks_disallowed_tool_then_allows_real_evidence")
    fixture.setUp()
    try:
        with patch.object(fixture.gateway.turns.runtime_planner, "plan_agent_turn") as planner:
            with pytest.raises(AgentGatewayError):
                fixture.gateway.turns.run_turn({"message": "recall", "compactionRecovery": archive})
            planner.assert_not_called()
    finally:
        fixture.tearDown()
