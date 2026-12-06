"""Open the original work items and immutable receipts through the production owners."""
import json

import pytest

from agent_gateway import AgentGatewayError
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
    evidence = source["evidence"]
    assert [r["actionId"] for r in evidence["receipts"]] == [first, second]
    assert evidence["receipts"][0]["status"] != evidence["receipts"][1]["status"]
    assert evidence["receipts"][1]["observation"]["currentWeight"] == 65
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
        plan = pipeline.prepare(memory_scope, sources, complete)
        staged = pipeline.generate(plan, lambda _: {"experience": {"appliesWhen": "Readbacks vary.",
            "usefulCheck": "Read the value.", "observation": "The read returned 65.", "resolution": "unresolved"}}, lambda: True)
        pipeline.commit(staged, sources, complete)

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
    weights = iter([80, 65, 25, 10, 20, 30, 40, 50])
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
    plan = pipeline.prepare(scope, [admitted], complete, 2000)

    def extract(payload):
        assert len(json.dumps(payload, ensure_ascii=False)) <= 2000
        evidence = payload["input"]["evidence"]
        assert [row["observed"]["values"]["currentWeight"] for row in evidence["attempts"]] == [80, 65]
        assert [row["evidenceRef"] for row in evidence["attempts"]] == uris
        assert [row.get("deliveryRefs", []) for row in evidence["attempts"]] == [[], ["readback.json"]]
        assert evidence["useOutcomes"][0]["outcome"] == "effective"
        return {"experience": {"appliesWhen": "Measured values differ.", "usefulCheck": "Compare both readings.",
                               "observation": "The value changed from 80 to 65.", "resolution": "unresolved"}}

    pipeline.commit(pipeline.generate(plan, extract, lambda: True), [admitted], complete)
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
    assert [r["resultRef"] for r in evidence["receipts"]] == uris
    assert [r["observation"]["currentWeight"] for r in evidence["receipts"]] == [80,65,25,10,20,30,40,50]
    assert evidence["useOutcomes"] == [use]
    assert [r["evidenceRef"] for r in evidence["attempts"]] == uris
    current = resource(resource(topic)["canonicalUri"])
    assert len(current["data"]["sourceUris"]) == 6
    other = call(TOOL, executionTarget=target, userIntent="Sleeve weight reverts", sourceUris=[uris[0]])["structuredContent"]["relatedContext"]
    assert other["historicalClues"][0]["clueId"] == clue["clueId"]
    invalid = call(TOOL, contextId=other["contextId"], investigation={"useOutcomes": [{**use, "workItemRef": other["contextId"]}]})
    assert invalid["isError"]
    assert [row["sourceId"] for row in collect_investigation_records(gateway, str(project))[0]] == [source["sourceId"]]
    different_project = tmp_path / "different"
    different_project.mkdir()
    unrelated = call(TOOL, executionTarget=_target(different_project), userIntent="Sleeve weight reverts")
    assert not unrelated["structuredContent"]["relatedContext"].get("historicalClues")
    updated = _case(gateway, project, revision="two")
    changed = call(TOOL, contextId=topic)["structuredContent"]["relatedContext"]
    assert [(c["clueId"], c["revision"]) for c in changed["historicalClues"]] == [(clue["clueId"], updated["revision"])]


@pytest.mark.parametrize("status", ["blocked", "not_executed"])
def test_report_on_unsuccessful_external_operation_is_unconfirmed(session, tmp_path, status):
    gateway, call, resource = session
    project = tmp_path / "project"
    project.mkdir()
    target = _target(project)
    case = _case(gateway, project)
    topic = call(TOOL, executionTarget=target, userIntent="Sleeve weight reverts")["structuredContent"]["relatedContext"]["contextId"]
    name = "vrcforge_test_unsuccessful_read"
    gateway.register_tool(name, "Read current state.", "read/debug", lambda _: {"ok": False, "status": status,
                          "error": "Could not inspect.", "executionTarget": target}, write=False)
    gateway.register_external_mcp_unity_tool(name, "avatar")
    receipt = call(name, contextId=topic)["structuredContent"]["operationResource"]
    use = {"experienceId": case["experienceId"], "workItemRef": topic, "actionRef": receipt, "observationRef": receipt,
           "outcome": "effective"}
    ack = call(TOOL, contextId=topic, investigation={"useOutcomes": [use]})
    assert not ack.get("isError"), ack
    saved = resource(resource(topic)["canonicalUri"])["data"]["investigation"]["useOutcomes"]
    assert saved == [{**use, "outcome": "unconfirmed"}]
