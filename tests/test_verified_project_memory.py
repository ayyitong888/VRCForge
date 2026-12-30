from tests.compaction_fixture import make_compactor
import json
from types import SimpleNamespace

from backend.agent.contracts import PlannerModelResult
from backend.host.gateway import AgentGateway
from agent_memory_store import AGENT_MEMORY_SCHEMA, project_memory_is_default_safe
from agent_receipt_facts import extract_receipt_facts
from agent_runtime_session_state import NATIVE_RUNTIME_STATE_PREFIX
from context_compaction import (
    NATIVE_TRANSACTION_PREFIX, PROJECT_ASSET_PATH, PROJECT_AVATAR_ASSET_BINDING, PROJECT_VERIFIED_PREREQUISITE,
    compact_context, project_memory_evidence,
)
from backend.context.instructions import _runtime_memory_context_lines
from tests.test_native_call_batch import batch
from tests.test_native_context_compaction import fixture
from tests.test_native_model_handoff import _request
from tests.test_native_runtime_gateway import call, run, setup_gateway


def _handles(rows):
    return [{key: row[key] for key in ("kind", "key", "receiptId")} for row in rows]


def test_project_evidence_keeps_batch_ownership_through_native_compaction(tmp_path):
    tool = "vrcforge_get_asset_info"
    reads = [{"tool": tool, "receiptId": "proof", "stepId": name, "status": "ok",
              "result": {"assetPath": f"Assets/{name}.prefab"}} for name in ("left", "right")]
    group = {"tool": "vrcforge_execute_transaction", "receiptId": "proof", "stepIds": ["paint", "trim"],
             "outcome": {"status": "failed", "rootCause": {"confirmed": True, "category": "dependency",
                         "targetPath": "Assets/Dress.prefab", "requiredPath": "Assets/Main.mat"}}}
    direct = project_memory_evidence([*reads, group])
    assert [(r["receiptId"], r.get("stepId"), r.get("stepIds")) for r in direct] == [
        ("proof", "left", None), ("proof", "right", None), ("proof", None, ["paint", "trim"])]

    request = batch(*({"id": r["stepId"], "tool": tool, "arguments": r["result"]} for r in reversed(reads)),
                    call_id="proof")
    rows = [{"runtimeTool": tool, "stepId": r["stepId"], "status": "ok", "structuredEvidence": {"data": r["result"]}}
            for r in reads]
    result = {"role": "tool", "tool_call_id": "proof", "content": json.dumps({
        "batch": {"count": len(reads), "notExecuted": []}, "observations": rows})}
    history = [{"role": "tool", "text": NATIVE_TRANSACTION_PREFIX + json.dumps([request, result])}]

    def summarize(prompt):
        evidence = json.loads(prompt.split("\nMEMORY_EVIDENCE=", 1)[1])
        return {"reply": "Inspected both prefabs.", "memoryCandidates": _handles(evidence)}

    compacted = compact_context(history, handoff=True, native_narrative=True, project_root=str(tmp_path),
                                capture_project_memory=True, summarizer=summarize)
    assert compacted["_memoryEvidence"] == direct[:len(reads)]
    assert compacted["memoryCandidates"] == _handles(compacted["_memoryEvidence"])


