import json
from types import SimpleNamespace

from agent_gateway import AgentGateway
from agent_runtime_session_state import NATIVE_RUNTIME_STATE_PREFIX
from context_compaction import project_memory_evidence
from runtime_planner_service import _runtime_memory_context_lines
from tests.test_native_context_compaction import fixture
from tests.test_native_model_handoff import _request
from tests.test_native_runtime_gateway import call, run, setup_gateway


def _handles(rows):
    return [{key: row[key] for key in ("kind", "key", "receiptId")} for row in rows]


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
    import dashboard_server as dashboard

    project_root = str(tmp_path)
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    monkeypatch.setattr(dashboard, "AGENT_GATEWAY", gateway)
    calls = []

    class Model:
        def plan(self, prompt, **_):
            rows = json.loads(prompt.split("\nMEMORY_EVIDENCE=", 1)[1])
            calls.append(rows)
            # A matching-looking model claim backed only by a fictional ID is discarded by the store.
            return SimpleNamespace(text=json.dumps({"reply": "Package verified.",
                "memoryCandidates": [*_handles(rows), {"kind": "project_fact", "key": rows[0]["key"], "receiptId": "fiction"}]}))

    config = SimpleNamespace(provider="openai", model="fixture", base_url="", api_type="", api_key="fixture")
    compactor = dashboard._RuntimePlannerCompactor(SimpleNamespace(current_config=lambda: config), Model())
    state, planner, _, turn = fixture(compactor, prior=False, limit=32_000)

    def compact():
        with planner.bind_turn({}):
            request = _request(planner, turn.snapshot())
            row = request["messages"][-1]
            payload = json.loads(row["content"][len(NATIVE_RUNTIME_STATE_PREFIX):])
            row["content"] = NATIVE_RUNTIME_STATE_PREFIX + json.dumps({**payload, "projectPath": project_root})
            planner.maybe_compact_native_context(request, turn, force=True)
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
    first = gateway.agent_memory_store.list(project_root=project_root)
    assert {row["kind"] for row in first} == {"project_fact", "pitfall_lesson"}
    assert all(old_path in row["text"] and row["receiptId"] == "verified-call" for row in first)
    assert not gateway.agent_memory_store.list(project_root=str(tmp_path / "other"))
    fact_id = next(row["memoryId"] for row in first if row["kind"] == "project_fact")

    state.append_native_user("s", binding="b", message="Recheck the source at its new location.")
    _append_package_receipt(state, "new-call", "new-action",
                            {"ok": True, "source": {"type": "unitypackage", "path": new_path}})
    state.append_native_assistant("s", binding="b", message={"role": "assistant", "content": "Verified the new source."})
    compact()
    assert len(calls) == 2
    facts = [row for row in gateway.agent_memory_store.list(project_root=project_root) if row["kind"] == "project_fact"]
    assert len(facts) == 2
    assert any(row["memoryId"] == fact_id and old_path in row["text"] for row in facts)
    assert any(row["memoryId"] != fact_id and new_path in row["text"] for row in facts)
    observe = gateway.runtime_observe("another-session", project_root)
    quoted = "\n".join(_runtime_memory_context_lines(observe))
    assert new_path in quoted and "before any asset write" in quoted


def test_store_rejects_pending_guesses_untrusted_handles_and_does_not_append_duplicates(tmp_path):
    store = AgentGateway(tmp_path / "config.json", tmp_path / "audit").agent_memory_store
    assert not project_memory_evidence([{"tool": "vrcforge_get_asset_info", "receiptId": "pending-read",
        "outcome": {"status": "ok"}, "result": {"status": "pending", "completionKnown": False,
                                                "assetPath": "Assets/Unconfirmed.prefab"}}])
    evidence = [
        {"receiptId": "r1", "kind": "project_fact", "key": "prefab", "text": "Prefab: `Assets/Original.prefab`"},
        {"receiptId": "r2", "kind": "project_fact", "key": "draft", "text": "等待用户确认"},
        {"receiptId": "r3", "kind": "project_fact", "key": "window", "text": "windowHandle=1 screenshotId=temporary"},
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
        {"receiptId": "r4", "kind": "project_fact", "key": "pending-path", "text": "Prefab: `Assets/Pending/Outfit.prefab`"},
    ]
    admitted = store.admit_project_memories(str(tmp_path), _handles(pending_path_evidence), pending_path_evidence)
    assert len(admitted) == 1 and admitted[0]["text"] == "Prefab: `Assets/Pending/Outfit.prefab`"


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
    [row] = gateway.agent_memory_store.list(project_root=str(tmp_path))
    assert row["kind"] == "project_fact" and row["receiptId"] == "asset-read" and path in row["text"]
    [run_receipt] = gateway.runtime_runs.list_runs(limit=1, session_id="native-session", project_root=str(tmp_path))["runs"]
    assert run_receipt["memoryCandidates"][0]["receiptId"] == "asset-read"


def test_recipes_require_both_verified_readback_and_authenticated_goal_acceptance():
    write = {"tool": "vrcforge_apply_blendshapes", "receiptId": "blend-receipt", "outcome": {"status": "done", "verification": {"state": "passed"}},
             "result": {"verified": True, "verifiedChanges": [{"verified": True, "rendererPath": "Avatar/Body",
                        "blendshapeName": "Foot_heel2", "actualWeight": 100.0}]}}
    menu = {"tool": "vrcforge_ensure_expression_menu_control", "receiptId": "menu-receipt", "outcome": {"status": "done"},
            "result": {"verified": True, "rootMenuPath": "Assets/Menus/Main.asset", "controlName": "Wardrobe",
                       "parameterName": "Outfit", "controlFloat": 2}}
    steps = [write, menu, {**write, "receiptId": "unaccepted"}]
    assert not project_memory_evidence(steps, goal_acceptances=[{"receiptIds": ["blend-receipt"]}])
    accepted = [{"receiptIds": ["blend-receipt", "menu-receipt", "question-pass"], "subjectiveReceiptIds": ["question-pass"]}]
    proof = project_memory_evidence(steps, goal_acceptances=accepted)
    assert {row["receiptId"] for row in proof} == {"blend-receipt", "menu-receipt"}
    assert "Foot_heel2=100.0" in proof[0]["text"] and "Outfit=2" in proof[1]["text"]


def test_verified_dependency_lesson_and_secret_redaction_preserve_exact_paths(tmp_path):
    path = "D:/Fixture Depot/Material  Pack.unitypackage"
    evidence = project_memory_evidence([{"tool": "vrcforge_import_outfit_package", "receiptId": "failure-allowed",
        "outcome": {"status": "failed", "rootCause": {"confirmed": True, "category": "dependency",
                   "targetPath": "Assets/Dress.prefab", "requiredPath": path}}}])
    assert len(evidence) == 1 and evidence[0]["kind"] == "pitfall_lesson"
    evidence[0]["text"] += " Bearer fixture-secret-value-12345678"
    store = AgentGateway(tmp_path / "config.json", tmp_path / "audit").agent_memory_store
    store.admit_project_memories(str(tmp_path), _handles(evidence), evidence)
    [row] = store.list(project_root=str(tmp_path))
    assert path in row["text"] and "fixture-secret-value" not in row["text"]
