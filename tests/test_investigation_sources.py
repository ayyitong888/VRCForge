"""Open the original work items and immutable receipts through the production owners."""
import json

import pytest

from agent_gateway import AgentGatewayError
from atomic_file_replace import rotate_jsonl_if_large
from automatic_memory_pipeline import AutomaticMemoryPipeline
from investigation_sources import collect_investigation_records
from memory_consolidation_sources import MemoryScope, admit_memory_source, project_scope_key
from test_external_knowledge_receipts import session
from test_scene_workflow_checkpoint_scope import _target
from tests.test_native_runtime_gateway import setup_gateway, call as native_call, run
from external_mcp_knowledge import TOOL


def _case(gateway, project, revision="one"):
    return gateway.agent_memory_store.upsert_diagnostic_experience(str(project), {
        "scopeKey": "test-project", "appliesWhen": "Sleeve weight reverts", "usefulCheck": "Compare readbacks.",
        "observation": "Edit and switch differed.", "resolution": "Inspect the active writer.",
        "sourceRefs": [{"sourceType": "investigation_record", "sourceId": "prior-case", "sourceRevision": revision}],
    })


def test_internal_source_joins_success_failure_feedback_and_scoped_uses(tmp_path):
    reader = "vrcforge_read_text_file"
    gateway, _, _ = setup_gateway(tmp_path, [native_call("missing", reader, {"path": "missing.txt"}),
        native_call("again", reader, {"path": "actual.txt"}), {"role": "assistant", "content": "Found."}])
    def inspect(args):
        if args["path"] == "missing.txt":
            return {"ok": False, "error": "Missing input."}
        return {"ok": True, "currentWeight": 65, "rendererPath": "Avatar/Body"}
    gateway.register_tool(reader, "Observe the current state.", "plan/preview", inspect, write=False)
    scope = {"projectRoot": str(tmp_path), "sessionId": "native-session"}
    result = run(gateway, tmp_path, message="Read the two observed states.")
    first, second = [s["actionId"] for s in result["steps"] if s["tool"] == reader]
    item = gateway.create_agent_progress({**scope, "title": "Inspect sleeve", "investigation": {
        "desired": "Find where the sleeve changes.", "lastAttempt": {"actionRef": first, "disposition": "missing"},
    }})["progress"]["progressId"]
    log = gateway.agent_progress_log_path
    # The case was first published by the older Gateway, before instanceId was persisted.
    birth = json.loads(log.read_text(encoding="utf-8"))
    birth.pop("instanceId")
    log.write_text(json.dumps(birth) + "\n", encoding="utf-8")
    assert rotate_jsonl_if_large(log, max_bytes=1)
    q = gateway.questions.create({**scope, "kind": "visual_checkpoint", "question": "Is it visible?", "reviewedTodoIds": [item]})["question"]
    gateway.questions.answer(q["questionId"], {**scope, "answer": "The left arm still clips.", "resolution": "fail"})
    case = _case(gateway, tmp_path)
    use = {"experienceId": case["experienceId"], "workItemRef": item, "actionRef": second,
           "outcome": "ineffective", "observationRef": q["questionId"]}
    investigation = {"observed": "The second read returned a value.", "feedbackRefs": [q["questionId"]],
        "lastAttempt": {"actionRef": second, "disposition": "read"}, "useOutcomes": [use]}
    gateway.update_agent_progress(item, {**scope, "investigation": investigation})
    rows, complete = collect_investigation_records(gateway, str(tmp_path))
    assert complete == {"internal", "external"}
    [source] = rows
    assert source["sourceId"] == f'todo:{birth["id"]}:0'
    evidence = source["evidence"]
    assert [r["actionRef"] for r in evidence["attempts"]] == [first, second]
    assert evidence["attempts"][0]["observed"]["failure"]
    assert evidence["attempts"][1]["observed"]["domainValues"]["currentWeight"] == 65
    assert evidence["feedback"][0]["questionId"] == q["questionId"] and evidence["feedback"][0]["resolution"] == "fail"
    assert "The left arm still clips." not in str(evidence)
    assert evidence["ownerRef"] == {"sessionId": scope["sessionId"], "progressId": item}
    assert evidence["useOutcomes"] == [use]
    assert collect_investigation_records(gateway, str(tmp_path / "other"))[0] == []
    with pytest.raises(AgentGatewayError, match="work item"):
        gateway.update_agent_progress(item, {**scope, "investigation": {**investigation, "useOutcomes": [{**use, "workItemRef": "foreign"}]}})
    # The earlier failed operation has an address but cannot establish real-world efficacy.
    failed = {**use, "actionRef": first, "observationRef": first, "outcome": "effective"}
    saved = gateway.update_agent_progress(item, {**scope, "investigation": {
        "lastAttempt": {"actionRef": first}, "useOutcomes": [failed]}})
    assert saved["progress"]["investigation"]["useOutcomes"][0]["outcome"] == "unconfirmed"
    sibling = gateway.create_agent_progress({**scope, "title": "Other task"})["progress"]["progressId"]
    with pytest.raises(AgentGatewayError, match="this investigation"):
        gateway.update_agent_progress(sibling, {**scope, "investigation": {"useOutcomes": [{**use, "workItemRef": sibling, "observationRef": second}]}})
    store = gateway.agent_memory_store
    pipeline = AutomaticMemoryPipeline(tmp_path / "automatic.json", store)
    memory_scope = MemoryScope("project", project_scope_key(str(tmp_path)), str(tmp_path))

    def replay(raw):
        sources = [admit_memory_source(raw, scope=memory_scope)]
        plan = pipeline.prepare(memory_scope, sources, {"internal"})
        staged = pipeline.generate(plan, lambda _: {"experience": {"appliesWhen": "Readbacks vary.",
            "usefulCheck": "Read the value.", "observation": "The read returned 65.", "resolution": "unresolved"}}, lambda: True)
        pipeline.commit(staged, sources, {"internal"})

    replay(source)
    experience, = [row for row in store.list_diagnostic_records(str(tmp_path))
                   if row["sourceRefs"][0]["sourceId"] == source["sourceId"]]
    store.delete(experience["experienceId"])
    gateway.update_agent_progress(item, {**scope, "investigation": None})
    assert collect_investigation_records(gateway, str(tmp_path))[0] == []
    gateway.update_agent_progress(item, {**scope, "investigation": {"lastAttempt": {"actionRef": second}}})
    [refilled], _ = collect_investigation_records(gateway, str(tmp_path))
    assert refilled["sourceId"] == source["sourceId"] and refilled["sourceRevision"] != source["sourceRevision"]
    replay(refilled)
    assert [row["experienceId"] for row in store.list_diagnostic_records(str(tmp_path))] == [case["experienceId"]]
    log.with_name(log.name + ".1").unlink()
    [rotated], _ = collect_investigation_records(gateway, str(tmp_path))
    assert rotated["sourceId"] == source["sourceId"]
    replay(rotated)
    assert [row["experienceId"] for row in store.list_diagnostic_records(str(tmp_path))] == [case["experienceId"]]
    gateway.delete_agent_progress(item, scope)
    assert collect_investigation_records(gateway, str(tmp_path))[0] == []


