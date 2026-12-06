"""Captured Gateway resources are the original source for compact external results."""
import json

import pytest
from starlette.testclient import TestClient

from agent_gateway import AgentGateway, create_agent_mcp_app
from investigation_sources import collect_investigation_records
from agent_mcp_2026 import PROTOCOL_VERSION
from external_mcp_http import CLIENT_CONTEXT_META_KEY, encode_mcp_name
from external_mcp_knowledge import TOOL
from test_external_installed_skill_registry import write_installed_skill
from test_scene_workflow_checkpoint_scope import _target


@pytest.fixture
def session(tmp_path):
    gateway = AgentGateway(tmp_path / "config/gateway.json", tmp_path / "audit")
    config = gateway.ensure_config()
    config.enabled = True
    gateway.save_config(config)
    gateway.register_tool(TOOL, "Find guidance.", "read/debug", gateway.external_knowledge.query, write=False, effect="session")

    with TestClient(create_agent_mcp_app(gateway)) as http:
        def request(method, name, params):
            meta = {"io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION,
                    "io.modelcontextprotocol/clientCapabilities": {}, CLIENT_CONTEXT_META_KEY: "test-client-readback-stream"}
            response = http.post("/mcp", json={"jsonrpc": "2.0", "method": method, "id": 1, "params": {**params, "_meta": meta}},
                                 headers={"Accept": "application/json, text/event-stream", "Mcp-Method": method,
                                          "Mcp-Name": encode_mcp_name(name), "MCP-Protocol-Version": PROTOCOL_VERSION,
                                          "Authorization": f"Bearer {config.token}"})
            assert response.status_code == 200, response.text
            return response.json()["result"]

        def call(name, **args):
            return request("tools/call", name, {"name": name, "arguments": args})

        def resource(uri):
            return json.loads(request("resources/read", uri, {"uri": uri})["contents"][0]["text"])

        yield gateway, call, resource


def test_old_renderer_gains_a_new_receipt_and_its_verified_target(session, tmp_path):
    gateway, call, resource = session
    gateway.register_tool("vrcforge_health", "Read health.", "read/debug", lambda _: {"ok": True}, write=False)
    write_installed_skill(tmp_path, "outfit", support_files={"fit.md": "Existing renderer fitting data."})
    project = tmp_path / "project"
    project.mkdir()
    target = _target(project)
    responses = iter([{"currentWeight": 80}, {"currentWeight": 65, "executionTarget": target}])
    name = "vrcforge_test_shape_readback"
    gateway.register_tool(name, "Read fixture weight.", "read/debug",
                          lambda _: {"ok": True, "rendererPath": "Avatar/Body", **next(responses)}, write=False)
    gateway.register_external_mcp_unity_tool(name, "avatar")
    start = call(TOOL, selection={"name": "outfit", "file": "fit.md"},
                 investigation={"currentQuestion": "Which reading belongs to this target?"})["structuredContent"]["relatedContext"]
    assert start["deliveries"][0]["text"] == "Existing renderer fitting data."
    topic = start["contextId"]
    observed = [call(name, contextId=topic)["structuredContent"] for _ in range(2)]
    assert [item["result"]["currentWeight"] for item in observed] == [80, 65]
    latest = resource(resource(topic)["canonicalUri"])["data"]
    assert latest["sourceUris"] == [item["operationResource"] for item in observed]
    assert latest["projectRoot"] == target["project"]["root"]
    assert latest["identity"]["avatarGlobalObjectId"] == target["avatar"]["globalObjectId"]
    assert all(not item.get("relatedContext", {}).get("deliveries") for item in observed)
    [case], _ = collect_investigation_records(gateway, str(project))
    assert [attempt["evidenceRef"] for attempt in case["evidence"]["attempts"]] == [observed[1]["operationResource"]]
    assert observed[0]["operationResource"] in case["evidence"]["sources"]


def test_large_scalar_remains_in_operation_resource_only(session):
    gateway, call, resource = session
    text = "0123456789" * 3500
    name = "vrcforge_test_external_document"
    gateway.register_tool(name, "Read fixture document.", "read/debug",
                          lambda _: {"ok": True, "content": text, "archiveId": "native-only-id"}, write=False)
    gateway.register_external_mcp_unity_tool(name, "avatar")
    wire = call(name)
    compact = wire["structuredContent"]
    assert text not in json.dumps(wire)
    assert compact["resultPresentation"]["fullResultUri"] == compact["operationResource"]
    assert "archiveId" not in json.dumps(wire)
    restored = resource(compact["operationResource"])
    assert restored["data"]["result"]["result"]["content"] == text
    assert "archiveId" not in json.dumps(restored)


def test_topic_question_change_selects_and_delivers_new_skill_without_changing_intent(session, tmp_path):
    gateway, call, _ = session
    gateway.register_tool("vrcforge_health", "Read health.", "read/debug", lambda _: {"ok": True}, write=False)
    for name in ("wardrobe", "shader"):
        write_installed_skill(tmp_path, name)
    intent = "看看这件衣服"
    first = call(TOOL, userIntent=intent, selection={"name": "wardrobe"})["structuredContent"]["relatedContext"]
    args = {"contextId": first["contextId"],
            "investigation": {"observed": "The shader changes after switching.", "currentQuestion": "Which shader?"}}
    second = call(TOOL, **args)["structuredContent"]["relatedContext"]
    assert [(page["name"], bool(page["text"])) for page in second["deliveries"]] == [("shader", True)]
    assert second["contextId"] == first["contextId"]
    assert not call(TOOL, **args)["structuredContent"]["relatedContext"].get("deliveries")
