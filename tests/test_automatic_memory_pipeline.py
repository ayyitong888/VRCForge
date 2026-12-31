import json
from dataclasses import replace
import pytest

from automatic_memory_pipeline import AutomaticMemoryPipeline, STORE_SCHEMA
from memory_consolidation import MemoryConsolidationError, RevisionConflictError
from memory_consolidation_sources import MemoryScope, admit_memory_source, project_scope_key
from memory_review_inputs import collect_project_chat_records


def source(project, text="Keep current progress", revision="r1"):
    scope = MemoryScope("project", project_scope_key(str(project)), str(project))
    value = admit_memory_source({"sourceType": "project_chat", "sourceId": "chat-one",
        "sourceRevision": revision, "projectRoot": str(project), "status": "completed",
        "text": json.dumps([{"role": "user", "text": text}]), "observedAt": "2026-11-03"}, scope=scope)
    assert value is not None
    return value


def user_source(text, revision="r1", source_id="chat-one"):
    scope = MemoryScope("user", "user")
    value = admit_memory_source({"sourceType": "user_chat", "sourceId": source_id, "sourceRevision": revision,
        "text": text, "chatId": source_id, "role": "user", "status": "completed", "memoryScope": "user",
        "signalKind": "decision", "observedAt": "2026-11-03"}, scope=scope)
    assert value is not None
    return value


def run(pipeline, sources, callback, *, complete=True):
    scope = sources[0].scope
    types = {sources[0].source_type} if complete else set()
    plan = pipeline.prepare(scope, sources, types)
    staged = pipeline.generate(plan, callback, lambda: True)
    return pipeline.commit(staged, sources, types)


def test_project_extraction_stays_source_owned_through_rebuild_and_deletion(tmp_path):
    item = source(tmp_path)
    other = replace(source(tmp_path, "Unrelated context"), source_id="chat-two")
    pipeline = AutomaticMemoryPipeline(tmp_path / "automatic.json")
    calls = []
    rephrased = False

    def invoke(payload):
        calls.append((payload["phase"], payload["input"].get("sourceId")))
        assert payload["phase"] == "extract"
        if payload["input"]["sourceId"] == "chat-one" and rephrased:
            return {"summary": "Scoped to the original task"}
        return {"summary": payload["input"]["evidence"], "usage": {"input_tokens": 10}}

    run(pipeline, [item, other], invoke)
    assert calls == [("extract", "chat-two"), ("extract", "chat-one")]
    initial = {row["sourceId"]: row for row in pipeline.read(item.scope)["sources"]}
    run(pipeline, [item, other], invoke)
    assert len(calls) == 2

    rephrased = True
    plan = pipeline.prepare(item.scope, [item, other], {"project_chat"}, rebuild_source_ids=["chat-one"])
    assert plan["providerCallCount"] == 1
    staged = pipeline.generate(plan, invoke, lambda: True)
    pipeline.commit(staged, [item, other], {"project_chat"})
    saved = pipeline.read(item.scope)
    rebuilt = {row["sourceId"]: row for row in saved["sources"]}
    assert calls[-1] == ("extract", "chat-one")
    assert saved["summary"] == "" and "sourceIds" not in saved
    assert pipeline.read(item.scope, source_chat_id="chat-one")["sourceSummary"] == {
        "sourceChatId": "chat-one", "summary": "Scoped to the original task",
    }
    assert rebuilt["chat-one"]["sourceRevision"] == initial["chat-one"]["sourceRevision"]
    assert rebuilt["chat-one"]["sourceDigest"] == initial["chat-one"]["sourceDigest"]
    assert rebuilt["chat-two"] == initial["chat-two"]

    rephrased = False
    corrected = source(tmp_path, "Outfit A changes chest only while worn; other outfits restore original", "r2")
    run(pipeline, [corrected], invoke)
    fresh = AutomaticMemoryPipeline(pipeline.path).read(item.scope, source_chat_id="chat-one")
    assert fresh["summary"] == "" and "summary" not in fresh["sources"][0]
    assert "Outfit A" in fresh["sourceSummary"]["summary"]
    assert "Keep current progress" not in fresh["sourceSummary"]["summary"]
    assert "summary" not in json.loads(pipeline.path.read_text(encoding="utf-8"))["scopes"][item.scope.scope_key]
    assert len(fresh["sources"]) == 1
    assert fresh["sources"][0]["sourceRevision"] == "r2"
    unrelated = MemoryScope("project", "project:another", str(tmp_path / "other"))
    assert not pipeline.read(unrelated)["summary"]