def test_http_topic_history_refs_after_six_receipts_and_explicit_clue_reread(session, tmp_path):
    gateway, call, resource = session
    project = tmp_path / "project"
    project.mkdir()
    target = _target(project)
    _case(gateway, project)
    report = call(TOOL, executionTarget=target, userIntent="Sleeve weight reverts", investigation={"desired": "Inspect sleeve."})
    related = report["structuredContent"]["relatedContext"]
    [clue] = related["historicalClues"]
    topic = related["contextId"]
    assert "historicalClues" not in call(TOOL, contextId=topic)["structuredContent"]["relatedContext"]
    selected = call(TOOL, contextId=topic, selection={"clueId": clue["clueId"]})["structuredContent"]["relatedContext"]
    assert selected["historicalClues"][0]["details"]
    reader = "vrcforge_test_read_weight"
    weights = iter([80, 65, 25, 10, 20, 30, 40, 50, 35])
    def read_weight(_):
        value = next(weights)
        result = {"ok": True, "rendererPath": "Avatar/Body", "currentWeight": value, "executionTarget": target}
        if value == 65:
            (project / "readback.json").write_text(json.dumps({"currentWeight": value}), encoding="utf-8")
            result["deliveryRefs"] = ["readback.json"]
        return result

    gateway.register_tool(reader, "Read weight.", "read/debug", read_weight, write=False)
    gateway.register_external_mcp_unity_tool(reader, "avatar")
    uris = [call(reader, contextId=topic)["structuredContent"]["operationResource"] for _ in range(2)]
    use = {"experienceId": clue["clueId"], "workItemRef": topic, "actionRef": uris[0], "outcome": "effective",
           "observationRef": uris[1]}
    confirmed = call(TOOL, contextId=topic, investigation={"observed": "The two weights differ.", "useOutcomes": [use]})
    assert not confirmed.get("isError"), confirmed
    [initial], complete = collect_investigation_records(gateway, str(project))
    scope = MemoryScope("project", project_scope_key(str(project)), str(project))
    admitted = admit_memory_source(initial, scope=scope)
    pipeline = AutomaticMemoryPipeline(tmp_path / "automatic.json", gateway.agent_memory_store)
    plan = pipeline.prepare(scope, [admitted], {"external"}, 2000)

    def extract(payload):
        assert len(json.dumps(payload, ensure_ascii=False)) <= 2000
        evidence = payload["input"]["evidence"]
        assert [row["observed"]["values"]["currentWeight"] for row in evidence["attempts"]] == [80, 65]
        assert [row["evidenceRef"] for row in evidence["attempts"]] == uris
        assert [row.get("deliveryRefs", []) for row in evidence["attempts"]] == [[], ["readback.json"]]
        assert evidence["useOutcomes"][0]["outcome"] == "effective"
        return {"experience": {"appliesWhen": "Measured values differ.", "usefulCheck": "Compare both readings.",
                               "observation": "The value changed from 80 to 65.", "resolution": "unresolved"}}

    pipeline.commit(pipeline.generate(plan, extract, lambda: True), [admitted], {"external"})
    derived, = [row for row in gateway.agent_memory_store.list_diagnostic_records(str(project))
                if row["sourceRefs"] == [admitted.reference()]]
    assert set(uris) <= set(derived["evidenceRefs"])
    assert "readback.json" in derived["evidenceRefs"] and json.loads((project / "readback.json").read_text()) == {"currentWeight": 65}
    assert derived["observation"] == "The value changed from 80 to 65."
    uris.extend(call(reader, contextId=topic)["structuredContent"]["operationResource"] for _ in range(6))
    rows, complete = collect_investigation_records(gateway, str(project))
    assert complete == {"internal", "external"}
    [source] = rows
    evidence = source["evidence"]
    assert [r["observed"]["domainValues"]["currentWeight"] for r in evidence["attempts"]] == [80,65,25,10,20,30,40,50]
    assert evidence["useOutcomes"] == [use]
    assert [r["evidenceRef"] for r in evidence["attempts"]] == uris
    current = resource(resource(topic)["canonicalUri"])
    assert len(current["data"]["sourceUris"]) == 6
    other = call(TOOL, executionTarget=target, userIntent="Sleeve weight reverts", sourceUris=[uris[0]])["structuredContent"]["relatedContext"]
    assert other["historicalClues"][0]["clueId"] == clue["clueId"]
    assert other["historicalClues"][0]["useOutcomes"][0]["outcome"] == "effective"
    assert "observationRef" not in other["historicalClues"][0]["useOutcomes"][0]
    invalid = call(TOOL, contextId=other["contextId"], investigation={"useOutcomes": [{**use, "workItemRef": other["contextId"]}]})
    assert invalid["isError"]
    assert [row["sourceId"] for row in collect_investigation_records(gateway, str(project))[0]] == [source["sourceId"]]
    different_project = tmp_path / "different"
    different_project.mkdir()
    unrelated = call(TOOL, executionTarget=_target(different_project), userIntent="Sleeve weight reverts")
    assert not unrelated["structuredContent"]["relatedContext"].get("historicalClues")
    updated = _case(gateway, project, revision="two")
    changed = call(TOOL, contextId=topic)["structuredContent"]["relatedContext"]
    assert [(c["clueId"], c["revision"]) for c in changed["historicalClues"]] == [
        (clue["clueId"], f'{updated["revision"]}/{updated["useRevision"]}')]
    refs_only = call(TOOL, executionTarget=target, userIntent="Compare saved readings.", sourceUris=uris)["structuredContent"]["relatedContext"]
    assert refs_only["sourceUris"] == uris[-6:]
    assert resource(refs_only["contextId"])["data"]["sourceUris"] == uris
    call(TOOL, contextId=topic, investigation=None)
    call(TOOL, contextId=topic, investigation={"currentQuestion": "Is the other component active?"})
    assert collect_investigation_records(gateway, str(project))[0] == []
    call(TOOL, contextId=topic, investigation=None)
    fresh = call(reader, contextId=topic)["structuredContent"]["operationResource"]
    assert collect_investigation_records(gateway, str(project))[0] == []
    new_use = {**use, "actionRef": fresh, "observationRef": fresh}
    resumed = call(TOOL, contextId=topic, investigation={"currentQuestion": "What is the new weight?", "useOutcomes": [new_use]})
    assert not resumed.get("isError"), resumed
    [new_case], _ = collect_investigation_records(gateway, str(project))
    [attempt] = new_case["evidence"]["attempts"]
    assert attempt["evidenceRef"] == fresh and attempt["observed"]["domainValues"]["currentWeight"] == 35
    assert new_case["evidence"]["useOutcomes"] == [new_use]
    assert call(TOOL, contextId=topic, investigation={"useOutcomes": [use]})["isError"]