def test_project_memory_uses_only_supplied_steps_and_replaces_old_receipt(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    project = str(tmp_path)
    store = gateway.memory.store
    fact = {"receiptId": "proof", "kind": "project_fact", "key": "asset", "evidenceType": PROJECT_ASSET_PATH,
            "text": "Verified project prefab: `Assets/Item.prefab`."}
    handle, = _handles([fact])
    assert not store.admit_project_memories(project, [{**handle, "stepId": "invented"}], [fact])
    for selector, path in [({"stepIds": ["paint", "trim"]}, "Item"), ({"stepId": "read"}, "item"), ({}, "ITEM")]:
        supplied = {**fact, **selector, "text": fact["text"].replace("Item", path)}
        gateway.memory_access.admit_verified_project_memory(project, [handle], [supplied])
        row, = gateway.memory.list(project_root=project)["memories"]
        assert row["receiptId"] == "proof" and row["text"] == supplied["text"]
        assert {k: row[k] for k in ("stepId", "stepIds") if k in row} == selector


def _append_package_receipt(state, receipt_id, action_id, data, *, failed=False, corrects=None):
    action = {"action": "correct", "correction_for_action_id": corrects} if corrects else {}
    name = "vrcforge_runtime_action" if corrects else "call_tool"
    args = {**action, "tool": "vrcforge_inspect_outfit_package", "arguments": {}}
    state.append_native_assistant("s", binding="b", message={"role": "assistant", "tool_calls": [
        {"id": receipt_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]})
    state.settle_native_call("s", binding="b", call_id=receipt_id, content=json.dumps({"observations": [{
        "runtimeTool": "vrcforge_inspect_outfit_package", "actionId": action_id,
        "outcome": {"status": "failed" if failed else "ok"},
        "observation": "Package inventory " * 520 + "; structuredEvidence=" + json.dumps({"data": data}, ensure_ascii=False),
    }]}))


def test_compaction_admits_exact_receipts_after_snapshot_commit_without_second_provider_call(tmp_path, monkeypatch):
    from backend.host import composition as dashboard

    project_root = str(tmp_path)
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    monkeypatch.setattr(dashboard, "AGENT_GATEWAY", gateway)
    calls = []

    class Model:
        def plan(self, prompt, *, _purpose, **_):
            assert _purpose == "summary"
            rows = json.loads(prompt.split("\nMEMORY_EVIDENCE=", 1)[1])
            calls.append(rows)
            # A matching-looking model claim backed only by a fictional ID is discarded by the store.
            return PlannerModelResult(finish_reason="stop", text=json.dumps({"reply": "Package verified.",
                "memoryCandidates": [*_handles(rows), {"kind": "project_fact", "key": rows[0]["key"], "receiptId": "fiction"}]}))

    config = SimpleNamespace(provider="openai", model="fixture", base_url="", api_type="", api_key="fixture")
    compactor = make_compactor(SimpleNamespace(current_config=lambda: config), Model(), gateway)
    state, planner, _, turn = fixture(compactor, prior=False, limit=32_000)

    def compact():
        with planner.turn_scope.bind({}):
            request = _request(planner, turn.snapshot())
            row = request["messages"][-1]
            payload = json.loads(row["content"][len(NATIVE_RUNTIME_STATE_PREFIX):])
            row["content"] = NATIVE_RUNTIME_STATE_PREFIX + json.dumps({**payload, "projectPath": project_root})
            planner.native_compaction.compact(request, turn, force=True)
        assert turn.compaction["applied"] is True, turn.compaction

    old_path = "D:/Fixture Assets/晚礼服.unitypackage"
    new_path = "D:/Fixture  Archive/晚礼服.unitypackage"
    _append_package_receipt(state, "failed-call", "failed-action",
                            {"ok": False, "source": {"type": "missing"}}, failed=True)
    _append_package_receipt(state, "verified-call", "verified-action",
                            {"ok": True, "source": {"type": "unitypackage", "path": old_path}}, corrects="failed-action")
    state.append_native_assistant("s", binding="b", message={"role": "assistant", "content": "Verified the source."})
    compact()
    assert len(calls) == 1
    first = gateway.memory.store.list(project_root=project_root)
    assert {row["kind"] for row in first} == {"project_fact", "pitfall_lesson"}
    assert all(old_path in row["text"] and row["receiptId"] == "verified-call" for row in first)
    assert not gateway.memory.store.list(project_root=str(tmp_path / "other"))
    fact_id = next(row["memoryId"] for row in first if row["kind"] == "project_fact")

    state.append_native_user("s", binding="b", message="Recheck the source at its new location.")
    _append_package_receipt(state, "new-call", "new-action",
                            {"ok": True, "source": {"type": "unitypackage", "path": new_path}})
    state.append_native_assistant("s", binding="b", message={"role": "assistant", "content": "Verified the new source."})
    compact()
    assert len(calls) == 2
    facts = [row for row in gateway.memory.store.list(project_root=project_root) if row["kind"] == "project_fact"]
    assert len(facts) == 2
    assert any(row["memoryId"] == fact_id and old_path in row["text"] for row in facts)
    assert any(row["memoryId"] != fact_id and new_path in row["text"] for row in facts)
    observe = gateway.turns.runtime_observe("another-session", project_root)
    quoted = "\n".join(_runtime_memory_context_lines(observe))
    assert new_path not in quoted and old_path not in quoted
    explicit = gateway.memory.list(project_root=project_root, scope="project")
    assert all(any(path in row["text"] for row in explicit["memories"]) for path in (old_path, new_path))


def test_store_rejects_pending_guesses_untrusted_handles_and_does_not_append_duplicates(tmp_path):
    store = AgentGateway(tmp_path / "config.json", tmp_path / "audit").memory.store
    assert not project_memory_evidence([{"tool": "vrcforge_get_asset_info", "receiptId": "pending-read",
        "outcome": {"status": "ok"}, "result": {"status": "pending", "completionKnown": False,
                                                "assetPath": "Assets/Unconfirmed.prefab"}}])
    evidence = [
        {"receiptId": "r1", "kind": "project_fact", "evidenceType": PROJECT_ASSET_PATH,
         "key": "prefab", "text": "Verified project prefab: `Assets/Original.prefab`."},
        {"receiptId": "r2", "kind": "project_fact", "evidenceType": PROJECT_ASSET_PATH,
         "key": "draft", "text": "等待用户确认"},
        {"receiptId": "r3", "kind": "project_fact", "evidenceType": PROJECT_ASSET_PATH,
         "key": "window", "text": "windowHandle=1 screenshotId=temporary"},
    ]
    first, second, third = _handles(evidence)
    malformed = [None, {"kind": "project_fact", "key": "prefab"},
                 {**first, "receiptId": "fabricated"}, {**first, "status": "pending"},
                 {**first, "text": "Prefab: Assets/Hallucinated.prefab"}, second, third]
    assert not store.admit_project_memories(str(tmp_path), malformed, evidence)
    assert store.list(project_root=str(tmp_path)) == []
    assert len(store.admit_project_memories(str(tmp_path), [first], evidence)) == 1
    size = store.log_path.stat().st_size
    assert not store.admit_project_memories(str(tmp_path), [first], evidence)
    assert size == store.log_path.stat().st_size

    pending_path_evidence = [
        {"receiptId": "r4", "kind": "project_fact", "evidenceType": PROJECT_ASSET_PATH, "key": "pending-path",
         "text": "Verified project prefab: `Assets/Pending/Outfit.prefab`."},
    ]
    admitted = store.admit_project_memories(str(tmp_path), _handles(pending_path_evidence), pending_path_evidence)
    assert len(admitted) == 1 and admitted[0]["text"] == "Verified project prefab: `Assets/Pending/Outfit.prefab`."


def test_terminal_runtime_saves_verified_prefab_without_an_extra_model_request(tmp_path):
    tool = "vrcforge_get_asset_info"
    path = "Assets/Avatar/Primary.prefab"
    gateway, model, _ = setup_gateway(tmp_path, [
        call("asset-read", tool, {"assetPath": path}), {"role": "assistant", "content": "Read the prefab."},
    ])
    gateway.register_tool(tool, "When to use: read a prefab. When NOT to use: writing.", "read/debug",
                          lambda _: {"ok": True, "assetPath": path, "isPrefab": True}, write=False)
    response = run(gateway, tmp_path, message="Read the primary prefab.")
    assert len(model.requests) == 2, response
    [row] = gateway.memory.store.list(project_root=str(tmp_path))
    assert row["kind"] == "project_fact" and row["receiptId"] == "asset-read" and path in row["text"]
    [run_receipt] = gateway.runtime_runs.list_runs(limit=1, session_id="native-session", project_root=str(tmp_path))["runs"]
    assert run_receipt["memoryCandidates"][0]["receiptId"] == "asset-read"


def test_avatar_descriptor_asset_bindings_recall_only_exact_read_structure(tmp_path):
    tool = "vrcforge_read_avatar_descriptor"
    selection = "Avatar/Root"
    menu_path = "Packages/com.example.avatar/Menu.asset"
    parameters_path = "Assets/Avatar/Parameters.asset"
    readback = {"ok": True, "avatarPath": selection, "expressionsMenuPath": menu_path,
                "expressionParametersPath": parameters_path,
                "customEyeLookSettings": {"eyelidsBlendshapes": ["StyleSlider=0.0"]}}
    gateway, _, _ = setup_gateway(tmp_path, [
        call("descriptor-read", tool, {"avatarPath": selection}),
        {"role": "assistant", "content": "Read the descriptor assets."},
    ])
    gateway.register_tool(tool, "When to use: inspect the descriptor. When NOT to use: change it.",
                          "read/debug", lambda _: readback, write=False)
    run(gateway, tmp_path, message="Which assets are bound to the avatar descriptor?")
    project = str(tmp_path)
    bindings = gateway.memory.store.list(project_root=project, default_context_only=True)
    assert {row["receiptId"] for row in bindings} == {"descriptor-read"}
    assert {row["evidenceType"] for row in bindings} == {PROJECT_AVATAR_ASSET_BINDING}
    quoted = "\n".join(_runtime_memory_context_lines(gateway.turns.runtime_observe("another-session", project)))
    assert selection not in quoted and menu_path not in quoted and parameters_path not in quoted
    read = "\n".join(row["text"] for row in gateway.memory.list(project_root=project)["memories"])
    assert selection in read and menu_path in read and parameters_path in read
    assert "StyleSlider" not in quoted
    assert not project_memory_evidence([{"tool": "vrcforge_write_avatar_descriptor", "receiptId": "styled-written",
                                        "outcome": {"status": "done"}, "result": readback}])


def test_typed_receipt_uses_its_source_even_when_the_display_sentence_changes(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    [fact] = project_memory_evidence([{
        "tool": "vrcforge_get_asset_info", "receiptId": "prefab-read", "outcome": {"status": "ok"},
        "result": {"assetPath": "Assets/Avatar.prefab"},
    }])
    fact["text"] = "The avatar prefab is located at `Assets/Avatar.prefab`."
    root = str(tmp_path)
    store = gateway.memory.store
    assert store.admit_project_memories(root, _handles([fact]), [fact])
    assert store.list(project_root=root, default_context_only=True)[0]["text"] == fact["text"]
    assert fact["text"] not in "\n".join(_runtime_memory_context_lines(gateway.turns.runtime_observe("next", root)))


def test_verified_source_chat_recipes_remain_in_its_handoff_but_not_in_shared_memory():
    write = {"tool": "vrcforge_apply_blendshapes", "receiptId": "blend-receipt", "outcome": {"status": "done", "verification": {"state": "passed"}},
             "result": {"verified": True, "verifiedChanges": [{"verified": True, "rendererPath": "Avatar/Body",
                        "blendshapeName": "Foot_heel2", "actualWeight": 100.0}]}}
    menu = {"tool": "vrcforge_ensure_expression_menu_control", "receiptId": "menu-receipt", "outcome": {"status": "done"},
            "result": {"verified": True, "rootMenuPath": "Assets/Menus/Main.asset", "controlName": "Wardrobe",
                       "parameterName": "Outfit", "controlFloat": 2}}
    steps = [write, menu]
    assert project_memory_evidence(steps) == []
    proof = extract_receipt_facts(steps)
    assert {row["receiptId"] for row in proof} == {"blend-receipt", "menu-receipt"}
    assert "Foot_heel2=100.0" in proof[0]["text"] and "Outfit=2" in proof[1]["text"]


def test_verified_dependency_lesson_and_secret_redaction_preserve_exact_paths(tmp_path):
    path = "D:/Fixture Depot/Material  Pack.unitypackage"
    evidence = project_memory_evidence([{"tool": "vrcforge_import_outfit_package", "receiptId": "failure-allowed",
        "outcome": {"status": "failed", "rootCause": {"confirmed": True, "category": "dependency",
                   "targetPath": "Assets/Dress.prefab", "requiredPath": path}}}])
    assert len(evidence) == 1 and evidence[0]["kind"] == "pitfall_lesson"
    assert evidence[0]["evidenceType"] == PROJECT_VERIFIED_PREREQUISITE
    store = AgentGateway(tmp_path / "config.json", tmp_path / "audit").memory.store
    extra_text = [{**evidence[0], "text": evidence[0]["text"] + " Bearer fixture-secret-value-12345678"}]
    assert store.admit_project_memories(str(tmp_path), _handles(extra_text), extra_text) == []
    assert store.admit_project_memories(str(tmp_path), _handles(evidence), evidence)
    [row] = store.list(project_root=str(tmp_path))
    assert path in row["text"] and "fixture-secret-value" not in row["text"]


def test_existing_receipt_recipes_and_project_preferences_stay_out_of_default_context(tmp_path):
    store = AgentGateway(tmp_path / "config.json", tmp_path / "audit").memory.store
    root = str(tmp_path)

    def legacy(slot, text, *, kind="project_fact", **overrides):
        row = {"schema": AGENT_MEMORY_SCHEMA, "scope": "project", "projectRoot": root,
               "event": "memory_created", "status": "active", "createdAt": f"2026-01-0{slot}T00:00:00+00:00",
               "memoryId": f"mem_project_{slot:024x}", "receiptId": f"receipt-{slot}",
               "source": "verified_project_receipt", "kind": kind, "text": text, **overrides}
        store._append_jsonl(store.log_path, row)
        return row["memoryId"]

    path = legacy(1, "Verified project prefab: `Assets/Avatar/Primary.prefab`.")
    lesson = legacy(2, "Verified prerequisite for `Assets/Avatar/Primary.prefab`: `Assets/Materials/Main.mat`.",
                    kind="pitfall_lesson")
    recipe = legacy(3, "Verified value for `Avatar/Body`: `StyleSlider=0.0`.")
    mixed = legacy(4, "Verified project prefab: `Assets/Avatar/Primary.prefab`. Use the slim look.")
    forged = store.create({"scope": "project", "projectRoot": root, "text": "Prefer the round face.",
                           "source": "verified_project_receipt", "kind": "project_fact",
                           "evidenceType": PROJECT_ASSET_PATH, "receiptId": "fabricated"})["memoryId"]
    malformed = legacy(6, "Verified project prefab: `D:/Imports/NotAnAsset.prefab`.")
    manual = store.create({"scope": "project", "projectRoot": root, "kind": "preference", "text": "Choose taller shoes."})

    all_items = store.list(project_root=root)
    assert {item["memoryId"] for item in all_items} == {path, lesson, recipe, mixed, forged, malformed, manual["memoryId"]}
    assert {item["memoryId"] for item in all_items if project_memory_is_default_safe(item)} == {path, lesson}
    [first] = store.list(project_root=root, limit=1, default_context_only=True)
    assert first["memoryId"] == lesson
