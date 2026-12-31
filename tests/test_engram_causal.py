"""Exact property evidence at the supervised writer and SQLite boundaries."""
from contextlib import closing
import json
import sqlite3
from types import SimpleNamespace

import pytest

from backend.approval import group_execution
from backend.engram.causal_cache import CausalCache, observations, operations
from backend.engram.project import Project
from backend.unity import batch_members, scene


TARGET = "GlobalObjectId_V1-2-0123456789abcdef0123456789abcdef-12-0"
OTHER = TARGET.replace("-12-", "-13-")
OWNER = "UnityEngine.SkinnedMeshRenderer"
VERSION = [OWNER, "adb-version-1", [], []]
PROJECT = "example"
SUCCESS = {"ok": True, "verified": True, "readbackVerified": True, "committed": True}


@pytest.fixture
def store(tmp_path):
    with closing(sqlite3.connect(tmp_path / "corrections.sqlite3")) as db:
        cache = CausalCache()
        cache.load(db)
        yield cache, db


def submit(store, args, receipt, *, version=VERSION, tool="vrcforge_set_property", project=PROJECT):
    cache, db = store
    for field in observations(args, receipt):
        cache.record(db, project, tool, args, receipt, field, version)


def facts(store, args, version=VERSION, project=PROJECT):
    return [fact for target, op, values, typ in operations(args)
            for fact in store[0].lookup(project, "write", target, version, op, typ, values)]


def edit(prop="enabled", target=TARGET, index=0):
    return {"globalObjectId": target, "componentType": OWNER, "componentIndex": index,
            "propertyPath": prop, "value": True}


def failed(args, code="property_mismatch"):
    return {"ok": False, "errorCode": code, "objectId": args["globalObjectId"],
            "property": args["propertyPath"], "type": OWNER}


def writer_result(monkeypatch, args, *, wire_error=None, **data):
    payload = {**SUCCESS, "action": "set_property", "componentType": OWNER, "componentIndex": 0,
               "inMemoryReadback": True, "scenePath": "Assets/Scene.unity", **data}
    monkeypatch.setattr(scene, "load_dashboard_settings", lambda _: None, raising=False)
    monkeypatch.setattr(scene, "emit_log", lambda *a: None, raising=False)
    monkeypatch.setattr(scene, "invoke_unity_mcp", lambda *a, **kw: scene.backend_values.McpResult(
        exit_code=0, stdout="ok", stderr="", payload=wire_error or {"data": payload}))
    return scene.set_component_property_sync(args)


def test_single_writer_error_then_multiple_fields_overwrite_only_matching_component(store, monkeypatch):
    one, two = edit(), edit("weight")
    failed_write = writer_result(monkeypatch, one, wire_error={"structuredContent": {
        "success": False, "code": "component_property_failed_after_mutation",
        "data": {"action": "set_property", "committed": False, "commitState": "rolled_back"}}})
    submit(store, one, failed_write)
    assert facts(store, one) == [{"property": "enabled", "unresolved": True,
                                 "errorCode": "component_property_failed_after_mutation"}]
    assert not facts(store, edit(index=1))
    assert not facts(store, edit(target=OTHER))
    assert not facts(store, one, project="another")
    submit(store, one, failed(one))
    submit(store, two, failed(two))
    args = {"globalObjectId": TARGET, "componentType": OWNER,
            "changes": [{"propertyPath": "enabled", "value": False}, {"propertyPath": "weight", "value": 0}]}
    result = writer_result(monkeypatch, args, changes=[
        {"propertyPath": "enabled", "before": True, "after": False},
        {"propertyPath": "weight", "before": 10, "after": 0},
    ])
    submit(store, args, {**result, "readbackVerified": False})
    assert all(f.get("unresolved") for f in facts(store, one))
    submit(store, args, result)
    assert len(facts(store, one)) == 2
    assert all(f["verifiedFix"]["value"] is False for f in facts(store, one))
    assert facts(store, two)[0]["verifiedFix"]["value"] == 0
    submit(store, one, writer_result(monkeypatch, one, propertyPath="enabled", after=True))
    assert all(f["verifiedFix"]["value"] is True for f in facts(store, one))


