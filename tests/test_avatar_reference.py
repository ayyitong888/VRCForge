"""The built-in avatar reference is read only by an explicit knowledge tool call."""

import json


from backend.host import composition
from tests.test_external_installed_skill_registry import external_result, isolated_installed_skill_gateway
from tests.test_native_runtime_gateway import call, run, setup_gateway


TOOL = "vrcforge_get_knowledge_context"


def test_reference_index_and_one_topic_are_available_without_an_installed_skill(tmp_path):
    with isolated_installed_skill_gateway(tmp_path):
        tools = composition.AGENT_GATEWAY.build_external_mcp_tools("planning", tool_blocks=["skills/installed"])
        tool = next(row for row in tools if row["name"] == TOOL)
        assert "reference" in tool["inputSchema"]["properties"]
        assert "matchAvatarWriteDefaults" not in json.dumps(tool)
        index = external_result(TOOL, {"reference": "index"})["result"]
        assert all(set(item) == {"id", "title"} for item in index["topics"])
        ids = [item["id"] for item in index["topics"]]
        assert len(set(ids)) == len(ids)
        assert "matchAvatarWriteDefaults" not in str(index)
        for topic in ids:
            reply = external_result(TOOL, {"reference": topic})
            selected = reply["result"]
            assert selected["id"] == topic and selected["text"]
            assert "topics" not in selected and "relatedContext" not in reply
        fx = external_result(TOOL, {"reference": "fx_animation"})["result"]
        assert "matchAvatarWriteDefaults" in fx["text"] and "Write Defaults" in fx["text"]
        assert "boneRegion" not in fx["text"]


def test_native_query_delivers_only_the_requested_reference_in_a_tool_result(tmp_path):
    gateway, model, _ = setup_gateway(tmp_path, [
        call("read", TOOL, {"reference": "occlusion"}),
        {"role": "assistant", "content": "Read the selected reference."},
    ])
    from backend.host.register_reads import register_installed_skill_reads
    register_installed_skill_reads(registry=gateway,
                                  external_installed_skill_registry=composition.EXTERNAL_INSTALLED_SKILL_REGISTRY,
                                  external_knowledge=gateway.external_knowledge)
    result = run(gateway, tmp_path, message="Inspect the avatar.")
    assert result["steps"][0]["status"] == "executed"
    assert "boneRegion" not in str(model.requests[0]["messages"])
    output, = [m for m in model.requests[-1]["messages"] if m.get("tool_call_id") == "read"]
    assert "boneRegion" in output["content"] and "focusRegion" in output["content"]
    assert "matchAvatarWriteDefaults" not in output["content"]
    assert "mechanismWarnings" not in str(model.requests[-1]["messages"])


def test_regular_knowledge_queries_and_receipts_do_not_select_avatar_references(tmp_path, monkeypatch):
    from mcp_resource_registry import McpResourceRegistry

    gateway = composition.AGENT_GATEWAY
    catalog = McpResourceRegistry(tmp_path / "resources")
    monkeypatch.setattr(gateway.resources, "registry", catalog)
    monkeypatch.setattr(gateway.resources, "context", catalog.context)
    with isolated_installed_skill_gateway(tmp_path), gateway.resources.resource_context("external:avatar-guide"):
        query = gateway.external_knowledge.query
        result = query({"userIntent": "FX 胸部穿模", "selection": {"query": "fx_animation"}})
        assert result["contextId"]
        after = query({"contextId": result["contextId"]}, receipt={"result": {"avatarPath": "Avatar/大胸"}},
                      tool_name="vrcforge_scan_blendshapes", observation_arguments={"reference": "fx_animation"})
        for row in (result, after):
            assert not {"topics", "mechanismWarnings", "text"} & row.keys()
            assert "matchAvatarWriteDefaults" not in str(row)
