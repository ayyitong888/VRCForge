import json
from dataclasses import replace
import pytest

from agent_memory_store import AgentMemoryStore
from automatic_memory_pipeline import AutomaticMemoryPipeline, STORE_SCHEMA
from memory_consolidation import MemoryConsolidationError, MemoryReviewStore, RevisionConflictError
from memory_consolidation_sources import MemoryScope, admit_memory_source, project_scope_key, project_observation, select_investigation_attempts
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


def test_investigation_attempt_selection_partial_inventory_and_stale_commit(tmp_path):
    scope = source(tmp_path).scope
    def investigation(producer, revision="1"):
        actions = ["failed-trial", *(f"ordinary-{i}" for i in range(40)), "readback"]
        evidence = {"issue": "A sleeve hides the arm.", "ownerRef": {"sessionId": "session", "progressId": "item"},
                    "attempts": [{"actionRef": ref, "expected": "Arm visible" if index == 0 else "",
                                  "evidenceRef": "resource-" + ref, "operationEffect": "read",
                                  "observed": {"status": "failed" if index == 0 else "done",
                                               "failure": index == 0, "domainValues": project_observation({"ok": bool(index), "currentWeight": index, "note": "secret prose"})}}
                                 for index, ref in enumerate(actions)],
                    "sources": ["reference/guide", *["resource-" + ref for ref in actions]],
                    "useOutcomes": [{"actionRef": "resource-failed-trial", "observationRef": "resource-readback",
                                     "outcome": "ineffective"}]}
        return admit_memory_source({"sourceType": "investigation_record", "sourceId": producer + "-case",
            "producer": producer, "sourceRevision": revision, "projectRoot": str(tmp_path),
            "evidence": evidence}, scope=scope)
    store = AgentMemoryStore(tmp_path / "accepted.jsonl", tmp_path / "audit.jsonl")
    pipeline = AutomaticMemoryPipeline(tmp_path / "automatic.json", store)
    internal, external = investigation("internal"), investigation("external")
    assert "sourceDigest" not in internal.reference() and internal.source_revision == "1"
    assert len(internal.text) <= 2000 and "secret prose" not in internal.text
    producers = {"internal", "external"}
    def extract(payload):
        evidence = payload["input"]["evidence"]
        assert evidence["excerpted"] and len(json.dumps(payload, ensure_ascii=False)) <= 1000
        assert evidence["attempts"][0]["actionRef"] == "failed-trial"
        assert evidence["attempts"][-1]["actionRef"] == "readback"
        return {"experience": {"appliesWhen": "A sleeve hides an arm.", "usefulCheck": "Read the visibility.",
                               "observation": "One read failed.", "resolution": "unresolved"}}
    both = [internal, external]
    plan = pipeline.prepare(scope, both, producers, 1000)
    staged = pipeline.generate(plan, extract, lambda: True)
    with pytest.raises(RevisionConflictError):
        pipeline.commit(staged, [investigation("internal", "2"), external], producers)
    assert not store.list_diagnostic_records(str(tmp_path))
    pipeline.commit(staged, both, producers)
    saved = store.list_diagnostic_records(str(tmp_path))
    assert len(saved) == 2
    assert all("reference/guide" in row["evidenceRefs"] and "resource-ordinary-4" not in row["evidenceRefs"] for row in saved)
    only_external = pipeline.prepare(scope, [], {"internal", "project_chat"})
    assert only_external["providerCallCount"] == 0
    cleanup = pipeline.generate(only_external, lambda _: pytest.fail(), lambda: True)
    with pytest.raises(RevisionConflictError):
        pipeline.commit(cleanup, [], {"project_chat"})
    pipeline.commit(cleanup, [], {"internal", "project_chat"})
    remaining, = store.list_diagnostic_records(str(tmp_path))
    assert remaining["sourceRefs"] == [external.reference()]
    revised = investigation("external", "2")
    empty = pipeline.prepare(scope, [revised], {"external"}, 1000)
    no_claim = pipeline.generate(empty, lambda _: {"experience": None}, lambda: True)
    pipeline.commit(no_claim, [revised], {"external"})
    assert store.list_diagnostic_records(str(tmp_path)) == []
    assert not pipeline.prepare(scope, [revised], {"external"}, 1000)["changed"]


