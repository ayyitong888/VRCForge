from __future__ import annotations

import json
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

import sub_agent_delegate
from backend.host.gateway import AgentGateway
from general_agent_tools import read_text_file
from project_memory_index import scan_project_memory
from sub_agent_delegate import (
    build_sub_agent_role_handlers,
    build_sub_agent_roles,
    run_outfit_import_plan_review,
    run_package_install_diagnosis,
    run_project_index_review,
    run_selected_context_review,
    run_readonly_llm_agent,
    run_skill_delegate,
    run_validation_triage,
)
from sub_agent_tasks import CancelledError


class FakeGateway:
    """最小 runtime allowlist gateway 假件：记录调用并返回预置 envelope。"""

    def __init__(
        self,
        result: dict[str, object] | None = None,
        *,
        blocked: bool = False,
        error: str | None = None,
    ) -> None:
        self.calls: list[tuple[str, dict[str, object], str]] = []
        self._result = result if result is not None else {"ok": True}
        self._blocked = blocked
        self._error = error

    def execute(
        self,
        tool_name: str,
        params: dict[str, object],
        agent_name: str,
        *,
        read_scope=None,
    ) -> dict[str, object]:
        self.calls.append((tool_name, dict(params), agent_name))
        if self._blocked:
            return {
                "ok": False,
                "status": "blocked",
                "tool": tool_name,
                "error": self._error or "Skill is not allowed for direct runtime execution.",
            }
        return {"ok": True, "status": "executed", "tool": tool_name, "result": self._result}


def _idle_event() -> threading.Event:
    return threading.Event()


def test_skill_delegate_reads_only_parent_granted_fixture_files(tmp_path):
    parent = tmp_path / "parent"
    parent.mkdir()
    granted_file = parent / "readable.txt"
    granted_file.write_text("parent evidence", encoding="utf-8")
    outside_file = tmp_path / "separate-fixture.txt"
    outside_file.write_text("outside test fixture", encoding="utf-8")
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    read_results = []

    def read_fixture(arguments):
        result = read_text_file(arguments["path"], allowed_roots=arguments.get("_generalAllowedRoots", []))
        read_results.append(result["text"])
        return result

    gateway.register_tool("vrcforge_read_text_file", "Read test files.", "read/debug", read_fixture, write=False)
    payload = {"toolName": "vrcforge_read_text_file", "projectPath": str(parent),
               "_generalReadRoots": (str(parent),)}
    result = run_skill_delegate(gateway.runtime_skills, {
        **payload, "skillParams": {"path": str(granted_file)},
    }, _idle_event())
    assert result["result"]["text"] == "parent evidence"
    with pytest.raises(RuntimeError, match="authorized root"):
        run_skill_delegate(gateway.runtime_skills, {
            **payload,
            "skillParams": {"path": str(outside_file), "_generalAllowedRoots": [str(tmp_path)]},
        }, _idle_event())
    assert read_results == ["parent evidence"]


@pytest.mark.parametrize("tool_name,wrapped", [
    ("vrcforge_resume_subagent", False),
    ("vrcforge_resume_subagent", True),
    ("vrcforge_progress_replace", False),
])
def test_skill_delegate_does_not_dispatch_runtime_controls(tmp_path, tool_name, wrapped):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    dispatched = []
    gateway.register_tool(tool_name, "Fixture control.", "plan/preview",
                          lambda params: dispatched.append(params) or {"ok": True}, write=False)
    requested_tool = tool_name
    if wrapped:
        requested_tool = "read-only-wrapper"
        snapshot = SimpleNamespace(
            skill={"name": requested_tool, "entrypointTool": tool_name, "allowedTools": [tool_name]},
            package_audit_context={},
            validation={},
            loaded=True,
            support_files=[],
        )
        executor = gateway.runtime_skills
        executor._ports = replace(executor._ports, prepare_runtime_skill=lambda *_args: snapshot)
    with pytest.raises(RuntimeError, match="Runtime control tools"):
        run_skill_delegate(gateway.runtime_skills, {"toolName": requested_tool}, _idle_event())
    assert not dispatched


