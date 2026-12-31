from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event

from dashboard_api_models import AgentApprovalScopeRequest

import asyncio
from pathlib import Path
from typing import Any

import pytest

from backend.application.approvals import public_approval_http_payload
from backend.host import composition
from backend.host.gateway import AgentGateway
from approved_unity_execution import current_approved_unity_execution


def _create_project(root: Path) -> Path:
    project = root / "UnityProject"
    (project / "Assets").mkdir(parents=True)
    (project / "Packages").mkdir()
    (project / "ProjectSettings").mkdir()
    (project / "Assets" / "baseline.txt").write_text("before", encoding="utf-8")
    (project / "Packages" / "manifest.json").write_text("{}", encoding="utf-8")
    (project / "ProjectSettings" / "ProjectVersion.txt").write_text(
        "m_EditorVersion: 2022.3.22f1\n",
        encoding="utf-8",
    )
    return project


def _new_gateway(tmp_path: Path, name: str = "gw") -> AgentGateway:
    gateway = AgentGateway(tmp_path / name / "config.json", tmp_path / name / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    gateway.external_config.save_config(config)
    gateway.approval_transactions.checkpoint_prepare_handler = lambda _path: {"ok": True}
    return gateway


def test_internal_and_external_approvals_do_not_expire_after_ten_minutes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    clock = [1_700_000_000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    project = _create_project(tmp_path)
    gateway = _new_gateway(tmp_path, "expiry")
    service = gateway.approval_transactions

    def planned_handler(_arguments: dict[str, Any]) -> dict[str, Any]:
        plan = current_approved_unity_execution()
        assert plan is not None
        for _idx, tool_name, tool_args in plan.remaining_calls:
            claim = plan.claim(tool_name, tool_args, project)
            assert "issuedAtUnixMs" not in claim.execution_context
            assert "expiresAtUnixMs" not in claim.execution_context
            claim.complete()
        return {"status": "done", "executed": True, "readbackVerified": True, "readback": {"name": "Waited"}}

    service.register_write_handler(
        "vrcforge_long_wait_write",
        "Long wait write",
        "high",
        planned_handler,
        external_mcp_capability="long_wait_write_v1",
        pre_write_checkpoint_required=False,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=lambda _args: [("vrc_create_gameobject", {"name": "Waited"})],
    )

    # Internal approval path waiting > 10 minutes between request, approve, and apply.
    req = service.create_apply_request(
        {"target_tool": "vrcforge_long_wait_write", "arguments": {"projectRoot": str(project)}}
    )
    approval_id = req["approval"]["id"]
    clock[0] += 650.0
    approved = service.approve(approval_id)
    assert approved["ok"] is True
    clock[0] += 650.0
    applied = service.apply_approved({"approval_id": approval_id})
    assert applied["status"] == "done"

    # External MCP confirmation path waiting > 10 minutes between propose, review, and execute.
    service.register_write_handler(
        "vrcforge_long_wait_ext",
        "Long wait external write",
        "high",
        lambda _args: {"status": "done", "executed": True, "readbackVerified": True, "readback": {"name": "ExtWaited"}},
        external_mcp_capability="long_wait_ext_v1",
        pre_write_checkpoint_required=False,
    )
    gateway.external_catalog.register_external_mcp_unity_tool("vrcforge_long_wait_ext", "integrations/modular-avatar")
    ext_args = {"projectPath": str(project)}
    proposal = gateway.external_tools.call_external_mcp_tool("vrcforge_long_wait_ext", ext_args)
    confirmation = proposal["confirmation"]
    assert "expiresAt" not in confirmation
    clock[0] += 650.0
    decided = gateway.decide_external_mcp_confirmation(
        confirmation["operationId"],
        "approve",
        expected_project_root=str(project),
        global_only=False,
    )
    assert decided["ok"] is True
    clock[0] += 650.0
    executed = gateway.external_tools.call_external_mcp_tool(
        "vrcforge_long_wait_ext",
        {**ext_args, "confirmation": confirmation},
    )
    assert executed["status"] == "done"


def _three_step_write(tmp_path: Path, *, structured_failure: bool, full_permission: bool = False):
    project = _create_project(tmp_path)
    gateway = _new_gateway(tmp_path, "resume")
    service = gateway.approval_transactions
    executed_steps: list[str] = []
    fail_second_step = [True]
    observation = {"action": "follow_instruction", "instruction": "Inspect the affected window."}

    def multi_handler(_arguments: dict[str, Any]) -> dict[str, Any]:
        plan = current_approved_unity_execution()
        assert plan is not None
        for idx, tool_name, tool_args in plan.remaining_calls:
            claim = plan.claim(tool_name, tool_args, project)
            executed_steps.append(f"{idx}:{tool_args['name']}")
            if idx == 1 and fail_second_step[0]:
                claim.uncertain()
                if not structured_failure:
                    raise RuntimeError("step 2 simulated failure")
                return {"ok": False, "error": "step 2 simulated failure", "next": observation}
            claim.complete()
        return {
            "status": "done",
            "stepsCompleted": len(executed_steps),
            "readbackVerified": True,
            "readback": {"steps": list(executed_steps)},
        }

    service.register_write_handler(
        "vrcforge_three_step_write",
        "Three-step Core write",
        "high",
        multi_handler,
        pre_write_checkpoint_required=True,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=lambda _args: [
            ("vrc_create_gameobject", {"name": "step_one"}),
            ("vrc_create_gameobject", {"name": "step_two"}),
            ("vrc_create_gameobject", {"name": "step_three"}),
        ],
    )

    if full_permission:
        service.update_permission_state("roslyn_full_auto", acknowledge_roslyn_risk=True)
    req = service.create_apply_request(
        {"target_tool": "vrcforge_three_step_write", "arguments": {"projectRoot": str(project)}}
    )
    return gateway, project, req, executed_steps, fail_second_step, observation


@pytest.mark.parametrize("structured_failure", [False, True])
def test_multi_step_failure_stops_partial_and_resumes_remaining_steps_without_repeating_step_one(
    tmp_path: Path,
    structured_failure: bool,
) -> None:
    gateway, _, req, executed_steps, fail_second_step, observation = _three_step_write(
        tmp_path, structured_failure=structured_failure,
    )
    service = gateway.approval_transactions
    approval_id = req["approval"]["id"]
    assert service.approve(approval_id)["ok"] is True

    first = service.apply_approved({"approval_id": approval_id})
    assert first["status"] == "partial"
    assert first["resumable"] is True
    assert first["completedCount"] == 1
    if structured_failure:
        assert first["next"] == first["outcome"]["next"] == observation
    assert first["totalCount"] == 3
    assert first["approval"]["status"] == "partial"
    assert executed_steps == ["0:step_one", "1:step_two"]

    fail_second_step[0] = False
    reapprove = service.approve(approval_id)
    assert reapprove["ok"] is True
    assert reapprove["resumable"] is True

    resumed = service.apply_approved({"approval_id": approval_id})
    assert resumed["status"] == "done"
    assert resumed["approval"]["status"] == "applied"
    assert executed_steps == ["0:step_one", "1:step_two", "1:step_two", "2:step_three"]
    assert executed_steps.count("0:step_one") == 1


@pytest.mark.parametrize(("mode", "queued"), [
    ("approval", False), ("auto", False), ("approval", True), ("roslyn_full_auto", True),
])
def test_mode_switch_preserves_partial_progress_but_not_queued_authority(tmp_path, mode, queued):
    gateway, project, first, steps, fail_second, _ = _three_step_write(
        tmp_path, structured_failure=True, full_permission=True,
    )
    service = gateway.approval_transactions
    assert first["autoApproved"] and first["status"] == "partial"
    approval_id = first["approval"]["id"]
    checkpoint = first["approval"]["checkpoint"]
    fail_second[0] = False
    if queued:
        yielded = Event()
        assert service.try_acquire_background_project_read("reader", str(project), yielded)
        with ThreadPoolExecutor(1) as pool:
            try:
                waiting = pool.submit(service.apply_approved, {"approval_id": approval_id})
                assert yielded.wait(3)
                service.update_permission_state("approval")
                if mode == "roslyn_full_auto":
                    service.update_permission_state(mode, acknowledge_roslyn_risk=True)
                stopped = waiting.result(timeout=2)
                assert stopped["status"] == "not_executed" and stopped["reason"] == "permission_changed"
            finally:
                service.release_background_project_read("reader", str(project))
    else:
        service.update_permission_state(mode)
    pending, = service.list_approvals()
    assert pending["status"] == "partial" and pending["planProgress"]["nextStepIndex"] == 1
    assert pending["checkpoint"]["id"] == checkpoint["id"]
    assert steps == ["0:step_one", "1:step_two"]
    resumed = service.apply_approved({"approval_id": approval_id})
    if mode != "roslyn_full_auto":
        assert resumed["status"] == "awaiting_approval"
        assert steps == ["0:step_one", "1:step_two"]
        decisions = replace(
            composition.APPROVAL_DECISIONS, transactions=service, goals=gateway.goal,
            desktop=gateway.desktop, shell=gateway.shell, continuations=gateway.continuations,
        )
        scope = AgentApprovalScopeRequest(expectedProjectRoot=str(project), globalOnly=False)
        resumed = asyncio.run(decisions.approve(approval_id, scope))["execution"]
    assert resumed["status"] == "done"
    final, = service.list_approvals()
    assert final["status"] == "applied" and final["permissionMode"] == mode
    assert final["checkpoint"]["id"] == checkpoint["id"]
    assert Path(checkpoint["archivePath"]).is_file()
    assert steps == ["0:step_one", "1:step_two", "1:step_two", "2:step_three"]


def test_double_approve_and_double_apply_execute_once_and_return_cached_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = _create_project(tmp_path)
    gateway = _new_gateway(tmp_path, "idempotent")
    service = gateway.approval_transactions
    handler_runs = 0
    resume_runs = 0

    def single_handler(_arguments: dict[str, Any]) -> dict[str, Any]:
        nonlocal handler_runs
        handler_runs += 1
        plan = current_approved_unity_execution()
        assert plan is not None
        claim = plan.claim("vrc_set_property", {"name": "Once"}, project)
        claim.complete()
        return {"status": "done", "run": handler_runs, "readbackVerified": True, "readback": {"name": "Once"}}

    service.register_write_handler(
        "vrcforge_single_write",
        "Idempotent single write",
        "high",
        single_handler,
        pre_write_checkpoint_required=False,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=lambda _args: [("vrc_set_property", {"name": "Once"})],
    )

    decisions = replace(
        composition.APPROVAL_DECISIONS, transactions=gateway.approval_transactions,
        goals=gateway.goal, desktop=gateway.desktop, shell=gateway.shell, continuations=gateway.continuations,
    )
    monkeypatch.setattr(gateway.desktop, "dismiss_unity_desktop_confirmation", lambda _aid: None)

    def fake_resume(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        nonlocal resume_runs
        resume_runs += 1
        return {"resumed": resume_runs}

    monkeypatch.setattr(gateway.continuations, "resume_runtime_task_after_approval", fake_resume)

    req = service.create_apply_request(
        {"target_tool": "vrcforge_single_write", "arguments": {"projectRoot": str(project)}}
    )
    approval_id = req["approval"]["id"]

    scope = AgentApprovalScopeRequest(
        expectedProjectRoot=str(project),
        globalOnly=False,
    )
    first_route = asyncio.run(decisions.approve(approval_id, scope))
    second_route = asyncio.run(decisions.approve(approval_id, scope))
    assert handler_runs == 1
    assert resume_runs == 1
    assert first_route["execution"]["status"] == "done"
    assert second_route["ok"] is True
    assert second_route["execution"] == first_route["execution"]

    # Direct service double-apply and double-approve also return the cached receipt cleanly.
    reapprove = service.approve(approval_id)
    assert reapprove["ok"] is True
    assert reapprove["alreadyApplied"] is True
    assert public_approval_http_payload(reapprove)["execution"] == first_route["execution"]
    reapply = service.apply_approved({"approval_id": approval_id})
    assert reapply == reapprove["execution"]
    assert handler_runs == 1


def test_cjk_floats_and_nested_arrays_pass_without_hash_or_expiry_fields(
    tmp_path: Path,
) -> None:
    project = _create_project(tmp_path)
    gateway = _new_gateway(tmp_path, "payloads")
    service = gateway.approval_transactions
    seen_contexts: list[dict[str, Any]] = []
    payload = {
        "name": "衣装テスト_中文",
        "weights": [0.125, -0.0, 1.5],
        "nested": [[1, 2.5], ["髪", {"k": [0.5, True]}]],
    }

    def complex_handler(_arguments: dict[str, Any]) -> dict[str, Any]:
        plan = current_approved_unity_execution()
        assert plan is not None
        claim = plan.claim("vrc_set_property", payload, project)
        seen_contexts.append(dict(claim.execution_context))
        claim.complete()
        return {"status": "done", "payload": payload, "readbackVerified": True, "readback": payload}

    service.register_write_handler(
        "vrcforge_complex_payload_write",
        "Complex JSON write",
        "high",
        complex_handler,
        pre_write_checkpoint_required=False,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=lambda _args: [("vrc_set_property", payload)],
    )

    req = service.create_apply_request(
        {"target_tool": "vrcforge_complex_payload_write", "arguments": {"projectRoot": str(project)}}
    )
    approval = req["approval"]
    plan_doc = approval["approvedUnityExecutionPlan"]
    assert "planDigest" not in plan_doc
    assert "sealSha256" not in plan_doc
    assert "argumentsSha256" not in plan_doc["calls"][0]

    assert service.approve(approval["id"])["ok"] is True
    applied = service.apply_approved({"approval_id": approval["id"]})
    assert applied["status"] == "done"
    assert len(seen_contexts) == 1
    ctx = seen_contexts[0]
    for banned in ("argumentsSha256", "planDigest", "sealSha256", "issuedAtUnixMs", "expiresAtUnixMs"):
        assert banned not in ctx