def test_readback_wrong_component_or_wrong_property_does_not_replace_failure(store, monkeypatch):
    args = edit()
    submit(store, args, failed(args))
    result = writer_result(monkeypatch, args, propertyPath="enabled", after=False, componentIndex=1)
    submit(store, args, result)
    assert facts(store, args)[0]["unresolved"]
    good = writer_result(monkeypatch, args, propertyPath="enabled", after=False)
    submit(store, args, {**good, "readback": {**good["readback"], "propertyPath": "other"}})
    assert facts(store, args)[0]["unresolved"]
    submit(store, args, good)
    assert facts(store, args)[0]["verifiedFix"]["value"] is False


def test_supervised_member_resolves_only_bound_renderer_and_verified_weight(tmp_path, monkeypatch):
    change = {"rendererPath": "Avatar/Face", "blendshapeName": "Smile", "targetWeight": 0}
    root = {"globalObjectId": OTHER, "ok": True, "hierarchyPathCount": 1,
            "gameObjectPath": "Avatar/Face", "scenePath": "Assets/Scene.unity"}
    monkeypatch.setattr(scene, "get_gameobject_sync", lambda args: root)
    call = {"avatarPath": "Avatar", "adjustments": [change]}
    handler = SimpleNamespace(approved_execution_plan_builder=lambda args: [("apply", call)])
    member = batch_members.blendshapes(handler, {"projectPath": PROJECT}, lambda h, a, p: (a, {}), [])
    member.update(id="blend", tool="vrcforge_apply_blendshapes")
    args = {"_authoring": {"members": [member]}}
    original = {"steps": [{"op": "blend", "args": {"target": TARGET, "name": "Smile", "weight": 80}}]}
    proof = batch_members.verify_blendshapes(member, {
        "ok": True, "appliedAdjustments": [change],
        "verifiedChanges": [{**change, "verified": True, "actualWeight": 0}]})
    row = {"id": "blend", "tool": member["tool"], "readback": proof, "persistence": "memory",
           "outputs": {}, "changed": True}
    monkeypatch.setattr(group_execution.transaction_recovery, "commit_supervised", lambda *a: {})
    result = group_execution._committed(SimpleNamespace(checkpoint=None), {}, {
        "receipts": [row], "scope": {"saveScene": False}, "executionId": "execution"})
    tool = "vrcforge_execute_transaction"
    renderer = dict(id="121", goid=TARGET, scene=True, type=OWNER, watch=[], assets=[], dirty=0, issues=[],
                    gameObjectPath="Avatar/Face", scenePath=root["scenePath"], edges=[])
    obj = dict(renderer, id="122", goid=OTHER, type="UnityEngine.GameObject",
               edges=[["component", TARGET, OWNER, "121"]])
    with closing(Project(PROJECT, tmp_path / "graph.sqlite3")) as project:
        project.put(renderer)
        project.put(obj)
        project.bindings.build(project.nodes, [obj, renderer])
        project.stale, project.cursor = False, {"session": "editor"}
        for code in ("property_mismatch", "readback_failed"):
            project.outcome(tool, original, {"ok": False, "errorCode": code, "fieldObservations": [
                {"objectId": TARGET, "operation": "blend", "type": OWNER, "property": "Smile"}]}, None)
        signatures = project.signatures(args)
        wrong = {**result, "readback": {"members": [{**row, "tool": "another"}]}}
        project.outcome(tool, args, wrong, signatures)
        project.outcome(tool, args, {**result, "ok": False, "errorCode": "group_failed", "committed": False},
                        signatures)
        facts_before = project.warnings(args, tool)[0]["facts"]
        assert {f["errorCode"] for f in facts_before} == {"property_mismatch", "readback_failed"}
        assert all(f.get("unresolved") for f in facts_before)
        project.outcome(tool, args, result, signatures)
        assert all(f["historicalReadbackVerified"] for f in project.warnings(original, tool)[0]["facts"])
        assert [json.loads(fix)["value"] for fix, in project.db.execute("SELECT fix FROM corrections")] == [0, 0]
        assert member["preview"]["identities"] == {"Avatar/Face": OTHER}


