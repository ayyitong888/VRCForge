from __future__ import annotations

from pathlib import Path
import json

import pytest

from backend.tools.contracts import AgentGatewayError
from backend.host.gateway import AgentGateway
from backend.host import composition


NAMES = {
    "vrcforge_list_directory",
    "vrcforge_read_text_file",
    "vrcforge_find_files",
    "vrcforge_search_text",
}


def _gateway(tmp_path: Path) -> AgentGateway:
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    gateway.external_config.save_config(config)
    for name in NAMES:
        product_tool = composition.AGENT_GATEWAY._tools[name]
        gateway.register_tool(name, product_tool.description, product_tool.category, product_tool.handler, write=False)
    return gateway


def test_external_mcp_exposes_general_read_leaf_and_binds_server_root(tmp_path: Path) -> None:
    gateway = _gateway(tmp_path)
    root = tmp_path / "workspace"
    root.mkdir()
    note = root / "note.txt"
    note.write_text("source evidence", encoding="utf-8")

    listed = {
        item["name"]
        for item in gateway.build_external_mcp_tools("planning", ["project"])
    }
    assert NAMES <= listed
    search_descriptor = next(
        item for item in gateway.build_external_mcp_tools("planning", ["project"])
        if item["name"] == "vrcforge_search_text"
    )
    assert "query" in search_descriptor["inputSchema"]["required"]
    descriptor = next(
        item
        for item in gateway.build_external_mcp_tools("planning", ["project"])
        if item["name"] == "vrcforge_read_text_file"
    )
    assert "projectPath" in descriptor["inputSchema"]["properties"]
    assert "absolute existing source workspace root" in descriptor["inputSchema"]["properties"]["projectPath"]["description"].lower()
    path_description = descriptor["inputSchema"]["properties"]["path"]["description"]
    assert "UTF-8 text or PDF" in path_description and "project-relative path under projectPath" in path_description

    result = gateway.external_tools.call_external_mcp_tool(
        "vrcforge_read_text_file",
        {"projectPath": str(root.resolve()), "path": "note.txt"},
    )
    assert result["status"] == "ok"
    assert result["result"]["text"] == "source evidence"


def test_external_mcp_general_read_rejects_missing_or_forged_scope(tmp_path: Path) -> None:
    gateway = _gateway(tmp_path)
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "note.txt").write_text("evidence", encoding="utf-8")

    with pytest.raises(AgentGatewayError, match="absolute projectPath"):
        gateway.external_tools.call_external_mcp_tool("vrcforge_read_text_file", {"path": "note.txt"})

    with pytest.raises(AgentGatewayError, match="relative path") as rejected:
        gateway.external_tools.call_external_mcp_tool("vrcforge_read_text_file", {
            "projectPath": str(root), "path": str(root / "note.txt"),
        })
    result = rejected.value.external_error
    assert result["toolRoutingStarted"] is result["mutationStarted"] is result["committed"] is False

    forged = gateway.external_tools.call_external_mcp_tool(
        "vrcforge_read_text_file",
        {"projectPath": str(root.resolve()), "path": "note.txt", "_generalAllowedRoots": [str(tmp_path)]},
    )
    assert forged["status"] == "failed"
    assert forged["errorCode"] == "external_tool_arguments_invalid"
    assert forged["errorDetails"]["toolRoutingStarted"] is False
    assert "evidence" not in str(forged.get("result", {}))

    escaped = gateway.external_tools.call_external_mcp_tool(
        "vrcforge_read_text_file",
        {"projectPath": str(root.resolve()), "path": "../outside.txt"},
    )
    assert escaped["status"] == "failed"


def test_external_mcp_cannot_borrow_runtime_full_permission_scope(tmp_path: Path) -> None:
    gateway = _gateway(tmp_path)
    config = gateway.external_config.ensure_config()
    config.execution_mode = "roslyn_full_auto"
    gateway.external_config.save_config(config)
    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("private", encoding="utf-8")

    result = gateway.external_tools.call_external_mcp_tool(
        "vrcforge_read_text_file",
        {"projectPath": str(root.resolve()), "path": "../outside.txt"},
    )
    assert result["status"] == "failed"
    assert "private" not in str(result)