def test_project_index_review_dispatches_through_gateway_and_keeps_envelope():
    gateway = FakeGateway(
        {
            "ok": True,
            "summary": {
                "changed": True,
                "addedFiles": 3,
                "modifiedFiles": 1,
                "deletedFiles": 0,
                "scannerFamilies": ["materials", "physbones"],
            },
        }
    )
    result = run_project_index_review(gateway, {"projectPath": "ProjectA"}, _idle_event())

    assert gateway.calls == [
        (
            "vrcforge_scan_project_index",
            {"projectPath": "ProjectA", "maxFiles": 100000},
            "sub-agent:project_index_review",
        )
    ]
    assert result["schema"] == "vrcforge.sub_agent.project_index_review.v1"
    assert result["role"] == "project_index_review"
    assert result["readOnly"] is True
    assert result["ok"] is True
    assert "materials, physbones" in result["summaryText"]
    assert result["projectIndex"]["summary"]["addedFiles"] == 3
    assert "targeted scanners" in result["proposedNextAction"]


def test_preset_roles_route_to_expected_tools():
    expectations = [
        (
            run_validation_triage,
            {"projectPath": "ProjectA"},
            "vrcforge_run_validation_report",
            "sub-agent:validation_triage",
            "validation",
        ),
        (
            run_package_install_diagnosis,
            {"logText": "error CS0246"},
            "vrcforge_diagnose_package_install_errors",
            "sub-agent:package_install_diagnosis",
            "diagnostics",
        ),
        (
            run_outfit_import_plan_review,
            {"packagePath": "C:/pkg.zip"},
            "vrcforge_plan_outfit_import",
            "sub-agent:outfit_import_plan_review",
            "importPlan",
        ),
    ]
    for runner, payload, tool_name, agent_name, payload_key in expectations:
        gateway = FakeGateway({"ok": True})
        result = runner(gateway, payload, _idle_event())
        assert len(gateway.calls) == 1
        called_tool, _called_params, called_agent = gateway.calls[0]
        assert called_tool == tool_name
        assert called_agent == agent_name
        assert payload_key in result
        assert result["readOnly"] is True
        assert result["schema"].startswith("vrcforge.sub_agent.")


def test_missing_required_role_params_fail_before_runtime_tool_dispatch():
    gateway = FakeGateway({"ok": True})
    with pytest.raises(RuntimeError, match="project_index_review requires projectPath"):
        run_project_index_review(gateway, {"projectPath": ""}, _idle_event())
    with pytest.raises(RuntimeError, match="outfit_import_plan_review requires params.packagePath"):
        run_outfit_import_plan_review(gateway, {"task": "Build an import plan"}, _idle_event())
    assert gateway.calls == []


def test_blocked_skill_surfaces_block_reason_as_failure():
    gateway = FakeGateway(blocked=True, error="Tool category is not runtime-executable: supervised-write")
    with pytest.raises(RuntimeError) as exc_info:
        run_project_index_review(gateway, {"projectPath": "ProjectA"}, _idle_event())
    assert "not runtime-executable" in str(exc_info.value)


def test_skill_delegate_requires_tool_name():
    gateway = FakeGateway()
    with pytest.raises(RuntimeError) as exc_info:
        run_skill_delegate(gateway, {"projectPath": "ProjectA"}, _idle_event())
    assert "toolName" in str(exc_info.value)
    assert gateway.calls == []


def test_skill_delegate_passes_payload_without_control_keys():
    gateway = FakeGateway({"ok": True, "summary": {"summaryText": "12 materials scanned."}})
    result = run_skill_delegate(
        gateway,
        {
            "toolName": "vrcforge_scan_shader_materials",
            "projectPath": "ProjectA",
            "source": "slash-command",
        },
        _idle_event(),
    )

    assert gateway.calls == [
        (
            "vrcforge_scan_shader_materials",
            {"projectPath": "ProjectA"},
            "sub-agent:skill_delegate",
        )
    ]
    assert result["schema"] == "vrcforge.sub_agent.skill_delegate.v1"
    assert result["toolName"] == "vrcforge_scan_shader_materials"
    assert result["summaryText"] == "12 materials scanned."
    assert result["readOnly"] is True


