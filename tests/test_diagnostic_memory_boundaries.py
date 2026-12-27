"""History stays readable, but cannot become current evidence on its own."""
import json
import threading
from types import SimpleNamespace

import pytest

from agent_native_history_store import NativeHistoryStore
from agent_runtime_session_state import (
    AgentRuntimeSessionState, AgentRuntimeSessionStatePorts, NATIVE_RUNTIME_CONTEXT_PREFIX, native_runtime_observation,
)
from backend.context.instructions import project_provider_history
from backend.context.knowledge import KnowledgeContext, SkillSelection
from backend.reflection import scheduler
from diagnostic_dreaming import method_cases
from memory_consolidation import MemoryConsolidationService
from memory_consolidation_sources import project_scope_key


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


def test_method_commit_cannot_promote_ineligible_prepared_sources(tmp_path, monkeypatch):
    service = MemoryConsolidationService(tmp_path)
    monkeypatch.setattr(service, "diagnostic_dreaming_enabled", lambda config=None: True)
    root = str(tmp_path)
    scope = project_scope_key(root)
    rows = [_case("first"), _case("second")]
    for row in rows:
        service.accepted_store.upsert_diagnostic_experience(root, {**row, "scopeKey": scope})
    prepared = service.prepare_diagnostic_dreaming(root)
    assert prepared["prepared"]
    # A plan already queued when the eligibility policy changed can still have
    # a current revision. Commit must validate the actual source observations.
    original = service.accepted_store.list_diagnostic_records
    def records(*args, **kwargs):
        first, second = original(*args, **kwargs)
        return [first, {**second, "resolution": "unresolved"}]
    monkeypatch.setattr(service.accepted_store, "list_diagnostic_records", records)
    result = service.commit_dreaming(prepared, {"reviewed": True, "methods": [
        {"cases": ["case1", "case2"], "condition": "interpolation",
         "check": "Inspect the midpoint", "distinguishingObservation": "Compare both endpoints"}]})
    assert result["methodCount"] == 0 and result["reason"] == "source_changed"
    assert not original(root, kind="diagnostic_method")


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
