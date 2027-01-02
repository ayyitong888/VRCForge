"""Regression shapes from the single-curve transaction and its later read-only preview."""
import pytest

from agent_task_loop import AgentTaskLoop
from backend.host.gateway import AgentGateway
from backend.unity.batch_members import verify_curves


CLIP = {"clipPath": "Assets/Test.anim", "assetGuid": "a" * 32}
CURVE = {"keys": [{"time": 0.0, "value": 10.0}]}
BINDING = {"bindingPath": "Body", "componentType": "Renderer", "propertyName": "weight"}
READ = {**CLIP, "persisted": True, "fileDigest": "b" * 64, "keyCount": 1, "curve": CURVE}
MEMBER = {"arguments": {"previewClips": [CLIP]}}


@pytest.mark.parametrize("action,fields", [
    ("set_curve", {"curve": CURVE}),
    ("delete_curve", {"curve": None, "keyCount": 0}),
    ("set_curve", {"curves": [CURVE]}),
])
def test_persisted_curve_shapes(action, fields):
    row = {**CLIP, "fileDigest": READ["fileDigest"], **fields}
    read = {"persisted": True, **({"clips": [row]} if "curves" in row else row)}
    result = verify_curves(MEMBER, {"action": action, "verified": True, "persistedReadback": True, "readback": read})
    assert result["persistedFiles"] == {CLIP["clipPath"]: READ["fileDigest"]}


@pytest.mark.parametrize("changes", [
    {"assetGuid": "c" * 32}, {"clipPath": "Assets/Other.anim"}, {"fileDigest": ""},
    {"curve": None, "keyCount": 0}, {"curves": "invalid"}, {"curves": []}, {},
])
def test_curve_requires_identity_version_and_observed_value(changes):
    row = {**READ, **changes}
    if "curves" in changes or not changes:
        del row["curve"]
    with pytest.raises(ValueError):
        verify_curves(MEMBER, {"action": "set_curve", "verified": True, "persistedReadback": True, "readback": row})


