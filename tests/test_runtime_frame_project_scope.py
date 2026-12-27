"""Project and session ownership at the real frame publication boundaries."""
from functools import partial

import pytest

from agent_task_loop import TASK_LOOP_SCHEMA
from backend.context.resources import read_native_tool_image_resource
from backend.external.resource_contract import McpResourceError
from native_tool_images import collect_tool_images
from runtime_frame_resources import publish_verified_frames
from test_external_mcp_apply_recovery import _gateway, _prepared, _project, _receipt
from test_runtime_frame_resource_review import fixture


def test_runtime_read_projects_published_frames_into_the_owning_turn(tmp_path):
    gateway = _gateway(tmp_path)
    project = str(_project(tmp_path))
    root, receipt, _, _ = fixture(tmp_path)
    registry = gateway.resources.registry
    tool = "vrcforge_get_runtime_observation"

    def read(_args):
        frames = publish_verified_frames(registry, receipt, root, {})
        return {**receipt, "ok": True, "frames": frames, "sampledFrameCount": len(frames) - 1}

    gateway.register_tool(tool, "Get observation", "runtime/observation", read, write=False)
    reader = partial(read_native_tool_image_resource, gateway.resources)
    with gateway.resources.resource_context("runtime:owner"):
        call = gateway.runtime_skills.execute(tool, {
            "projectPath": project, "jobId": receipt["jobId"], "avatarPath": receipt["avatarPath"],
        }, "owner")
        assert call["status"] == "executed"
        assert registry.project.get() is None
        steps = [{"tool": tool, "status": "executed", "result": call["result"]}]
        parts = collect_tool_images(steps, reader, project)
        assert sum(p["type"] == "image_url" for p in parts) == len(receipt["frames"])
        assert not any(p["type"] == "image_url" for p in collect_tool_images(steps, reader, str(tmp_path / "other")))
    with gateway.resources.resource_context("runtime:other"):
        assert not any(p["type"] == "image_url" for p in collect_tool_images(steps, reader, project))


@pytest.mark.parametrize("external", [False, True])
def test_approved_frame_finalizer_keeps_its_owner_after_the_handler_returns(tmp_path, external):
    gateway = _gateway(tmp_path)
    service = gateway.approval_transactions
    registry = gateway.resources.registry
    project = _project(tmp_path)
    root, receipt, _, _ = fixture(tmp_path)
    owner = "external:owner" if external else "runtime:owner"
    frames = []

    def finalize(_args, _baseline, result):
        frames.extend(publish_verified_frames(registry, receipt, root, {}))
        return result

    tool = "vrcforge_test_observation"
    service.register_write_handler(tool, "Observe", "medium", lambda _: _receipt(),
                                   verification_finalize_handler=finalize, pre_write_checkpoint_required=False)
    if external:
        with gateway.resources.resource_context(owner):
            response = service.execute_prepared_external_mcp_write(_prepared(service, tool, project))
    else:
        request = service.create_apply_request(
            {"target_tool": tool, "arguments": {"projectRoot": str(project)}},
            task_context={"schema": TASK_LOOP_SCHEMA, "objective": "Observe", "sessionId": "owner"},
        )
        approval = request["approval"]["id"]
        service.approve(approval)
        response = service.apply_approved({"approval_id": approval})
    assert response["status"] == "done"
    assert registry.project.get() is None and registry.context.get() is None
    assert len(frames) == len(receipt["frames"])
    for frame in frames:
        registry.validate_reference(frame["resourceUri"], context_id=owner, project_root=project)


def test_direct_publication_uses_the_execution_target_and_rejects_conflicting_owner(tmp_path):
    root, receipt, target, registry = fixture(tmp_path)
    project = tmp_path / "project"
    target["project"] = {"root": str(project)}
    frames = publish_verified_frames(registry, receipt, root, target)
    registry.validate_reference(frames[0]["resourceUri"], project_root=project)
    with registry.project_context(tmp_path / "other"), pytest.raises(McpResourceError, match="one project"):
        publish_verified_frames(registry, receipt, root, target)
