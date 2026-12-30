"""Package provenance must survive native compaction independently of batch ordering."""
import json

import pytest

from agent_handoff_graph import parse_handoff_graph
from agent_handoff_operations import (
    archived_package_selector_receipt, lookup_native_handoff_receipt,
    native_handoff_package_inputs, native_handoff_package_selector_archive,
)
from agent_handoff_package_preflight import native_package_preflight_evidence
from backend.compaction.handoff import native_handoff_retained_evidence
from backend.context.receipt_lookup import batch_member
from context_compaction import NATIVE_TRANSACTION_PREFIX, compact_context
from tests.test_handoff_package_preflight import native_plan


SAME = {"a": "C:/a/package.unitypackage", "b": "C:/b/package.unitypackage"}
DIFFERENT = {"a": "C:/a/coat.unitypackage", "b": "C:/b/boots.unitypackage"}


def _plans(paths=SAME, order="ab", *, modern=False, separate=False):
    calls, responses, steps, observations = [], [], [], []
    for key in order:
        request, response = native_plan(key, ref=key, package_path=paths[key])
        call, = request["tool_calls"]
        observation, = json.loads(response["content"])["observations"]
        observation["actionId"] = "plan-" + key
        if modern:
            observation.pop("observation")
            observation["packageImportPreflight"] = {
                "schema": "vrcforge.outfit_dependency_preflight.v1", "readyForImport": True,
                "blockingIssueCount": 0, "resultRef": "result_" + key * 32,
                "packageOrder": {"dependencyMode": "selected_only", "selectedUnityPackage": "package.unitypackage"},
                "compatibility": {"baseAvatarName": "Avatar", "status": "matched"},
            }
        if separate:
            calls.append({**call, "type": "function"})
            responses.append({**response, "content": json.dumps({"observations": [observation]})})
        else:
            steps.append({"id": key, **json.loads(call["function"]["arguments"])})
            observations.append({"stepId": key, **observation})
    if not separate:
        calls.append({"id": "group", "type": "function", "function": {
            "name": "call_batch", "arguments": json.dumps({"steps": steps})}})
        responses.append({"role": "tool", "tool_call_id": "group", "content": json.dumps({
            "batch": {"count": 2, "notExecuted": []}, "observations": observations})})
    return [{"role": "assistant", "content": "Check both packages.", "tool_calls": calls}, *responses]


def _compact(messages, prior=None):
    rows = native_handoff_retained_evidence(messages)
    history = [{"role": "tool", "text": NATIVE_TRANSACTION_PREFIX + json.dumps(messages)}]
    result = compact_context(history, summarizer=lambda _: "Summary.", handoff=True, native_narrative=True,
                             input_mode="native", real_context_limit=128000, retained_evidence=rows, prior_handoff=prior)
    assert result["ok"]
    graph = parse_handoff_graph(result["machineHandoff"]) if result["machineHandoff"] else {"nodes": {}}
    return rows, graph


@pytest.mark.parametrize("paths", [SAME, DIFFERENT], ids=["same", "different"])
@pytest.mark.parametrize("modern", [False, True], ids=["archived", "structured"])
@pytest.mark.parametrize("mode", ["separate", "ab", "ba", "reordered-results"])
def test_preflight_ownership_through_compaction(paths, modern, mode):
    messages = _plans(paths, "ba" if mode == "ba" else "ab", modern=modern, separate=mode == "separate")
    if mode == "reordered-results":
        body = json.loads(messages[1]["content"])
        body["observations"].reverse()
        messages[1]["content"] = json.dumps(body)
    evidence = native_package_preflight_evidence(messages)
    archive = native_handoff_package_selector_archive({"messages": messages})
    rows, graph = _compact(messages)
    proofs = {key: node["packagePreflight"] for key, node in graph["nodes"].items() if "packagePreflight" in node}
    inputs = native_handoff_package_inputs({"handoffArchive": archive}, graph)
    assert (len(evidence), len(archive), len(proofs), len(inputs)) == (2, 2, 2, 2)
    assert sum("assistantText" in row for row in rows) == 1
    assert "C:/" not in json.dumps(rows)
    for node_id, proof in proofs.items():
        if mode == "separate":
            key = proof["receiptId"]
            assert "stepId" not in proof
        else:
            key = proof["stepId"]
            assert proof["receiptId"] == "group" and inputs[node_id]["stepId"] == key
            row, = [item for item in rows if item["stepId"] == key]
            assert row["outcomes"][0]["actionId"] == "plan-" + key
            assert row["packagePreflight"] == proof
        assert inputs[node_id]["packagePath"] == paths[key]
        assert proof["resultRef"] == "result_" + key * 32