def test_failed_investigation_needs_an_observation_beyond_tool_success(tmp_path):
    scope = source(tmp_path).scope
    row = {"sourceType": "investigation_record", "producer": "internal", "sourceId": "case",
           "sourceRevision": "r1", "status": "failed", "projectRoot": str(tmp_path)}
    raw = {"ok": True, "summary": "Raw user quotation", "rendererPath": "Avatar/Body"}
    attempt = {"actionRef": "action", "evidenceRef": "result", "expected": "",
               "observed": {"status": "done", "domainValues": project_observation(raw)}}
    case = {"issue": "The sleeve still clips.", "attempts": [attempt]}
    assert admit_memory_source({**row, "evidence": case}, scope=scope) is None
    assert admit_memory_source({**row, "evidence": {}}, scope=scope) is None
    for noise in ({"hasMore": False, "offset": 0}, {"preview": True, "targetWeight": 65}, {"itemCount": 40}):
        assert not project_observation({**raw, **noise})
    attempt["observed"]["failure"] = True
    assert admit_memory_source({**row, "evidence": case}, scope=scope) is None
    attempt["observed"]["domainValues"] = project_observation({**raw, "bodyVisible": False, "actualValue": "关闭"})
    admitted = admit_memory_source({**row, "evidence": case}, scope=scope)
    assert admitted is not None
    assert json.loads(admitted.text)["attempts"][0]["observed"]["values"] == {
        "rendererPath": "Avatar/Body", "bodyVisible": False, "actualValue": "关闭"}
    case = json.loads(admitted.text)
    case["attempts"].append({"actionRef": "last", "evidenceRef": "error", "observed": {"failure": True}})
    selected = select_investigation_attempts(case, lambda data: len(data["attempts"]) <= 1)
    assert [row["actionRef"] for row in selected["attempts"]] == ["action"]
    assert select_investigation_attempts(case, lambda data: not data["attempts"]) is None


def test_project_actual_component_material_and_scan_values_without_request_metadata():
    transform = {"gameObjectPath": "Avatar/Arm", "componentType": "UnityEngine.Transform",
                 "propertyPath": "localScale", "valueType": "UnityEngine.Vector3",
                 "propertyValue": {"x": 1, "y": .5, "z": 1}, "componentIndex": 0, "valueIncomplete": False}
    assert project_observation(transform) == {key: transform[key] for key in (
        "gameObjectPath", "componentType", "propertyPath", "valueType", "propertyValue")}
    material = {"properties": [{"name": "_Cutoff", "type": "Range", "index": 0, "value": .5}]}
    assert project_observation(material) == {"properties": [{"name": "_Cutoff", "type": "Range", "value": .5}]}
    assert project_observation({"blendshapes": [{"name": "Smile", "currentWeight": 65, "index": 2}]}) == {
        "blendshapes": [{"name": "Smile", "currentWeight": 65}]}
    assert project_observation({"conditions": [{"parameter": "Grounded", "mode": "If"}]}) == {
        "conditions": [{"parameter": "Grounded", "mode": "If"}]}
    assert project_observation({"layers": [{"name": "Hands", "mode": "Additive"}]}) == {
        "layers": [{"name": "Hands", "mode": "Additive"}]}
    assert not project_observation({"preview": True, "rendererPath": "Avatar/Body", "mode": "preview",
        "targetValue": 65, "arguments": transform, "paging": {"currentPage": 1, "offset": 0, "hasMore": False}})


def test_project_chat_with_investigation_id_keeps_independent_history_and_watermark(tmp_path):
    chat = replace(source(tmp_path), source_id="topic:same")
    case = admit_memory_source({"sourceType": "investigation_record", "producer": "external",
        "sourceId": chat.source_id, "sourceRevision": "1", "projectRoot": str(tmp_path),
        "evidence": {"attempts": [{"actionRef": "read", "evidenceRef": "receipt",
            "observed": {"domainValues": {"actualValue": False}}}]}}, scope=chat.scope)
    store = AgentMemoryStore(tmp_path / "accepted.jsonl", tmp_path / "audit.jsonl")
    pipeline = AutomaticMemoryPipeline(tmp_path / "automatic.json", store)
    complete = {"project_chat", "external"}
    calls = []
    def extract(payload):
        kind = payload["input"]["sourceType"]
        calls.append(kind)
        return {"summary": "Chat-only choice"} if kind == "project_chat" else {"experience": {
            "appliesWhen": "A state changes.", "usefulCheck": "Compare observations.",
            "observation": "Readback was false.", "resolution": "unresolved"}}

    def update(rows, inventory, **options):
        plan = pipeline.prepare(chat.scope, rows, inventory, **options)
        staged = pipeline.generate(plan, extract, lambda: True)
        return pipeline.commit(staged, rows, inventory)

    assert update([chat, case], complete)["sourceCount"] == 2
    assert sorted(calls) == ["investigation_record", "project_chat"]
    assert pipeline.read(chat.scope, source_chat_id=chat.source_id)["sourceSummary"]["summary"] == "Chat-only choice"
    assert len(store.list_diagnostic_records(str(tmp_path))) == 1
    assert not update([case, chat], complete)["changed"]
    update([chat, case], complete, rebuild_source_ids=[chat.source_id])
    assert calls[-1] == "project_chat" and len(calls) == 3
    # The external producer is unavailable. Its previous case survives even
    # when the chat with exactly the same ID has been authoritatively deleted.
    update([], {"project_chat"})
    assert pipeline.read(chat.scope)["sources"] == []
    assert len(store.list_diagnostic_records(str(tmp_path))) == 1
    update([chat], complete)
    assert not store.list_diagnostic_records(str(tmp_path))
    assert [row["chatId"] for row in pipeline.read(chat.scope)["sources"]] == [chat.source_id]