def test_investigation_credentials_scrubbed_at_both_original_owners(session, tmp_path):
    gateway, call, resource = session
    secret = "local-fixture-opaque-token"
    investigation = {"desired": "Trace Bearer " + secret, "lastAttempt": {"effect": "No change Bearer " + secret}}
    topic = call(TOOL, userIntent="Inspect state.", investigation=investigation)["structuredContent"]["relatedContext"]["contextId"]
    saved = resource(topic)["data"]["investigation"]
    assert "Trace" in saved["desired"] and secret not in json.dumps(saved)
    gateway.create_agent_progress({"title": "Inspect", "sessionId": "task", "projectRoot": str(tmp_path), "investigation": investigation})
    assert secret not in gateway.agent_progress_log_path.read_text(encoding="utf-8")


def test_earlier_runtime_generation_loss_changes_revision_with_same_latest_attempt(tmp_path):
    reader = "vrcforge_read_text_file"
    done = {"role": "assistant", "content": "Read."}
    gateway, _, _ = setup_gateway(tmp_path, [native_call("first", reader, {"path": "a"}), done,
                                            native_call("second", reader, {"path": "b"}), done])
    gateway.register_tool(reader, "Observe the weight.", "plan/preview",
                          lambda args: {"currentWeight": 80 if args["path"] == "a" else 65}, write=False)
    scope = {"sessionId": "native-session", "projectRoot": str(tmp_path)}
    one = run(gateway, tmp_path, clientTurnId="before")
    first = next(step["actionId"] for step in one["steps"] if step["tool"] == reader)
    item = gateway.create_agent_progress({**scope, "title": "Compare reads.",
        "investigation": {"lastAttempt": {"actionRef": first}}})["progress"]["progressId"]
    ledger = gateway.runtime_runs.log_path
    assert rotate_jsonl_if_large(ledger, max_bytes=1)
    two = run(gateway, tmp_path, clientTurnId="after")
    second = next(step["actionId"] for step in two["steps"] if step["tool"] == reader and not step.get("historical"))
    gateway.update_agent_progress(item, {**scope, "investigation": {"lastAttempt": {"actionRef": second, "effect": "It changed."}}})
    [before], _ = collect_investigation_records(gateway, str(tmp_path))
    ledger.with_name(ledger.name + ".1").unlink()
    [after], _ = collect_investigation_records(gateway, str(tmp_path))
    assert before["sourceId"] == after["sourceId"] and before["sourceRevision"] != after["sourceRevision"]
    [attempt] = after["evidence"]["attempts"]
    assert attempt["actionRef"] == second and attempt["observed"]["effectReport"] == "It changed."
    assert after["evidence"]["unavailableActionRefs"] == [first]


