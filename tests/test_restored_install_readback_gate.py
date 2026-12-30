import json

import pytest

from agent_runtime_native_turn import NativeRuntimeTurn
from backend.agent.planner import RuntimePlannerService
from backend.agent.todo_gate_hooks import attach_install_history, pre_write_pointer_decision
from backend.compaction.completion_facts import DRIVER_SCAN, FACE_TRACKING_EFFECT, RUNTIME_READ
from backend.host import composition
from tests.app_turn_fixture import bind_tool_blocks
from tests.test_approval_execution_target_reference_preparation import import_gateway
from tests.test_dashboard_server import _TestRuntimePlannerDesktop
from tests.test_native_runtime_gateway import NativeModel, NativeTurn, call, finish, run


OUTFIT = "vrcforge_import_outfit_package"
INSTALL = "vrcforge_install_vpm_package"
PROJECT = r"D:\Unity\Avatar"
SOURCE = r"D:\Booth\Outfit.unitypackage"


def _graph(facts):
    return {"nodes": {"verified-receipt-facts": {"verifiedReceiptFacts": facts}}}


def _outfit(path=SOURCE):
    return {"kind": "path", "target": path, "property": "path", "value": path, "installed": True,
            "source": OUTFIT, "receiptId": "import-1"}


def _ft(status="completed"):
    return {"kind": "completion", "target": "Avatar", "property": "capability:face_tracking",
            "capability": "face_tracking", "status": status, "observedAt": "2026-10-01T01:00:00Z",
            "source": DRIVER_SCAN, "evidenceStage": FACE_TRACKING_EFFECT, "receiptId": "ft-1"}


class _Progress:
    def active_harness_pointer(self, *_args):
        return None

    def scoped_todos(self, *_args):
        return []


class _NativeTurn:
    def __init__(self, facts, messages=()):
        self.graph = _graph(facts)
        self.messages = messages

    def native_handoff_graph(self):
        return self.graph

    def snapshot(self):
        return {"messages": self.messages}


def _observed(tool, args, facts, *, messages=(), status="awaiting_approval"):
    native = _NativeTurn(facts, messages)
    assert pre_write_pointer_decision(_Progress(), native, "session", PROJECT, "write", None,
                                      tool=tool, arguments=args) == (None, None)
    original = {"status": status, "reason": "original", "summary": "Original result."}
    result = {"status": status, "outcome": dict(original)}
    step = {"tool": tool}
    attach_install_history(result, step, _Progress(), native, "session", PROJECT, args)
    outcome = result["outcome"]
    assert result["status"] == outcome["status"] == status
    assert outcome["reason"] == "original"
    return outcome["summary"]


@pytest.mark.parametrize("status", ["awaiting_approval", "failed", "pending", "done"])
def test_import_history_preserves_routed_status(status):
    summary = _observed(OUTFIT, {"packagePath": SOURCE}, [_outfit()], status=status)
    assert summary == f"Original result. Outfit import from {SOURCE} was verified at receipt import-1."


@pytest.mark.parametrize("tool", [INSTALL, "vrcforge_package_install_request"])
def test_ft_history_identifies_only_the_confirmed_avatar(tool):
    summary = _observed(tool, {"avatarPath": "Avatar", "packageId": "com.example.unrelated"}, [_ft()])
    assert summary == "Original result. Face tracking for Avatar was confirmed at receipt ft-1."


@pytest.mark.parametrize(("tool", "arguments", "facts"), [
    (OUTFIT, {"packagePath": SOURCE}, [{**_outfit(), "installed": False}]),
    (OUTFIT, {"packagePath": SOURCE}, [_outfit(r"D:\Elsewhere\Outfit.unitypackage")]),
    (OUTFIT, {"packagePath": SOURCE, "projectPath": r"D:\Other"}, [_outfit()]),
    (OUTFIT, {"packagePath": SOURCE, "avatarPath": "Avatar"}, [_ft()]),
    (INSTALL, {"avatarPath": "Other"}, [_ft()]),
    (INSTALL, {"packageId": "com.example.ft"}, [_ft()]),
    (INSTALL, {"avatarPath": "Avatar"}, [_ft("invalidated")]),
    (INSTALL, {"avatarPath": "Avatar"}, [{**_ft(), "receiptId": ""}]),
])
def test_history_only_reports_matching_verified_receipts(tool, arguments, facts):
    assert _observed(tool, arguments, facts) == "Original result."


def test_legacy_handoff_without_tracking_effect_does_not_announce_a_verified_install():
    old = {**_ft(), "source": RUNTIME_READ}
    old.pop("evidenceStage")
    assert _observed(INSTALL, {"avatarPath": "Avatar"}, [old]) == "Original result."


def test_other_avatar_does_not_load_todos_or_session_history(monkeypatch):
    def unexpected(*_args):
        pytest.fail("Unmatched Avatar requested additional history")

    monkeypatch.setattr(_Progress, "scoped_todos", unexpected)
    monkeypatch.setattr(_NativeTurn, "snapshot", unexpected)
    assert _observed(INSTALL, {"avatarPath": "avatar"}, [_ft()]) == "Original result."


def test_later_target_invalidation_suppresses_restored_ft():
    revoked = {**_ft("invalidated"), "receiptId": "removed", "observedAt": "2026-10-01T02:00:00Z"}
    observation = {"runtimeTool": RUNTIME_READ, "actionId": "removed", "outcome": {"status": "ok"},
                   "handoffReceipt": {"capabilityFacts": [revoked]}}
    message = {"role": "tool", "content": json.dumps({"observations": [observation]})}
    assert _observed(INSTALL, {"avatarPath": "Avatar"}, [_ft()], messages=[message]) == "Original result."


def test_restored_import_reaches_ordinary_approval_and_records_visible_source(import_gateway, monkeypatch):
    gateway, project, arguments, preparations = import_gateway
    source = arguments["packagePath"]
    monkeypatch.setattr(NativeRuntimeTurn, "native_handoff_graph", lambda self: _graph([_outfit(source)]))
    loader = composition.AGENT_GATEWAY._tools["vrcforge_load_internal_tool_block"]
    gateway.register_tool(loader.name, loader.description, loader.category, loader.handler, write=False)
    model_tool = "unity_import_outfit_package"
    model = NativeModel([call("load", "load_internal_tool_block", {
        "block": "project_environment/assets_packages", "tools": [model_tool]}),
        call("reimport", model_tool, arguments), finish])
    monkeypatch.setattr(composition, "AGENT_GATEWAY", gateway)
    gateway.bind_runtime_planner(RuntimePlannerService(catalog=composition.create_runtime_planner_catalog(),
                                 desktop=_TestRuntimePlannerDesktop(gateway), model=model, turn=NativeTurn()))
    bind_tool_blocks(monkeypatch, composition, gateway)
    response = run(gateway, project, projectRoot=str(project), message="Import this outfit again.")
    step, = [step for step in response["steps"] if step["tool"] == OUTFIT]
    assert step["status"] == "awaiting_approval", step
    assert preparations and gateway.approval_transactions.list_approvals()[0]["status"] == "pending"
    history = gateway.turns.runtime_planner.projection.observe_result(step)
    assert history["outcome"]["status"] == "awaiting_approval"
    assert "was verified at receipt import-1" in json.dumps(history)
    external = gateway.external_tools.call_external_mcp_tool(OUTFIT, arguments)
    assert external["status"] == "awaiting_approval"