@pytest.mark.parametrize("case", ["missing-proof", "not-executed", "failed", "no-id", "duplicate", "dependency",
                                  "wrong-tool", "unsettled"])
def test_same_name_sibling_cannot_inherit_proof_or_path(case):
    messages = _plans(modern=True)
    fn = messages[0]["tool_calls"][0]["function"]
    args = json.loads(fn["arguments"])
    result = json.loads(messages[1]["content"])
    row = result["observations"][1]
    if case == "missing-proof":
        row.pop("packageImportPreflight")
    elif case == "not-executed":
        result["batch"]["notExecuted"] = ["b"]
    elif case == "failed":
        row["outcome"]["status"] = "failed"
    elif case == "no-id":
        row.pop("stepId")
    elif case == "duplicate":
        result["observations"].append(dict(row))
    elif case == "dependency":
        args["steps"][1]["arguments"]["packagePath"] = {"$from": "a.path"}
    elif case == "wrong-tool":
        args["steps"][1]["tool"] = "unity_inspect_outfit_package"
    else:
        result["observations"].pop()
    fn["arguments"] = json.dumps(args)
    messages[1]["content"] = json.dumps(result)
    archive = native_handoff_package_selector_archive({"messages": messages})
    rows, graph = _compact(messages)
    assert [item["stepId"] for item in rows if "packagePreflight" in item] == ["a"]
    snapshot = {"handoffArchive": archive}
    item, = native_handoff_package_inputs(snapshot, graph).values()
    assert (item["stepId"], item["packagePath"]) == ("a", SAME["a"])
    assert archived_package_selector_receipt(snapshot, "group") is None
    if case != "missing-proof":
        assert archived_package_selector_receipt(snapshot, "group", "b") is None


def test_pending_batch_has_no_verified_selectors_and_default_ids_follow_the_request():
    messages = _plans()
    fn = messages[0]["tool_calls"][0]["function"]
    args = json.loads(fn["arguments"])
    result = json.loads(messages[1]["content"])
    for number, step in enumerate(args["steps"], 1):
        step.pop("id")
        result["observations"][number - 1]["stepId"] = str(number)
    args["steps"][0]["tool"] = "vrcforge_plan_outfit_import"
    fn["arguments"] = json.dumps(args)
    result["observations"].reverse()
    messages[1]["content"] = json.dumps(result)
    assert not native_handoff_package_selector_archive({"messages": messages[:1]})
    assert not native_package_preflight_evidence(messages[:1])
    assert [(row["stepId"], row["status"]) for row in native_handoff_retained_evidence(messages[:1])] == [
        ("1", "pending"), ("2", "pending")]
    archive = native_handoff_package_selector_archive({"messages": messages})
    _, graph = _compact(messages)
    inputs = native_handoff_package_inputs({"handoffArchive": archive}, graph)
    assert {v["stepId"]: v["packagePath"] for v in inputs.values()} == {"1": SAME["a"], "2": SAME["b"]}