def test_legacy_project_snapshot_only_exposes_history_when_an_exact_source_is_requested(tmp_path):
    item = source(tmp_path)
    pipeline = AutomaticMemoryPipeline(tmp_path / "automatic.json")
    old_choice = "The fitted costume must retain the selected flat shape."
    pipeline.path.write_text(json.dumps({"schema": STORE_SCHEMA, "revision": 7, "scopes": {item.scope.scope_key: {
        "summary": old_choice, "sourceIds": [item.source_id], "sources": {
            item.source_id: {**item.reference(), "summary": old_choice},
        },
    }}}), encoding="utf-8")
    before = pipeline.path.read_bytes()

    assert pipeline.read(item.scope) == {"revision": 7, "scopeKey": item.scope.scope_key, "summary": "",
        "sources": [{**item.reference(), "chatId": item.source_id}]}
    assert pipeline.read(item.scope, source_chat_id=item.source_id)["sourceSummary"] == {
        "sourceChatId": item.source_id, "summary": old_choice,
    }
    assert "sourceSummary" not in pipeline.read(item.scope, source_chat_id="other-chat")
    assert pipeline.path.read_bytes() == before


def test_project_investigation_records_do_not_become_automatic_memory(tmp_path):
    item = replace(source(tmp_path), source_type="investigation_record")
    pipeline = AutomaticMemoryPipeline(tmp_path / "automatic.json")
    plan = pipeline.prepare(item.scope, [item], {"internal"})
    assert plan["changed"] is False
    assert plan["changedSources"] == []
    staged = pipeline.generate(plan, lambda _payload: pytest.fail("derived project experience must not be sent for extraction"), lambda: True)
    assert pipeline.commit(staged, [item], {"internal"})["changed"] is False


def test_project_chat_with_investigation_and_complete_tags_commits_without_losing_snapshot(tmp_path):
    first = source(tmp_path, "Keep this earlier project context")
    second = replace(source(tmp_path, "Keep the newly selected progress", "r2"), source_id="chat-two")
    investigation = replace(second, source_type="investigation_record", source_id="investigation-one",
                            producer="internal", source_revision="diag-r1")
    pipeline = AutomaticMemoryPipeline(tmp_path / "automatic.json")
    invoke = lambda payload: {"summary": payload["input"].get("evidence", "selected project context")}
    run(pipeline, [first], invoke)
    prior = pipeline.read(first.scope, source_chat_id="chat-one")["sourceSummary"]["summary"]

    complete = {"project_chat", "internal", "external"}
    plan = pipeline.prepare(first.scope, [first, second, investigation], complete)
    staged = pipeline.generate(plan, invoke, lambda: True)
    result = pipeline.commit(staged, [first, second, investigation], complete)

    assert result["changed"] is True
    saved = pipeline.read(first.scope)
    assert {row["sourceId"] for row in saved["sources"]} == {"chat-one", "chat-two"}
    assert pipeline.read(first.scope, source_chat_id="chat-one")["sourceSummary"]["summary"] == prior


def test_investigation_only_completion_does_not_clear_project_chat_snapshot(tmp_path):
    item = source(tmp_path, "Keep the last complete project context")
    pipeline = AutomaticMemoryPipeline(tmp_path / "automatic.json")
    provider = lambda payload: {"summary": payload["input"].get("evidence", "selected context")}
    run(pipeline, [item], provider)
    before = pipeline.path.read_bytes()
    investigation = replace(item, source_type="investigation_record", source_id="investigation-one",
                            producer="internal", source_revision="diag-r1")

    plan = pipeline.prepare(item.scope, [investigation], {"internal", "external"})
    staged = pipeline.generate(plan, lambda _: pytest.fail("investigation records are outside this pipeline"), lambda: True)
    result = pipeline.commit(staged, [investigation], {"internal", "external"})

    assert result["changed"] is False
    assert pipeline.path.read_bytes() == before