def test_external_mcp_dispatches_each_general_read_handler(tmp_path: Path) -> None:
    gateway = _gateway(tmp_path)
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "note.txt").write_text("needle", encoding="utf-8")
    args = {"projectPath": str(root.resolve())}

    listed = gateway.external_tools.call_external_mcp_tool(
        "vrcforge_list_directory", {**args, "path": "."}
    )
    found = gateway.external_tools.call_external_mcp_tool(
        "vrcforge_find_files", {**args, "path": ".", "pattern": "*.txt"}
    )
    searched = gateway.external_tools.call_external_mcp_tool(
        "vrcforge_search_text", {**args, "path": ".", "query": "needle"}
    )
    assert listed["status"] == found["status"] == searched["status"] == "ok"
    assert listed["result"]["entries"][0]["name"] == "note.txt"
    assert found["result"]["files"][0]["name"] == "note.txt"
    assert searched["result"]["matches"][0]["text"] == "needle"


def test_external_file_continuation_is_executable_without_rebuilding_paths(tmp_path):
    gateway = _gateway(tmp_path)
    root = tmp_path / "source workspace"
    folder = root / ("nested_" + "a" * 80) / ("nested_" + "b" * 80)
    folder.mkdir(parents=True)
    target = folder / "read fixture.txt"
    original = "source path C:/Local/Avatar/Materials/Face.mat\nvalue=opaque-token-fixture\n" * 4
    target.write_text(original, encoding="utf-8", newline="")
    args = {"projectPath": str(root.resolve()), "path": str(target.relative_to(root)),
            "maxBytes": 64, "pageChars": 80}
    parts = []
    for _ in range(30):
        result = gateway.external_tools.call_external_mcp_tool("vrcforge_read_text_file", args)
        body = result["result"]
        assert result["status"] == ("truncated" if body["hasMore"] else "ok")
        parts.append(body["text"])
        if not body["hasMore"]:
            break
        args = body["nextRequest"]["arguments"]
        assert args["projectPath"] == str(root.resolve())
        assert args["path"] == str(target.relative_to(root))
    else:
        raise AssertionError("Original-source pagination did not complete")
    assert "".join(parts) == original
    assert target.read_text(encoding="utf-8") == original


def test_local_gateway_audit_preserves_arguments_and_values(tmp_path):
    gateway = _gateway(tmp_path)
    original = {"projectPath": str(tmp_path.resolve()), "path": "Assets/" + "nested/" * 30 + "read.txt",
                "token": "local-fixture-value", "items": [{"field": "unchanged"}]}
    gateway.audit.append({"event": "local-original-values", "arguments": original})
    row = json.loads(gateway.audit.path.read_text(encoding="utf-8").splitlines()[-1])
    assert row["arguments"] == original


@pytest.mark.parametrize("state", ["partial", "pending"])
def test_external_read_keeps_observed_progress_and_followup(tmp_path, state):
    gateway = _gateway(tmp_path)
    tool = "vrcforge_read_text_file"
    continuation = {"tool": tool, "arguments": {"path": "one.txt", "startLine": 2}}
    gateway.register_tool(tool, "Read next page", "read/debug", lambda _: {
        "ok": True, "operationStatus": state, "readbackState": state,
        "completionKnown": False, "nextAction": continuation, "nextRequest": continuation,
    }, write=False)
    reply = gateway.external_tools.call_external_mcp_tool(tool, {"projectPath": str(tmp_path), "path": "one.txt"})
    assert reply["status"] == ("truncated" if state == "partial" else "ok")
    assert "readbackState" not in reply
    assert reply["result"]["operationStatus"] == state and reply["result"]["completionKnown"] is False
    assert reply["nextAction"] == reply["nextRequest"] == continuation


def test_external_mcp_search_text_preserves_regex_queries_and_context_across_pagination(tmp_path: Path) -> None:
    gateway = _gateway(tmp_path)
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "Sample.cs").write_text(
        "using UnityEngine;\n// HitA_1\nvar x = 1;\n// HitB_2\nreturn;\n",
        encoding="utf-8",
    )
    first = gateway.external_tools.call_external_mcp_tool(
        "vrcforge_search_text",
        {
            "projectPath": str(root.resolve()),
            "path": ".",
            "query": r"HitA_\d+",
            "queries": [r"HitB_\d+"],
            "regex": True,
            "contextLines": 1,
            "maxCount": 1,
        },
    )
    assert first["status"] == "truncated"
    first_match = first["result"]["matches"][0]
    assert first_match["line"] == 2
    assert first_match["before"] == [{"line": 1, "text": "using UnityEngine;"}]
    assert first_match["after"] == [{"line": 3, "text": "var x = 1;"}]

    next_args = first["result"]["nextRequest"]["arguments"]
    assert next_args["regex"] is True
    assert next_args["queries"] == [r"HitB_\d+"]
    assert next_args["contextLines"] == 1
    second = gateway.external_tools.call_external_mcp_tool("vrcforge_search_text", next_args)
    assert second["status"] == "ok"
    assert second["result"]["matches"][0]["line"] == 4
