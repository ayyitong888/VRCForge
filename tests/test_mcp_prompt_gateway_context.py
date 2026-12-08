"""Gateway/Prompt adapter regressions; identities here are fixtures, not live Unity proof."""
import pytest

from backend.host.gateway import AgentGateway
from execution_target import reported_prompt_provenance
from tests.execution_target_fixtures import project_identity
from mcp_prompt_registry import McpPromptError
from backend.external.resources import resource_identity
from backend.external.resource_contract import McpResourceError


def _target(path, *, pid=123):
    root = str(path.resolve())
    project_id = project_identity(root)
    return {"schema": "vrcforge.execution_target.v1", "scope": "project",
            "namespace": f"vrcforge://projects/{project_id}",
            "project": {"root": root, "projectId": project_id},
            "editor": {"unityPid": pid, "processStartTime": "1.0", "coreInstanceId": "core-1"}}


def _gateway(tmp_path, monkeypatch):
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    skill = {"name": "fixture-workflow", "source": "user", "skillType": "package",
             "instructions": "Inspect the exact target before acting.", "allowedTools": []}
    monkeypatch.setattr(type(gateway.skills), "build_skill_registry", lambda *a, **kw: {"skills": [skill]})
    return gateway, skill


def _publish(gateway, target, operation="read-1"):
    result = {"ok": True, "operationId": operation, "executionTarget": target}
    gateway.resources.publish_mcp_tool_result_resource("vrcforge_get_property", {}, result, source_mode="test_fixture")
    return result["resources"]


def test_resource_listing_does_not_replace_verified_identity(tmp_path, monkeypatch):
    gateway, _ = _gateway(tmp_path, monkeypatch)
    with gateway.resources.resource_context("fixture-session"):
        handles = _publish(gateway, _target(tmp_path / "project"))
        gateway.list_mcp_resources()
        current = gateway.resources.read_mcp_resource("vrcforge://session/current/identity")["structuredContent"]
        assert current["uri"] == handles["identityLockUri"]
        assert current["data"]["status"] == "bound"


def test_rejected_arguments_cannot_publish_verified_identity(tmp_path, monkeypatch):
    gateway, _ = _gateway(tmp_path, monkeypatch)
    with gateway.resources.resource_context("fixture-session"):
        result = {"ok": False, "operationId": "rejected", "error": "identity drifted"}
        gateway.resources.publish_mcp_tool_result_resource("vrcforge_get_property", {"executionTarget": _target(tmp_path)},
                                                 result, source_mode="test_fixture")
        assert "identityLockUri" not in result["resources"]
        gateway.list_mcp_resources()
        assert gateway.resources.read_mcp_resource("vrcforge://session/current/identity")["structuredContent"]["data"]["status"] == "unbound"


@pytest.mark.parametrize("failure", [{"status": "failed"}, {"success": False}, {"isError": True}, {"outcome": {"status": "failed"}}])
def test_each_canonical_failure_shape_cannot_bind_identity(tmp_path, monkeypatch, failure):
    gateway, _ = _gateway(tmp_path, monkeypatch)
    response = {"operationId": "failure", "executionTarget": _target(tmp_path), **failure}
    gateway.resources.publish_mcp_tool_result_resource("vrcforge_get_property", {}, response, source_mode="test_fixture")
    assert "identityLockUri" not in response["resources"]


def test_gateway_prompt_requires_current_bound_identity_and_matching_context(tmp_path, monkeypatch):
    gateway, _ = _gateway(tmp_path, monkeypatch)
    with gateway.resources.resource_context("fixture-session"):
        target = _target(tmp_path / "project")
        handles = _publish(gateway, target)
        arguments = {"identityLockUri": handles["identityLockUri"], "sessionContextUri": handles["operationReceiptUri"]}
        assert gateway.prompts.get("fixture-workflow", arguments)["structuredContent"]["context"]["status"] == "ready_for_planning"
        _publish(gateway, _target(tmp_path / "project", pid=456), "read-2")
        with pytest.raises((McpResourceError, McpPromptError)):
            gateway.prompts.get("fixture-workflow", arguments)
        # Historical reads stay available even though a Prompt cannot use the old current lock.
        assert gateway.resources.read_mcp_resource(handles["operationReceiptUri"])["structuredContent"]["data"]["operationId"] == "read-1"


def test_another_session_resource_pair_cannot_self_authorize(tmp_path, monkeypatch):
    gateway, _ = _gateway(tmp_path, monkeypatch)
    _publish(gateway, _target(tmp_path / "current"))
    target = _target(tmp_path / "other")
    identity = resource_identity(target)
    other = gateway.resources.registry.publish(base_uri="vrcforge://session/other/identity", name="Other",
        resource_type="session_identity_lock", identity=identity,
        data={"status": "bound", "exactExecutionTarget": target}, source_mode="test_fixture", refresh_rule="explicit")
    receipt = gateway.resources.registry.publish(base_uri="vrcforge://operation/other/receipt", name="Other receipt",
        resource_type="operation_receipt", identity=identity, data={}, source_mode="test_fixture", refresh_rule="explicit")
    with pytest.raises((McpResourceError, McpPromptError)):
        gateway.prompts.get("fixture-workflow", {"identityLockUri": other["uri"], "sessionContextUri": receipt["uri"]})


def test_bind_tool_result_publishes_its_verified_target(tmp_path, monkeypatch):
    gateway, _ = _gateway(tmp_path, monkeypatch)
    target = _target(tmp_path)
    result = {"ok": True, "operationId": "bind-1", "result": {"status": "bound", "executionTarget": target}}
    gateway.resources.publish_mcp_tool_result_resource("vrcforge_bind_execution_target", {}, result, source_mode="test_fixture")
    assert gateway.resources.read_mcp_resource(result["resources"]["identityLockUri"])["structuredContent"]["data"]["exactExecutionTarget"] == target


def test_support_files_are_lazy_and_tool_attribution_does_not_read_them(tmp_path, monkeypatch):

    gateway, skill = _gateway(tmp_path, monkeypatch)
    skill["supportFiles"] = ["guide.md"]
    calls = []
    text = {"value": "first\r\n中文"}
    def snapshot(_service, *args, support_for=None, **kwargs):
        if support_for == skill["name"]:
            calls.append(support_for)
            return {"skills": [{**skill, "_supportContents": [{"path": "guide.md", "content": text["value"]}]}]}
        return {"skills": [skill]}
    monkeypatch.setattr(type(gateway.skills), "build_skill_registry", snapshot)
    listed = gateway.prompts.list()["prompts"][0]["_meta"]
    assert calls == []
    prompt = gateway.prompts.get("fixture-workflow")
    assert len(calls) == 1
    support = prompt["structuredContent"]["skill"]["supportFiles"][0]
    assert support == {"path": "guide.md", "content": text["value"]}
    assert listed["contentHash"] == prompt["_meta"]["contentHash"]
    text["value"] = "changed"
    assert reported_prompt_provenance(prompt["_meta"])["status"] == "reported"
    assert len(calls) == 1