def test_phase_two_failure_and_inflight_change_preserve_last_valid_snapshot(tmp_path):
    item = user_source("Keep current progress")
    pipeline = AutomaticMemoryPipeline(tmp_path / "automatic.json")
    provider = lambda payload: {"summary": "saved", **({"sourceIds": ["chat-one"]} if payload["phase"] == "consolidate" else {})}
    run(pipeline, [item], provider)
    before = pipeline.path.read_bytes()
    changed = user_source("new correction", "r2")
    plan = pipeline.prepare(item.scope, [changed], {"user_chat"})

    def fail(payload):
        if payload["phase"] == "consolidate":
            raise RuntimeError("provider unavailable")
        return {"summary": "new"}

    with pytest.raises(RuntimeError):
        pipeline.generate(plan, fail, lambda: True)
    assert pipeline.path.read_bytes() == before
    staged = pipeline.generate(plan, provider, lambda: True)
    with pytest.raises(RevisionConflictError):
        pipeline.commit(staged, [changed], set())
    assert pipeline.path.read_bytes() == before
    with pytest.raises(RevisionConflictError):
        pipeline.commit(staged, [replace(changed, scope=MemoryScope("user", "other-user"))], {"user_chat"})
    assert pipeline.path.read_bytes() == before
    with pytest.raises(RevisionConflictError):
        pipeline.commit(staged, [user_source("even newer", "r3")], {"user_chat"})
    assert pipeline.path.read_bytes() == before


def test_deleted_source_and_empty_extraction_remove_claims_only_with_complete_inventory(tmp_path):
    item = source(tmp_path)
    pipeline = AutomaticMemoryPipeline(tmp_path / "automatic.json")
    provider = lambda payload: {"summary": "saved", **({"sourceIds": ["chat-one"]} if payload["phase"] == "consolidate" else {})}
    run(pipeline, [item], provider)
    partial = pipeline.prepare(item.scope, [], set())
    assert partial["changed"] is False
    deletion = pipeline.prepare(item.scope, [], {"project_chat"})
    assert deletion["providerCallCount"] == 0
    staged = pipeline.generate(deletion, lambda _: pytest.fail("No provider for empty scope"), lambda: True)
    pipeline.commit(staged, [], {"project_chat"})
    assert not pipeline.read(item.scope)["summary"]
    assert pipeline.read(item.scope)["sources"] == []
    empty = pipeline.prepare(item.scope, [item], {"project_chat"})
    staged = pipeline.generate(empty, lambda _: {"summary": ""}, lambda: True)
    pipeline.commit(staged, [item], {"project_chat"})
    assert not pipeline.prepare(item.scope, [item], {"project_chat"})["changed"]


def test_unknown_source_and_revocation_cannot_publish(tmp_path):
    item = user_source("Keep current progress")
    pipeline = AutomaticMemoryPipeline(tmp_path / "automatic.json")
    plan = pipeline.prepare(item.scope, [item], {"user_chat"})
    with pytest.raises(MemoryConsolidationError):
        pipeline.generate(plan, lambda _: pytest.fail("revoked"), lambda: False)
    with pytest.raises(MemoryConsolidationError):
        pipeline.generate(plan, lambda payload: {"summary": "x", "sourceIds": ["invented"]}, lambda: True)
    assert not pipeline.path.exists()


def test_project_chat_source_preserves_original_corrections_and_failed_outcome(tmp_path):
    chats = [{"id": "actual-shape", "projectPath": str(tmp_path), "items": [
        {"type": "user", "text": "Rebuild the wardrobe"},
        {"type": "agent", "response": {"plan": {"nextStep": "tool_failed", "summary": "Visual check failed"}}},
        {"type": "user", "text": "Preserve current progress; do not reinstall"},
    ]}]
    records = collect_project_chat_records(chats, project_root=str(tmp_path))
    assert len(records) == 1
    assert "Visual check failed" in records[0]["text"]
    assert "Preserve current progress" in records[0]["text"]