def test_dependency_expires_only_changed_versions_and_survives_reopen(store, tmp_path):
    cache, db = store
    new_version = [OWNER, "adb-version-2", [], []]
    old, current, other = edit(), edit("weight"), edit(target=OTHER)
    submit(store, old, failed(old))
    submit(store, current, failed(current), version=new_version)
    submit(store, other, failed(other))
    cache.expire(db, PROJECT, TARGET, new_version[1])
    assert not facts(store, old)
    assert facts(store, current, new_version)[0]["unresolved"]
    with closing(sqlite3.connect(tmp_path / "corrections.sqlite3")) as reopened:
        loaded = CausalCache()
        loaded.load(reopened)
        assert not facts((loaded, reopened), old)
        assert facts((loaded, reopened), current, new_version)[0]["unresolved"]
        assert facts((loaded, reopened), other)[0]["unresolved"]


@pytest.mark.parametrize("operation", ["record", "expire"])
def test_cache_mutation_never_commits_the_callers_asset_transaction(store, operation):
    cache, db = store
    args = edit()
    submit(store, args, failed(args))
    db.execute("CREATE TABLE files(path TEXT)")
    db.execute("INSERT INTO files VALUES ('Assets/Changed.asset')")
    if operation == "record":
        submit(store, args, {**SUCCESS, "objectId": TARGET, "property": "enabled", "readback": {"enabled": False}})
    else:
        cache.expire(db, PROJECT, TARGET, "adb-version-2")
    db.rollback()
    assert db.execute("SELECT path FROM files").fetchall() == []
    assert facts(store, args)[0]["unresolved"]


def test_rejected_single_property_uses_bound_details_not_other_fields(store, monkeypatch):
    args = edit()
    details = {"action": "set_property", "componentIndex": 0, "componentType": OWNER, "propertyPath": "enabled"}
    wire = {"structuredContent": {"success": False, "code": "component_property_rejected_before_mutation",
                                  "data": {"details": details, "committed": False, "mutationStarted": False}}}
    result = writer_result(monkeypatch, args, wire_error=wire)
    submit(store, edit("weight"), result)
    assert not facts(store, edit("weight"))
    submit(store, args, result)
    assert facts(store, args)[0]["unresolved"]


def test_verified_private_value_evicts_failure_without_storing_text(store, monkeypatch):
    args = edit("displayName")
    submit(store, args, failed(args))
    submit(store, args, writer_result(monkeypatch, args, propertyPath="displayName", after="private user value"))
    assert not facts(store, args)
    assert store[1].execute("SELECT fix FROM corrections").fetchall() == []


def test_transaction_field_receipt_is_verified_only_after_checkpoint_commit(monkeypatch):
    from backend.approval import transaction_recovery
    from backend.unity import transaction

    scope = {"existing": ["Assets/A.unity", "Assets/A.unity.meta"], "absent": [], "scene": "Assets/A.unity"}
    steps = [{"id": "weight", "op": "blend", "args": {"target": TARGET, "name": "Smile", "weight": 0}}]
    receipt = dict(ok=True, mutationStarted=True, verified=True, changed=True, sceneSaved=True,
                   verifiedSteps=["weight"], stepsCompleted=1, persistedFiles={p: "observed" for p in scope["existing"]},
                   fieldObservations=[{"objectId": TARGET, "property": "Smile", "operation": "blend",
                                       "type": OWNER, "readback": {"Smile": 0}}])
    assert "committed" not in transaction.group_result(receipt, steps, scope=scope)
    recovery = {"transactionOperation": {"steps": steps, "scope": scope, "executionId": "exec"}}
    def unavailable(*args):
        raise ValueError("post-state did not match")
    monkeypatch.setattr(transaction_recovery, "_commit", unavailable)
    rejected = transaction_recovery.observe(None, recovery, receipt, True)
    assert not rejected.get("readbackVerified") and not rejected.get("committed")
    monkeypatch.setattr(transaction_recovery, "_commit", lambda *args: {"id": "confirmed"})
    result = transaction_recovery.observe(None, recovery, receipt, True)
    assert result["readbackVerified"] and result["committed"]
    assert result["fieldObservations"] == receipt["fieldObservations"]