def test_interrupted_case_publication_converges_by_source_and_preserves_other_producer(tmp_path, monkeypatch):
    scope = source(tmp_path).scope
    store = AgentMemoryStore(tmp_path / "memory.jsonl", tmp_path / "audit.jsonl")
    pipeline = AutomaticMemoryPipeline(tmp_path / "auto.json", store)
    def investigation(key, producer="internal", expected=""):
        return admit_memory_source({"sourceType": "investigation_record", "sourceId": key, "sourceRevision": "r1",
            "producer": producer, "projectRoot": str(tmp_path), "evidence": {
                "attempts": [{"tool": "inspect_arm", "operationEffect": "read", "actionRef": "read", "evidenceRef": "receipt", "expected": expected,
                              "observed": {"status": "done", "failure": True,
                                           "effectReport": "The sleeve still obscured the arm."}}]}}, scope=scope)
    def extract(payload):
        attempt, = payload["input"]["evidence"]["attempts"]
        assert attempt["observed"]["effectReport"] == "The sleeve still obscured the arm."
        return {"experience": {"appliesWhen": "An arm is occluded.", "observation": "The arm was still hidden.",
                               "usefulCheck": "Compare the baseline.", "resolution": "unresolved"}}
    cases = [investigation("disappeared"), investigation("retained", "external")]
    staged = pipeline.generate(pipeline.prepare(scope, cases, {"internal", "external"}), extract, lambda: True)
    with monkeypatch.context() as m:
        def fail_write(*_):
            raise OSError("injected progress write failure")
        m.setattr(MemoryReviewStore, "_atomic_write", fail_write)
        with pytest.raises(OSError):
            pipeline.commit(staged, cases, {"internal", "external"})
    rows = store.list_diagnostic_records(str(tmp_path))
    assert len(rows) == 2 and pipeline.read(scope)["revision"] == 0
    assert all(r["mechanism"]["operations"] == [{"effect": "read", "status": "failed"}] for r in rows)
    assert all(r["observedTools"] == ["inspect_arm"] for r in rows)
    oversized = investigation("large", expected="x" * 2300)
    plan = pipeline.prepare(scope, [oversized], {"internal"})
    assert plan["providerCallCount"] == 0 and plan["sourceLimits"] == [
        {"sourceId": "large", "reason": "input_oversized", "inputCharCap": 2000}]
    pipeline.commit(pipeline.generate(plan, lambda _: pytest.fail(), lambda: True), [oversized], {"internal"})
    remaining, = store.list_diagnostic_records(str(tmp_path))
    assert remaining["diagnosticKey"] == "retained"
    restored = [cases[1], oversized]
    plan = pipeline.prepare(scope, restored, {"internal", "external"})
    assert plan["providerCallCount"] == 0
    before = store.log_path.read_bytes()
    pipeline.commit(pipeline.generate(plan, lambda _: pytest.fail(), lambda: True), restored, {"internal", "external"})
    assert store.log_path.read_bytes() == before and not pipeline.prepare(scope, restored, {"internal", "external"})["changed"]


def test_feedback_only_source_updates_and_withdraws_a_clues_scoped_evidence(tmp_path):
    scope = source(tmp_path).scope
    store = AgentMemoryStore(tmp_path / "memory.jsonl", tmp_path / "audit.jsonl")
    prior = store.upsert_diagnostic_experience(str(tmp_path), {"sourceRefs": [{"sourceId": "prior", "sourceRevision": "1"}],
        "producer": "internal", "scopeKey": scope.scope_key, "appliesWhen": "Intermittent issue.",
        "usefulCheck": "Compare snapshots.", "observation": "Snapshot differed.", "resolution": "unresolved"})
    pipeline = AutomaticMemoryPipeline(tmp_path / "auto.json", store)
    def source_use(outcome, revision):
        return admit_memory_source({"sourceType": "investigation_record", "sourceId": "using-topic",
            "sourceRevision": revision, "producer": "external", "projectRoot": str(tmp_path), "evidence": {
                "useOutcomes": [{"experienceId": prior["experienceId"], "workItemRef": "topic", "actionRef": "operation",
                                 "outcome": outcome, "observationRef": "readback"}]}}, scope=scope)
    def update(sources, complete):
        plan = pipeline.prepare(scope, sources, complete)
        assert plan["providerCallCount"] == 0
        pipeline.commit(pipeline.generate(plan, lambda _: pytest.fail(), lambda: True), sources, complete)
        return store.get(prior["experienceId"])
    first = source_use("unconfirmed", "v1")
    row = update([first], {"external"})
    use, = row["useOutcomes"]
    assert use == {**first.use_outcomes[0], "producer": "external", "sourceRef": first.reference()}
    assert update([first], {"external"})["useRevision"] == row["useRevision"]
    changed = update([source_use("ineffective", "v2")], {"external"})
    assert changed["revision"] == prior["revision"] and changed["useRevision"] != row["useRevision"]
    assert changed["useOutcomes"][0]["outcome"] == "ineffective"
    assert update([], set())["useOutcomes"] == changed["useOutcomes"]
    gone = update([], {"external"})
    assert gone["useOutcomes"] == [] and gone["useRevision"] != changed["useRevision"]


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
