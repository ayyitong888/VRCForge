from __future__ import annotations
from tests.app_turn_fixture import bind_manual_compaction
from backend.compaction import native as native_compaction

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from backend.agent import retry as agent_retry
from backend.host import composition as dashboard
from backend.host.gateway import AgentGateway
from agent_task_loop import TASK_LOOP_SCHEMA
from context_compaction import compact_context
from backend.agent.contracts import PlannerTurnMetadata
from backend.agent.planner import RuntimePlannerService
from tests.test_native_context_guard import _Catalog, _Desktop, _NativeModel, _Turn


def test_compaction_at_85_keeps_pending_approval_and_manual_compaction_available(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    project = tmp_path / "project"
    project.mkdir()

    class Compactor:
        def compact(self, history, metadata):
            def summarize(prompt):
                rows = json.loads(prompt.split("\nREDACTED_ENTRIES=", 1)[1])
                sources = json.loads(prompt.split("\nTASK_INPUTS=", 1)[1].split("\nPRIOR_HANDOFF=", 1)[0])
                return {
                    "nodes": {
                        "goal": {"kind": "goal", "text": "Finish task", "evidence": [{"type": "message", "id": sources[0]["id"]}]},
                        "task-1": {"kind": "task", "status": "pending", "text": "Detail", "evidence": [rows[-1]["sourceRef"]]},
                    },
                    "edges": [["task-1", "belongs_to", "goal"]],
                }

            metadata["_recordUsage"]("fixture", {"exact": True, "inputTokens": 12, "outputTokens": 8})
            return compact_context(
                history,
                summarizer=summarize,
                handoff=True,
                has_todo=metadata["hasTodo"],
                input_mode="native",
                prior_handoff=metadata["_priorHandoff"],
                recovery_history=metadata["_recoveryHistory"],
                handoff_archive_indices=metadata["_handoffArchiveIndices"],
                task_inputs=metadata["_handoffTaskInputs"],
            )

    planner = RuntimePlannerService(
        catalog=_Catalog(),
        desktop=_Desktop(),
        model=_NativeModel(),
        compactor=Compactor(),
        turn=_Turn(PlannerTurnMetadata(verified_context_limit=12000, native_binding="fixture", provider="openai", model="requested")),
        global_instructions=lambda: "",
    )
    gateway.bind_runtime_planner(planner)
    bind_manual_compaction(monkeypatch, dashboard.turn_routes.manual_compaction, gateway)
    monkeypatch.setattr(dashboard, "AGENT_GATEWAY", gateway)
    monkeypatch.setattr(dashboard.APPROVAL_DECISIONS, "transactions", gateway.approval_transactions)
    monkeypatch.setattr(dashboard.APPROVAL_DECISIONS, "continuations", gateway.continuations)
    monkeypatch.setattr(dashboard.APPROVAL_DECISIONS, "goals", gateway.goal)
    monkeypatch.setattr(dashboard.APPROVAL_DECISIONS, "runs", gateway.runtime_runs)
    monkeypatch.setattr(native_compaction, "fit_handoff_post_context", lambda summary, blocks, fit_limit, _m: (summary, blocks, fit_limit + 1))

    session_id = "sess-ro-lock"
    gateway.approval_transactions.register_write_handler("vrcforge_test_ro_write", "Write", "high", lambda _a: {"status": "done"})
    created = gateway.approval_transactions.create_apply_request(
        {
            "target_tool": "vrcforge_test_ro_write",
            "arguments": {"projectRoot": str(project)},
        },
        task_context={
            "schema": TASK_LOOP_SCHEMA,
            "objective": "Write",
            "sessionId": session_id,
            "turnId": "t-0",
            "clientTurnId": "ct-0",
            "projectRoot": str(project),
            "requestedTool": "vrcforge_test_ro_write",
            "requestedArguments": {"projectRoot": str(project)},
            "requestedKind": "write",
        },
    )
    approval_id = created["approval"]["id"]

    with planner.turn_scope.bind({}):
        binding = planner.turn_scope.native_conversation_binding(str(project))
    state = gateway.runtime_sessions
    for idx, msg in enumerate(("Start goal", "Old context", "Recent reply")):
        state.begin_native_turn(session_id, binding=binding, turn_id=f"t-{idx}", message=msg)
        state.append_native_assistant(session_id, binding=binding, message={"role": "assistant", "content": ("Overflow " * 900) if idx == 1 else f"ok-{idx}"})

    client = TestClient(dashboard.app)
    res = client.post("/api/app/agent/compact", json={
        "sessionId": session_id,
        "projectRoot": str(project),
        "provider": "openai",
        "model": "requested",
        "trigger": "manual",
        "phase": "standalone",
        "requireNative": True,
    })
    assert res.status_code == 200, res.text
    assert res.json()["pressure"] is True and "sessionReadOnly" not in res.json()
    assert res.json()["afterTokens"] == 10_200 and res.json()["blocked"] is False

    approvals = gateway.approval_transactions.list_approvals()
    pending = next(item for item in approvals if item["id"] == approval_id)
    assert pending["status"] == "pending"
    approval = client.post(f"/api/app/agent/approvals/{approval_id}/approve", json={
        "expected_project_root": str(project), "global_only": False,
    })
    assert approval.status_code == 200 and approval.json()["ok"], approval.text
    with planner.turn_scope.bind({}):
        manual = planner.native_compaction.compact_session(
            session_id, str(project), trigger="manual", phase="standalone",
            binding=gateway.turns._scoped_history_binding(session_id, str(project)),
            state=gateway.runtime_sessions, progress=gateway.progress, projection=planner.projection,
            global_instructions=planner._global_instructions, record_provider_usage=lambda _usage: None,
        )
    assert manual["ok"] is True and manual["pressure"] is True
    session_read = client.get(f"/api/app/agent/session/{session_id}")
    assert session_read.status_code == 200 and "sessionReadOnly" not in session_read.json()["session"]


def _bind_test_planner(gateway: AgentGateway, *, native_binding: str = "", verified_context_limit: int = 12000) -> RuntimePlannerService:
    planner = RuntimePlannerService(
        catalog=_Catalog(),
        desktop=_Desktop(),
        model=_NativeModel(),
        turn=_Turn(PlannerTurnMetadata(
            verified_context_limit=verified_context_limit,
            native_binding=native_binding,
            provider="openai" if native_binding else "",
            model="requested" if native_binding else "",
        )),
        global_instructions=lambda: "",
    )
    gateway.bind_runtime_planner(planner)
    return planner


def test_unread_pagination_reminds_once_and_stays_in_tool_state_on_direct_reply(tmp_path: Path) -> None:
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    _bind_test_planner(gateway)
    gateway.register_tool(
        "vrcforge_test_paged_items",
        "when-to-use: list paged items. when-NOT-to-use: never write.",
        "read/debug",
        lambda params: {
            "ok": True,
            "items": [{"name": "item-1"}, {"name": "item-2"}],
            "offset": 0,
            "returnedItems": 2,
            "hasMore": True,
            "nextCursor": "cursor-p2",
            "remainingPages": 2,
            "nextRequest": {"tool": "vrcforge_test_paged_items", "arguments": {"cursor": "cursor-p2"}},
        },
        write=False,
        effect="read",
    )

    planner_calls: list[list[dict]] = []

    def fake_plan(_msg, _params, _obs, _hist=None, **kwargs):
        loop_state = list(kwargs.get("loop_state") or [])
        planner_calls.append(loop_state)
        if len(planner_calls) == 1:
            return {
                "planner": "llm",
                "summary": "Read page 1.",
                "skillNeeded": True,
                "skillTool": "vrcforge_test_paged_items",
                "skillParams": {"cursor": "cursor-p1"},
                "continueLoop": True,
                "nextStep": "call_skill",
            }
        return {
            "planner": "llm",
            "summary": "Replying now.",
            "reply": "已读取第一页两条记录。",
            "continueLoop": False,
            "nextStep": "done",
        }

    with patch.object(gateway.turns.runtime_planner, "plan_agent_turn", side_effect=fake_plan):
        out = gateway.turns.run_turn({"message": "List items", "session_id": "sess-paged", "clientTurnId": "turn-paged"})

    assert len(planner_calls) == 3
    reminders = [item for item in planner_calls[2] if item.get("tool") == "runtime_pagination_reminder"]
    assert len(reminders) == 1
    assert reminders[0]["outcome"]["cursor"] == "cursor-p2"
    assert reminders[0]["outcome"]["hasMore"] is True
    assert reminders[0]["outcome"]["nextRequest"] == {
        "tool": "vrcforge_test_paged_items", "arguments": {"cursor": "cursor-p2"},
    }
    assert out["plan"]["nextStep"] == "done"
    assert out["plan"]["reply"] == "已读取第一页两条记录。"
    event = next(item for item in out["timeline"] if item["kind"] == "tool_result")
    pagination = event["payload"]["pagination"]
    assert pagination["hasMore"] is True
    assert pagination["remainingPages"] == 2
    assert pagination["returnedItems"] == 2
    assert out["timeline"][-1]["payload"]["summary"] == out["plan"]["reply"]


def test_five_call_batch_with_invalid_second_call_executes_other_four(tmp_path: Path) -> None:
    from tests.test_native_runtime_gateway import call, finish, run, setup_gateway

    calls = [
        call(f"read-{i}", "vrcforge_read_text_file", {"path": f"{i}.txt"})["tool_calls"][0]
        for i in range(5)
    ]
    # The dispatcher accepts either envelope key, but must still reject a non-string path.
    calls[1]["function"]["arguments"] = json.dumps(
        {"tool": "vrcforge_read_text_file", "parameters": {"path": ["bad.txt"]}}
    )
    gateway, model, invoked = setup_gateway(
        tmp_path,
        [{"role": "assistant", "content": None, "tool_calls": calls}, finish],
    )
    gateway._tools["vrcforge_read_text_file"].category = "read/debug"
    result = run(gateway, tmp_path)

    assert sorted(item["path"] for item in invoked) == ["0.txt", "2.txt", "3.txt", "4.txt"]
    assert result["plan"]["nextStep"] == "done"
    invalid_steps = [s for s in result["steps"] if s["status"] == "not_executed"]
    ok_steps = [s for s in result["steps"] if s.get("status") in {"ok", "done", "executed"}]
    assert len(invalid_steps) == 1
    assert len(ok_steps) == 4
    receipts = {
        msg["tool_call_id"]: json.loads(msg["content"])
        for msg in model.requests[-1]["messages"]
        if msg["role"] == "tool"
    }
    obs_2 = receipts["read-1"]["observations"][0]
    assert obs_2.get("status") == "not_executed" or obs_2.get("admissionError")
    for idx in (0, 2, 3, 4):
        assert receipts[f"read-{idx}"]["observations"][0]["outcome"]["status"] == "ok"


def test_todo_marked_completed_without_digest_or_completion_checks(tmp_path: Path) -> None:
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    created = gateway.progress_writes.create({"title": "Check shader", "status": "in_progress", "sessionId": "sess-todo"})
    assert created["progress"]["status"] == "in_progress"
    updated = gateway.progress_writes.update(created["progress"]["progressId"], {"status": "completed", "sessionId": "sess-todo"})
    assert updated["progress"]["status"] == "completed"


def test_polling_import_20_times_not_flagged_as_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_general_no_progress import ToolLoopProgress

    progress = ToolLoopProgress()
    for _ in range(20):
        assert progress.record(tool="vrcforge_test_import_poll", arguments={"jobId": "job-20"}, result={"status": "pending", "progress": 50}, status="pending", polling=True) == ""

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    _bind_test_planner(gateway, verified_context_limit=24000)
    monkeypatch.setattr(agent_retry, "wait_for_provider_retry", lambda *_a, **_kw: True)
    poll_count = 0

    def poll_handler(_params: dict) -> dict:
        nonlocal poll_count
        poll_count += 1
        return {"ok": True, "jobId": "job-20", "status": "pending", "progress": 50}

    gateway.register_tool(
        "vrcforge_test_import_poll",
        "when-to-use: poll pending job. when-NOT-to-use: never mutate.",
        "read/debug",
        poll_handler,
        write=False,
        polling=False,
        effect="read",
    )

    reminders_seen: list[bool] = []
    call_idx = 0

    def fake_plan(_msg, _params, observe, *_args, **_kwargs):
        nonlocal call_idx
        reminders_seen.append(bool(observe.get("toolLoopDetected")))
        call_idx += 1
        if call_idx <= 20:
            return {
                "planner": "llm",
                "summary": "Poll job",
                "skillNeeded": True,
                "skillTool": "vrcforge_test_import_poll",
                "skillParams": {"jobId": "job-20"},
                "continueLoop": True,
                "nextStep": "call_skill",
            }
        return {"planner": "llm", "summary": "Done polling", "reply": "Finished", "continueLoop": False, "nextStep": "done"}

    with patch.object(gateway.turns.runtime_planner, "plan_agent_turn", side_effect=fake_plan):
        out = gateway.turns.run_turn({"message": "Poll job", "session_id": "sess-poll20", "clientTurnId": "turn-poll20"})

    assert poll_count == 20
    assert not any(reminders_seen)
    assert out["plan"]["nextStep"] == "done"


def test_same_read_6_times_reminds_at_3_and_stops_at_6(tmp_path: Path) -> None:
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    _bind_test_planner(gateway)
    gateway.register_tool(
        "vrcforge_test_same_read",
        "when-to-use: test read. when-NOT-to-use: never write.",
        "read/debug",
        lambda _p: {"ok": True, "value": 42},
        write=False,
        effect="read",
    )

    loop_flags: list[bool] = []

    def fake_plan(_msg, _params, observe, *_args, **_kwargs):
        loop_flags.append(bool(observe.get("toolLoopDetected")))
        return {
            "planner": "llm",
            "summary": "Read again",
            "skillNeeded": True,
            "skillTool": "vrcforge_test_same_read",
            "skillParams": {"path": "Assets/A.mat"},
            "continueLoop": True,
            "nextStep": "call_skill",
        }

    with patch.object(gateway.turns.runtime_planner, "plan_agent_turn", side_effect=fake_plan):
        out = gateway.turns.run_turn({"message": "Keep reading", "session_id": "sess-loop6", "clientTurnId": "turn-loop6"})

    assert loop_flags == [False, False, False, True, False, False]
    assert out["plan"]["nextStep"] == "loop_suppressed"
    assert out["plan"]["reason"] == "tool_loop_repeated"
    assert out["plan"]["what"] and out["plan"]["why"] and out["plan"]["next"]


def test_phase1_8_static_symbol_check() -> None:
    repo = Path(__file__).resolve().parent.parent
    assert "snapshotDigest" not in (repo / "agent_progress_evidence.py").read_text(encoding="utf-8")
    banned = ("completion_unverified", "batch_contains_invalid_call", "predecessor_not_successful")
    tracked = subprocess.check_output(["git", "ls-files"], cwd=repo, text=True, encoding="utf-8").splitlines()
    hits: list[str] = []
    for rel in tracked:
        if rel.startswith(("tests/", "docs/")):
            continue
        path = repo / rel
        if path.suffix.lower() not in {".py", ".ts", ".tsx", ".js", ".mjs", ".rs", ".cs", ".json"} or not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for sym in banned:
            if sym in text:
                hits.append(f"{rel}:{sym}")
    assert hits == []