@pytest.fixture
def incident(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    owner = {"sessionId": "chat", "clientTurnId": "client", "turnId": "turn", "projectRoot": str(tmp_path)}
    gateway.runtime_sessions.set_stream_context(owner)
    member = {"id": "1", "writes": [CLIP["clipPath"]], "preview": {"clipFiles": [CLIP], "plan": BINDING}}
    gateway.checkpoint_recovery._append_apply_recovery_entry({
        "id": "incident", "status": "unknown", "executionId": "exec", "targetTool": "vrcforge_execute_transaction",
        "createdAt": "2026-01-01T01:00:00Z", "sessionId": "chat", "projectRoot": str(tmp_path),
        "affectedTargets": ["vrcforge_execute_transaction"],
        "transactionOperation": {"terminal": True, "scope": {"diff": [member]},
                                 "current": {"id": "1", "readback": READ, "persistedReadback": True}},
    })
    loop = AgentTaskLoop("Apply changes")
    loop.record_action(kind="write", tool="vrcforge_execute_transaction", arguments={}, raw_result={},
                       action_id="original", outcome={"status": "unknown", "executionId": "exec"})
    return gateway, owner, loop


def observe(gateway, owner, result, *, live=False, **changes):
    payload = {"actionId": "observation", "tool": "vrcforge_preview_write_animation_curve", "effect": "read",
               "status": "ok", "startedAt": "2026-01-01T01:00:01Z", **changes}
    gateway.runtime_runs.append({
        **owner, "event": "runtime_turn_timeline_event", "chatToolStep": {"index": 0, "callEventId": "call"},
        "timelineEvent": {"kind": "tool_result", "id": "result", "payload": payload},
    })
    steps = [{"actionId": payload["actionId"], "tool": payload["tool"], "status": "executed", "result": result}]
    if live:
        gateway.runtime_sessions.begin_turn(session_id="chat", client_turn_id="client", turn_id="turn")
        gateway.runtime_sessions.bind_live_tool_steps("chat", "client", "turn", steps)
    else:
        gateway.runtime_runs.append({**owner, "event": "runtime_turn_completed", "steps": steps})


def resolve(gateway, loop, **params):
    reply = gateway.checkpoint_recovery.resolve_interrupted_apply_recovery({
        "recoveryId": "incident", "note": "I checked it", **params,
    })
    for notice in gateway.approval_transactions.consume_settled_recovery_notices(session_id="chat"):
        loop.reconcile_write_notice(notice)
    return reply["recovery"]


def preview(**clip):
    return {"ok": True, "preview": True, "clipFiles": [{**CLIP, "previewCurves": [CURVE], **clip}],
            "plan": [BINDING]}


@pytest.mark.parametrize("live", [True, False])
def test_evidence_closes_original_execution_and_stops_inheritance(incident, live):
    gateway, owner, loop = incident
    observe(gateway, owner, preview(), live=live)
    record = resolve(gateway, loop, disposition="confirmed_applied", evidenceActionIds=["observation"])
    assert record["status"] == "verified_by_evidence" and record["autoReconcileStatus"] == "done"
    assert record["evidenceActionIds"] == ["observation"]
    assert record["readback"]["evidenceReadback"]["observation"]["clipFiles"][0]["previewCurves"] == [CURVE]
    assert loop.completed_action_ids() == ["original"]
    assert not loop.pending_receipts()
    assert loop.gate_terminal({"nextStep": "done"})["nextStep"] == "done"


@pytest.mark.parametrize("fault", [
    "dismiss", "forged", "before", "failed", "write", "session", "project", "target", "guid", "curve", "binding",
])
def test_unverified_observations_cannot_settle(incident, fault):
    gateway, owner, loop = incident
    event = {"before": {"startedAt": "2026-01-01T00:59:59Z"}, "write": {"effect": "write"},
             "failed": {"status": "failed"}}.get(fault, {})
    scope = {"session": {"sessionId": "other"}, "project": {"projectRoot": owner["projectRoot"] + "-other"}}
    clip = {"target": {"clipPath": "Assets/Other.anim"}, "guid": {"assetGuid": "d" * 32},
            "curve": {"previewCurves": [None]}}.get(fault, {})
    result = preview(**clip)
    if fault == "binding":
        result["plan"] = [{**BINDING, "propertyName": "another"}]
    observe(gateway, {**owner, **scope.get(fault, {})}, result, **event)
    ids = ["observation", "invented"] if fault == "forged" else ["observation"]
    params = {} if fault == "dismiss" else {"disposition": "confirmed_applied", "evidenceActionIds": ids}
    record = resolve(gateway, loop, **params)
    assert record["status"] == "dismissed"
    assert loop.pending_receipts()[0]["status"] == "unknown"


@pytest.mark.parametrize("result", [
    {"path": CLIP["clipPath"], "matches": [], "hasMore": False},
    {"assetPath": CLIP["clipPath"], "guid": CLIP["assetGuid"], "type": "AnimationClip"},
])
def test_locating_the_file_does_not_confirm_the_curve(incident, result):
    gateway, owner, loop = incident
    observe(gateway, owner, result, tool="inspect")
    record = resolve(gateway, loop, disposition="confirmed_applied", evidenceActionIds=["observation"])
    assert record["status"] == "dismissed"
    assert loop.pending_receipts()[0]["status"] == "unknown"


def test_all_targets_must_be_observed_and_not_applied_is_a_failure(incident):
    gateway, owner, loop = incident
    service = gateway.checkpoint_recovery
    service._append_apply_recovery_entry({"id": "incident", "targetTool": "update", "transactionOperation": {},
                                          "affectedTargets": ["Assets/A", "Assets/B"]})
    loop.record_action(kind="write", tool="update", arguments={}, raw_result={}, action_id="second",
                       outcome={"status": "unknown", "executionId": "exec"})
    for name in ("A", "B"):
        observe(gateway, {**owner, "turnId": name}, {"readback": {"assetPath": "Assets/" + name, "applied": False}},
                actionId=name, tool="inspect", status="done")
    params = {"disposition": "confirmed_not_applied"}
    assert resolve(gateway, loop, **params, evidenceActionIds=["A"])["status"] == "dismissed"
    record = resolve(gateway, loop, **params, evidenceActionIds=["A", "B"])
    assert record["autoReconcileStatus"] == "not_executed"
    assert {a["actionId"]: a["status"] for a in loop.snapshot()["actions"]} == {"original": "unknown", "second": "failed"}
