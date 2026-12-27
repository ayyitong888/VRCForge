"""Offline replay of changing investigation targets through both knowledge transports."""
from contextlib import contextmanager
import json

import pytest
from starlette.testclient import TestClient

from agent_mcp_2026 import PROTOCOL_VERSION
from agent_runtime_session_state import NATIVE_RUNTIME_CONTEXT_PREFIX
from backend.agent.turns import TurnEngine
from backend.context.knowledge import KnowledgeContext
from backend.host.register_reads import register_installed_skill_reads
from external_installed_skill_registry import ExternalInstalledSkillRegistryService
from external_mcp_approval import create_agent_mcp_app
from external_mcp_http import CLIENT_CONTEXT_META_KEY
from tests.test_agent_gateway_integrity import _external_gateway
from tests.test_native_context_compaction import fixture
from tests.test_native_runtime_state_prefix import wire


def _records():
    cases = [{"kind": "diagnostic_experience", "memoryId": f"case-{i}", "revision": "1",
              "appliesWhen": "interpolation", "usefulCheck": "Inspect the curve",
              "observation": "The midpoint moved", "resolution": "Prior choice", "sourceRefs": [f"r{i}"]}
             for i in range(10)]
    methods = [{"kind": "diagnostic_method", "memoryId": f"method-{i}", "revision": "1",
                "condition": "interpolation", "check": "Inspect the midpoint",
                "distinguishingObservation": "Compare both endpoints", "sourceExperienceRefs": ["case-0"]}
               for i in range(5)]
    return cases + methods


@contextmanager
def _native(tmp_path, knowledge):
    state, planner, model, turn = fixture(prior=False, limit=500_000)
    previous = []
    prior = {}

    def request(index, intent, targets):
        nonlocal previous, prior
        step = {"actionId": f"read-{index}", "result": {"gameObjectPaths": targets}}
        if previous:
            call_id = step["actionId"]
            state.append_native_assistant("s", binding="b", message={
                "role": "assistant", "content": None, "tool_calls": [
                    {"id": call_id, "type": "function", "function": {"name": "read", "arguments": "{}"}}]})
            state.settle_native_call("s", binding="b", call_id=call_id, content=json.dumps(step["result"]))
        prior, _ = TurnEngine._runtime_related_knowledge(
            None, knowledge, intent, [{"currentQuestion": intent}], [step], prior, None)
        with planner.turn_scope.bind({}):
            result = planner.plan_agent_turn("Continue checking", {}, {"relatedContext": prior}, native_turn=turn)
        assert result["nextStep"] == "done"
        current = wire(model.requests[-1])
        assert json.dumps(current[:len(previous)]) == json.dumps(previous), index
        assert "_availableClueIds" not in str(current)
        views = [json.loads(item["content"][len(NATIVE_RUNTIME_CONTEXT_PREFIX):])["relatedContext"]
                 for item in current[len(previous):] if item.get("role") == "developer"
                 and item.get("content", "").startswith(NATIVE_RUNTIME_CONTEXT_PREFIX)
                 and '"relatedContext":' in item["content"]]
        previous = current
        return views

    yield request


@contextmanager
def _external(tmp_path, knowledge):
    gateway = _external_gateway(tmp_path)
    gateway.external_knowledge.project_knowledge = lambda _: knowledge
    register_installed_skill_reads(registry=gateway, external_knowledge=gateway.external_knowledge,
                                   external_installed_skill_registry=ExternalInstalledSkillRegistryService(gateway.skills))
    tool = "vrcforge_get_knowledge_context"
    read = "vrcforge_read_sample_objects"
    targets_seen = []
    gateway.register_tool(read, "When to use: inspect a sample. When NOT to use: write.", "unity",
                          lambda _: {"ok": True, "gameObjectPaths": targets_seen}, write=False)
    gateway.external_catalog.register_external_mcp_unity_tool(read, "diagnostics")
    token = gateway.external_config.ensure_config().token
    meta = {"io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION,
            "io.modelcontextprotocol/clientCapabilities": {}, CLIENT_CONTEXT_META_KEY: "replay-context-001"}
    with TestClient(create_agent_mcp_app(gateway)) as client:
        topic = {}

        def call(name, arguments):
            response = client.post("/mcp", headers={
                "Accept": "application/json, text/event-stream", "Mcp-Protocol-Version": PROTOCOL_VERSION,
                "Mcp-Method": "tools/call", "Mcp-Name": name, "Authorization": f"Bearer {token}"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                      "params": {"_meta": meta, "name": name, "arguments": arguments}})
            assert response.status_code == 200, response.text
            result = response.json()["result"]
            assert not result.get("isError"), result
            return result["structuredContent"]["relatedContext"]

        def request(index, intent, targets):
            views = [call(tool, {**topic, "userIntent": intent})]
            topic["contextId"] = views[0]["contextId"]
            if targets:
                targets_seen[:] = targets
                views.append(call(read, topic))
            return views

        yield request
        # Explicit re-reads work without reattaching storage metadata.
        explicit = call(tool, {**topic, "selection": {"clueId": "method-1"}})
        assert [clue["clueId"] for clue in explicit["historicalClues"]] == ["method-1"]
        fresh = call(tool, {"userIntent": "interpolation"})
        assert fresh["contextId"] != topic["contextId"] and len(fresh["historicalClues"]) == 15
        assert "sourceRefs" not in json.dumps(fresh)
        assert all(c.get("details") or c.get("condition") for c in fresh["historicalClues"])
        quiet = call(tool, {"userIntent": "unrelated"})
        targets_seen[:] = ["interpolation"]
        implicit = call(read, {"contextId": quiet["contextId"]})
        assert "historicalClues" not in implicit and "withdrawn" not in implicit


@pytest.mark.parametrize("route", [_native, _external], ids=["native", "external-mcp"])
def test_repeated_investigation_delivers_revisions_only_on_explicit_lookup(tmp_path, route):
    records = _records()
    # The same 15 records are relevant from request 2 through 42. Only object focus changes.
    targets = {2: ["A", "B", "C", "D"], 6: ["E"], 10: ["B"], 11: ["G"],
               12: ["H", "I", "J"], 18: ["I", "K"], 24: ["A"]}
    service = KnowledgeContext(lambda: [], historical_records=lambda: records)
    with route(tmp_path, service) as send:
        for index in range(1, 50):
            if index == 43:
                records[0]["revision"] = "2"
            if index == 44:
                records[0]["useRevision"] = "3"
            if index == 47:
                removed = records.pop(0)
            if index == 49:
                records.insert(0, removed)
            intent = "unrelated" if index in (1, 45, 46, 47) else "interpolation"
            objects = [f"Avatar/{name}" for name in targets.get(index, [])]
            updates = send(index, intent, objects)
            if route is _native:
                assert not updates, index
                continue
            received = [(c["clueId"], c["revision"]) for u in updates for c in u.get("historicalClues", [])]
            expected = {2: [(r["memoryId"], "1") for r in records], 43: [("case-0", "2")],
                        44: [("case-0", "2/3")], 49: [("case-0", "2/3")]}.get(index, [])
            assert received == expected, index
            retired = [ref for u in updates for ref in u.get("withdrawn", [])]
            assert retired == ([{"clueId": "case-0", "revision": "2/3"}] if index == 47 else [])
            superseded = [ref for u in updates for ref in u.get("superseded", [])]
            assert superseded == ([{"clueId": "case-0", "revision": "1" if index == 43 else "2"}]
                                  if index in (43, 44) else [])
            if objects:
                reported = [obj["value"] for u in updates for obj in u.get("objects", [])]
                assert all(obj in reported for obj in objects), index