def test_legacy_update_without_a_provable_birth_does_not_create_an_identity(tmp_path):
    gateway, _, _ = setup_gateway(tmp_path, [native_call("weight", "vrcforge_read_text_file", {"path": "file"}), {"role": "assistant", "content": "Read."}])
    gateway.register_tool("vrcforge_read_text_file", "Read weight.", "plan/preview", lambda _: {"currentWeight": 80}, write=False)
    call_result = run(gateway, tmp_path)
    action = next(s["actionId"] for s in call_result["steps"] if s["tool"] == "vrcforge_read_text_file")
    scope = {"sessionId": "native-session", "projectRoot": str(tmp_path)}
    entry = {**scope, "event": "progress_updated", "title": "Old task", "progressId": "old-todo", "investigation": {"lastAttempt": {"actionRef": action}}}
    gateway._append_jsonl(gateway.agent_progress_log_path, "vrcforge.agent_progress.v1", entry)
    rows, complete = collect_investigation_records(gateway, str(tmp_path))
    assert rows == [] and "internal" not in complete
    gateway.update_agent_progress("old-todo", {**scope, "investigation": entry["investigation"]})
    assert collect_investigation_records(gateway, str(tmp_path))[0] == []


@pytest.mark.parametrize("status", ["blocked", "not_executed", "approval_pending", "ok"])
def test_report_on_unsuccessful_external_operation_is_unconfirmed(session, tmp_path, status):
    gateway, call, resource = session
    project = tmp_path / "project"
    project.mkdir()
    target = _target(project)
    case = _case(gateway, project)
    topic = call(TOOL, executionTarget=target, userIntent="Sleeve weight reverts")["structuredContent"]["relatedContext"]["contextId"]
    name = "vrcforge_test_unsuccessful_read"
    gateway.register_tool(name, "Read current state.", "read/debug", lambda _: {"ok": status not in {"blocked", "not_executed"},
                          "status": status, "executionTarget": target}, write=False)
    gateway.register_external_mcp_unity_tool(name, "avatar")
    receipt = call(name, contextId=topic)["structuredContent"]["operationResource"]
    use = {"experienceId": case["experienceId"], "workItemRef": topic, "actionRef": receipt, "observationRef": receipt,
           "outcome": "ineffective"}
    ack = call(TOOL, contextId=topic, investigation={"useOutcomes": [use]})
    assert not ack.get("isError"), ack
    saved = resource(resource(topic)["canonicalUri"])["data"]["investigation"]["useOutcomes"]
    assert saved == [{**use, "outcome": "unconfirmed"}]