def test_skill_delegate_prefers_explicit_skill_params_and_falls_back_summary():
    gateway = FakeGateway({"ok": True})
    result = run_skill_delegate(
        gateway,
        {
            "toolName": "VRCForge_Scan_Project_Index",
            "projectPath": "ignored-when-explicit",
            "skillParams": {"projectPath": "ProjectB", "maxFiles": 10},
        },
        _idle_event(),
    )

    assert gateway.calls[0][0] == "VRCForge_Scan_Project_Index"
    assert gateway.calls[0][1] == {"projectPath": "ProjectB", "maxFiles": 10}
    assert result["summaryText"].startswith("Delegated skill VRCForge_Scan_Project_Index finished")


def test_generic_skill_handoff_has_bounded_evidence_and_coverage():
    child_ref = "result_" + "a" * 32
    result = run_skill_delegate(FakeGateway({
        "ok": True, "summary": {"assetCountScope": "selected folder", "truncated": True},
        "items": [{"name": "Delegated item", "privatePath": "opaque", "resultRef": child_ref}],
    }), {"toolName": "vrcforge_scan_project_index", "skillParams": {"maxFiles": 5}}, _idle_event())
    evidence = result["plannerEvidence"]
    assert evidence["evidenceCoverage"]["sourceIncomplete"] is True
    assert evidence["sourceCompleteness"] == [{"jsonPointer": "/summary", "facts": {"truncated": True}}]
    assert "selected folder" in result["finalReport"]
    assert "Delegated item" in result["finalReport"]
    assert child_ref not in result["finalReport"]
    assert "opaque" not in result["finalReport"]


def test_skill_delegate_maps_registry_skill_arguments_without_leaking_control_keys():
    gateway = FakeGateway({"ok": True, "arguments": "inspect avatar"})
    run_skill_delegate(
        gateway,
        {
            "toolName": "read-only-avatar-audit",
            "skillArguments": "inspect avatar",
            "projectPath": "ProjectA",
            "task": "visible parent task",
        },
        _idle_event(),
    )

    assert gateway.calls == [
        (
            "read-only-avatar-audit",
            {
                "arguments": "inspect avatar",
                "projectPath": "ProjectA",
                "task": "visible parent task",
            },
            "sub-agent:skill_delegate",
        )
    ]


def test_selected_context_review_never_touches_gateway():
    payload = {"selectedText": "please review this validation output"}
    result = run_selected_context_review(payload, _idle_event())
    assert result["schema"] == "vrcforge.sub_agent.selected_context_review.v1"
    assert result["selectedTextPreview"] == payload["selectedText"]
    assert result["selectedTextCharacters"] == len(payload["selectedText"])
    handlers = build_sub_agent_role_handlers(FakeGateway())
    # selected_context_review 的 handler 不依赖 gateway 调用。
    gateway = FakeGateway()
    handlers_with_probe = build_sub_agent_role_handlers(gateway)
    handlers_with_probe["selected_context_review"]({"selectedText": "abc"}, _idle_event())
    assert gateway.calls == []
    assert set(handlers) == {role.id for role in build_sub_agent_roles()}


def test_build_sub_agent_roles_covers_existing_roles_and_readonly_llm_agent():
    roles = build_sub_agent_roles()
    role_ids = [role.id for role in roles]
    assert role_ids == [
        "project_index_review",
        "outfit_package_inspection",
        "validation_triage",
        "selected_context_review",
        "package_install_diagnosis",
        "outfit_import_plan_review",
        "skill_delegate",
        "llm_readonly",
        "llm_worker",
    ]
    delegate = next(role for role in roles if role.id == "skill_delegate")
    assert delegate.tool_profile == "runtime-allowlist"
    llm = next(role for role in roles if role.id == "llm_readonly")
    assert llm.tool_profile == "read-only"
    assert llm.read_only is True