def test_native_handoff_persists_both_preflights_and_original_receipts(tmp_path):
    from agent_native_handoff_blocks import NATIVE_MACHINE_HANDOFF_ID
    from agent_native_history_store import NativeHistoryStore
    from tests.test_native_context_compaction import fixture
    from tests.test_native_model_handoff import _request

    class Replay:
        def compact(self, history, metadata):
            return compact_context(history, summarizer=lambda _: "Summary.", handoff=True, native_narrative=True,
                                   input_mode="native", real_context_limit=metadata["realContextLimit"],
                                   retained_evidence=metadata["_retainedEvidence"],
                                   outstanding_operations=metadata["_outstandingOperations"],
                                   task_inputs=metadata["_handoffTaskInputs"], prior_handoff=metadata["_priorHandoff"],
                                   recovery_history=metadata["_recoveryHistory"],
                                   handoff_archive_indices=metadata["_handoffArchiveIndices"])

    state, planner, _, turn = fixture(Replay(), prior=False, limit=128000, store=NativeHistoryStore(tmp_path))
    request, response = _plans(order="ba")
    state.append_native_assistant("s", binding="b", message=request)
    state.settle_native_call("s", binding="b", call_id="group", content=response["content"])
    state.append_native_assistant("s", binding="b", message={"role": "assistant", "content": "Previewed."})
    state.append_native_user("s", binding="b", input_id="more", message="Continue.")
    with planner.turn_scope.bind({}):
        planner.native_compaction.compact(_request(planner, turn.snapshot()), turn, force=True)
    assert turn.compaction["applied"]
    snapshot = turn.handoff_snapshot()
    graph = parse_handoff_graph(snapshot["handoffArchive"][NATIVE_MACHINE_HANDOFF_ID]["text"])
    assert graph
    inputs = native_handoff_package_inputs(snapshot, graph)
    assert {v["stepId"]: v["packagePath"] for v in inputs.values()} == SAME
    original = lookup_native_handoff_receipt(snapshot, "group")
    for key in SAME:
        assert batch_member(original, "group", key)["actionId"] == "plan-" + key


def test_repeated_scope_uses_latest_disposition_and_preserves_previous_preflight():
    from agent_handoff_folding import pack_native_handoff, settled_operation_rows
    from agent_handoff_graph import serialize_handoff_graph
    from backend.agent.handoff_reads import archived_operation

    archive = {}

    def pack(call_id, blocked, prior=None):
        messages = _plans(modern=True, order="ba")
        messages[0]["tool_calls"][0]["id"] = messages[1]["tool_call_id"] = call_id
        result = json.loads(messages[1]["content"])
        for observation in result["observations"]:
            if observation["stepId"] == blocked:
                observation["packageImportPreflight"].update(readyForImport=False, blockingIssueCount=1)
        messages[1]["content"] = json.dumps(result)
        archive.update(native_handoff_package_selector_archive({"messages": messages}))
        _, graph = _compact(messages, prior)
        return pack_native_handoff(serialize_handoff_graph(graph), archive)

    def read(summary):
        graph = parse_handoff_graph(summary)
        index, = [node for node in graph["nodes"].values() if node.get("settledOperationIndex")]
        proofs = [archived_operation(archive, row["id"], row["messageId"])["packagePreflight"]
                  for row in settled_operation_rows(index)]
        inputs = native_handoff_package_inputs({"handoffArchive": archive}, graph)
        return ({proof["stepId"]: (proof["receiptId"], proof["ready"]) for proof in proofs},
                [(value["receiptId"], value["stepId"], value["packagePath"]) for value in inputs.values()])

    first = pack("first", "b")
    second = pack("second", "a", first)
    assert read(second) == ({"a": ("second", False), "b": ("second", True)}, [("second", "b", SAME["b"])])
    assert read(first) == ({"a": ("first", True), "b": ("first", False)}, [("first", "a", SAME["a"])])
    before = dict(archive)
    assert pack("second", "a", second) == second
    assert archive == before
