"""History stays readable, but cannot become current evidence on its own."""
import json
import threading
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_native_history_store import NativeHistoryStore
from agent_memory_store import AGENT_MEMORY_SCHEMA
from agent_runtime_session_state import (
    AgentRuntimeSessionState, AgentRuntimeSessionStatePorts, NATIVE_RUNTIME_CONTEXT_PREFIX, native_runtime_observation,
)
from backend.context.instructions import project_provider_history
from backend.context.knowledge import KnowledgeContext, SkillSelection
from backend.reflection import scheduler
from automatic_memory_pipeline import AutomaticMemoryPipeline
from diagnostic_dreaming import method_cases
from memory_consolidation import MemoryConsolidationService
from memory_consolidation_sources import MemoryScope, admit_memory_source, project_scope_key


def _case(name, resolution="resolved", *, status="done", **evidence):
    return {
        "memoryId": name, "experienceId": name, "kind": "diagnostic_experience", "originGroup": name,
        "revision": "1", "resolution": resolution, "appliesWhen": "interpolation",
        "usefulCheck": "Inspect the curve", "observation": "The midpoint moved",
        "sourceRefs": [{"sourceId": name, "sourceRevision": "private-revision"}],
        "caseEvidence": {"attempts": [{"status": status, "runStatus": "completed", "observed": {"values": {"value": 1}}}],
                         "feedback": [{"resolution": "pass"}], **evidence},
    }


def test_explicit_lookup_returns_content_without_storage_refs():
    row = _case("sample", resolution="unresolved")
    row["useOutcomes"] = [{"outcome": "unconfirmed", "sourceRef": {"sourceId": "private-source"}}]
    service = KnowledgeContext(lambda: [], historical_records=lambda: [row])
    result = service.resolve(SkillSelection({}), selection={"clueId": "sample"}, expand=True)
    [clue] = result["historicalClues"]
    assert clue["details"]["resolution"] == "unresolved"
    assert clue["details"]["usefulCheck"] == row["usefulCheck"]
    assert clue["useOutcomes"] == [{"outcome": "unconfirmed"}]
    assert "sourceRef" not in json.dumps(result)


def test_resuming_legacy_projection_does_not_reinject_diagnostics_or_old_project_paths():
    metadata = SimpleNamespace(provider="chatgpt", provider_route="", thinking_level="none")
    legacy = {"memoryProjection": "scoped",
              "runtimeContextInformation": "Cross-conversation memory.\n- older [project/receipt-backed project_fact] secret-path",
              "relatedContext": {"sources": [{"name": "guide", "version": "1"}],
                                 "historicalClues": [{"kind": "diagnostic_method", "clueId": "old", "revision": "1",
                                                      "sourceRefs": ["private-revision"], "condition": "old advice"}]}}
    snapshot = native_runtime_observation(NATIVE_RUNTIME_CONTEXT_PREFIX + json.dumps(legacy))
    saved = json.dumps(snapshot)
    wire = json.dumps(project_provider_history(metadata, [snapshot]))
    assert "guide" in wire
    assert not any(item in wire for item in ("private-revision", "old advice", "secret-path"))
    assert json.dumps(snapshot) == saved


def test_method_candidates_require_resolved_observed_cases():
    rows = [_case("ok"), _case("unsolved", "unresolved"), _case("timeout", status="timed_out"),
            _case("failed-run", attempts=[{"status": "done", "runStatus": "failed", "observed": {"values": {"value": 1}}}]),
            _case("pending", status="pending"), _case("incomplete", remaining=["check the result"]),
            _case("failure", attempts=[{"status": "done", "observed": {"failure": True}}]),
            _case("unknown", feedback=[], attempts=[])]
    cases, refs = method_cases(rows)
    assert [ref["experienceId"] for ref in refs.values()] == ["ok"]
    assert len(cases) == 1


def test_diagnostic_records_remain_available_for_explicit_lookup_but_never_enter_memory_index(tmp_path):
    service = MemoryConsolidationService(tmp_path)
    root = str(tmp_path)
    scope = project_scope_key(root)
    rows = [_case("first"), _case("second")]
    for row in rows:
        service.accepted_store._append_jsonl(service.accepted_store.log_path, {
            **row, "schema": AGENT_MEMORY_SCHEMA, "source": "investigation_review",
            "scopeKey": scope, "scope": "project", "projectRoot": root, "text": row["observation"],
            "status": "active", "event": "memory_created",
        })
    assert len(service.accepted_store.list_diagnostic_records(root, kind="diagnostic_experience")) == 2
    assert service.accepted_store.list(project_root=root, default_context_only=True) == []


def test_automatic_pipeline_never_reads_or_writes_diagnostic_records(tmp_path):
    root = str(tmp_path)
    scope = MemoryScope("project", project_scope_key(root), root)
    chat = admit_memory_source({"sourceType": "project_chat", "sourceId": "chat-one", "sourceRevision": "r1",
        "projectRoot": root, "status": "completed", "text": json.dumps([{"role": "user", "text": "Keep this context."}])},
        scope=scope)
    assert chat is not None
    investigation = replace(chat, source_type="investigation_record", source_id="case-one", producer="internal")

    pipeline = AutomaticMemoryPipeline(tmp_path / "automatic.json")
    complete = {"project_chat", "internal", "external"}
    plan = pipeline.prepare(scope, [chat, investigation], complete)
    staged = pipeline.generate(plan, lambda payload: {"summary": payload["input"]["evidence"]}, lambda: True)
    committed = pipeline.commit(staged, [chat, investigation], complete)

    assert committed["changed"] is True
    assert [item["sourceId"] for item in pipeline.read(scope)["sources"]] == ["chat-one"]
    assert "case-one" not in pipeline.path.read_text(encoding="utf-8")


@pytest.mark.parametrize("persist", [False, True])
def test_idle_dreaming_checks_pending_questions_and_unfinished_project_work(tmp_path, persist):
    project = str(tmp_path)
    store = NativeHistoryStore(tmp_path) if persist else None
    state = AgentRuntimeSessionState(AgentRuntimeSessionStatePorts(threading.RLock(), store))
    pending = []
    todos = []
    children = []
    def blocked():
        return scheduler.diagnostic_dreaming_blocker(
            project, runtime_sessions=state, questions=SimpleNamespace(list=lambda **kw: {"questions": pending}),
            progress=SimpleNamespace(list=lambda **kw: {"items": todos}), unfinished_children=lambda root: bool(children))
    assert not blocked()
    pending.append({"status": "pending"})
    assert blocked() == "pending_question"
    pending.clear()
    todos.append({"status": "blocked"})
    assert blocked() == "unfinished_todo"
    todos[0]["status"] = "completed"
    children.append(True)
    assert blocked() == "unfinished_subagent"
    children.clear()
    state.set_pending_obligations("other", [], project_root=project + "/Other", task_id="other")
    state.play_rounds("session", project)
    assert not blocked()
    state.set_pending_obligations("session", [], project_root=project, task_id="waiting")
    if persist:
        state = AgentRuntimeSessionState(AgentRuntimeSessionStatePorts(threading.RLock(), store))
    assert blocked() == "unfinished_task"
    state.set_pending_obligations("session", [], project_root=project)
    assert not blocked()