def test_multi_chat_budget_excerpts_keep_full_source_summaries_readable(tmp_path):
    sources = [user_source("Retain this decision for its task.", source_id=f"chat-{index}") for index in range(4)]
    pipeline = AutomaticMemoryPipeline(tmp_path / "automatic.json")
    requests = []
    scoped_feedback = "User: Hide the coat sleeve only during the cuff clipping check; keep the final default."
    full_summary = "A" * 5000 + "\n" + scoped_feedback
    def provider(payload):
        requests.append(payload)
        if payload["phase"] == "extract":
            return {"summary": full_summary}
        return {"summary": "Four task histories; read sources for details.",
                "sourceIds": [row["sourceId"] for row in payload["input"]["sources"]]}
    run(pipeline, sources, provider)
    assert all(len(json.dumps(payload, ensure_ascii=False)) <= 12000 for payload in requests)
    excerpts = [row for row in requests[-1]["input"]["sources"] if row.get("excerpted")]
    assert excerpts and all(row["summary"] == scoped_feedback and row["sourceId"] for row in excerpts)
    assert all(row["summary"] == full_summary for row in pipeline.read(sources[0].scope)["sources"])


def test_structured_conversation_redaction_preserves_json_roles(tmp_path):
    item = source(tmp_path, r'Files ["Editor\\C:\Users\Someone\Private\asset.prefab"]')
    rows = json.loads(item.text)
    assert rows[0]["role"] == "user"
    assert isinstance(rows[0]["text"], str)


def test_oversized_user_source_preserves_reference_and_can_be_rebuilt(tmp_path):
    scope = MemoryScope("user", "user")
    tail = "\nKeep the later selected default."
    original = "x" * (14_896 - len(tail)) + tail

    def user_source(source_id, text, observed_at):
        return admit_memory_source({"sourceType": "user_chat", "sourceId": source_id,
            "sourceRevision": "r1", "chatId": f"chat-{source_id}", "role": "user",
            "status": "completed", "memoryScope": "user", "signalKind": "decision",
            "observedAt": observed_at, "text": text}, scope=scope)

    oversized = user_source("oversized", original, "2026-12-06")
    normal = user_source("normal", "Keep the normal habit.", "2026-12-05")
    sources = [oversized, normal]
    pipeline = AutomaticMemoryPipeline(tmp_path / "automatic.json")
    requests = []

    def provider(payload):
        requests.append(payload)
        if payload["phase"] == "extract":
            return {"summary": "Extracted " + payload["input"]["sourceId"]}
        return {"summary": "Scope overview", "sourceIds": [row["sourceId"] for row in payload["input"]["sources"]]}

    plan = pipeline.prepare(scope, sources, {"user_chat"})
    staged = pipeline.generate(plan, provider, lambda: True)
    pipeline.commit(staged, sources, {"user_chat"})
    assert [payload["phase"] for payload in requests] == ["extract", "consolidate"]
    assert requests[0]["input"]["sourceId"] == "normal"
    saved = pipeline.read(scope)
    assert saved["sourceIds"] == ["normal"]
    limited = next(row for row in saved["sources"] if row["sourceId"] == "oversized")
    assert {key: limited[key] for key in oversized.reference()} == oversized.reference()
    assert limited["summary"] == "" and oversized.text == original
    assert limited["inputLimit"] == {"reason": "input_oversized", "inputCharCap": 12_000,
        "requiredInputChars": plan["sourceLimits"][0]["requiredInputChars"], "chatId": "chat-oversized"}
    assert limited["inputLimit"]["requiredInputChars"] > 14_896
    assert not pipeline.prepare(scope, sources, {"user_chat"})["changed"]

    retry = pipeline.prepare(scope, sources, {"user_chat"}, 16_000, rebuild_source_ids=["oversized"])
    assert retry["sourceLimits"] == [] and retry["providerCallCount"] == 2
    pipeline.commit(pipeline.generate(retry, provider, lambda: True), sources, {"user_chat"})
    assert requests[-2]["input"]["evidence"] == original
    rebuilt = pipeline.read(scope)
    assert rebuilt["sourceIds"] == ["normal", "oversized"]
    assert all("inputLimit" not in row for row in rebuilt["sources"])