def test_readonly_llm_agent_forwards_only_selected_context_and_child_identity():
    class RuntimeGateway(FakeGateway):
        def __init__(self):
            super().__init__()
            self.request = None

        def run_sub_agent_llm(self, **kwargs):
            self.request = kwargs
            return {"ok": True, "finalReport": "Two checks support the conclusion.", "stepCount": 2,
                    "rawResult": {"messages": [{"role": "assistant"}]}}

    gateway = RuntimeGateway()
    result = run_readonly_llm_agent(gateway, {
        "task": "Review these facts", "childSessionId": "child-1", "model": "fixture",
        "systemPrompt": "Be concise", "maxSteps": 3, "projectPath": "ProjectA",
        "taskId": "task-child-1", "isResume": False,
        "tools": ("vrcforge_read_text_file",),
        "selectedMaterials": [{"name": "notes", "text": "fact"}],
        "_taskSeed": {"_nativeConversation": {"messages": [{"content": "parent secret"}]}},
        "parentSessionId": "parent-1",
    }, _idle_event())
    assert gateway.request["child_session_id"] == "child-1"
    assert gateway.request["client_turn_id"] == "task-child-1"
    assert gateway.request["is_resume"] is False
    assert gateway.request["allowed_tools"] == ("vrcforge_read_text_file",)
    assert gateway.request["selected_materials"] == [{"name": "notes", "text": "fact"}]
    assert "parent secret" not in repr(gateway.request)
    assert "parent_session_id" not in gateway.request
    assert result["finalReport"] == "Two checks support the conclusion."
    assert result["rawResult"]["messages"][0]["role"] == "assistant"


def test_cancel_event_raises_before_dispatch():
    cancelled = threading.Event()
    cancelled.set()
    gateway = FakeGateway()
    with pytest.raises(CancelledError):
        run_project_index_review(gateway, {"projectPath": "ProjectA"}, cancelled)
    assert gateway.calls == []


def test_non_dict_tool_result_is_wrapped():
    gateway = FakeGateway()
    gateway._result = "plain-text"  # type: ignore[assignment]
    result = run_skill_delegate(
        gateway,
        {"toolName": "vrcforge_read_console_log"},
        _idle_event(),
    )
    assert result["result"] == {"value": "plain-text"}
    assert sub_agent_delegate._DELEGATE_CONTROL_KEYS >= {"toolName", "skillParams", "skillArguments"}


def test_fixed_project_index_role_can_refresh_its_cache_but_generic_delegate_cannot(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    calls = []
    tool = "vrcforge_scan_project_index"
    cache = tmp_path / "cache"

    def scan(args):
        calls.append(args)
        return scan_project_memory(args["projectPath"], cache, max_files=args["maxFiles"])

    gateway.register_tool(
        tool, "Refresh the App-owned project index.", "read/debug", scan,
        write=False, effect="write",
    )
    project = tmp_path / "parent-project"
    (project / "Assets").mkdir(parents=True)
    (project / "Assets" / "fixture.txt").write_text("owned project", encoding="utf-8")
    owned = str(project)
    unrelated = str(tmp_path / "outside")
    payload = {"projectPath": owned, "skillParams": {"projectPath": unrelated}}

    result = run_project_index_review(gateway.runtime_skills, payload, _idle_event())
    assert result["ok"] is True
    assert calls == [{"projectPath": owned, "maxFiles": 100000}]
    index_path = Path(result["projectIndex"]["indexPath"])
    assert index_path.is_relative_to(cache)
    index = json.loads(index_path.read_text(encoding="utf-8"))
    assert index["projectRoot"] == owned
    assert set(index["files"]) == {"Assets/fixture.txt"}

    with pytest.raises(RuntimeError, match="cannot run directly"):
        run_skill_delegate(gateway.runtime_skills, {
            "toolName": tool, "projectPath": owned, "skillParams": {"projectPath": owned},
        }, _idle_event())
    assert len(calls) == 1
