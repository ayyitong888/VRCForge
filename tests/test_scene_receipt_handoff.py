from copy import deepcopy
import json

from agent_handoff_graph import parse_handoff_graph
from backend.sessions.history_format import NATIVE_TRANSACTION_PREFIX
from context_compaction import compact_context
from tests.test_agent_receipt_facts import _RECEIPTS


PROJECT = "D:/Fixture"
SCENE = "Assets/Buckle.unity"
OBJECT = "Avatar/Accessories/BrassClasp"


def _transaction(receipt_id, tool, result, *, project=PROJECT, status="done"):
    request = {"tool": tool, "arguments": {"projectPath": project}}
    observation = {"status": status, "runtimeTool": tool, "structuredEvidence": {"data": result}}
    return _native_entry(receipt_id, request, observation)


def _native_entry(receipt_id, request, observation):
    return {"role": "tool", "text": NATIVE_TRANSACTION_PREFIX + json.dumps([
        {"role": "assistant", "tool_calls": [{"id": receipt_id, "function": {
            "name": "call_tool", "arguments": json.dumps(request)}}]},
        {"role": "tool", "tool_call_id": receipt_id, "content": json.dumps({"observations": [observation]})},
    ])}


def _compress(entries, previous=None, summary="Continue."):
    result = compact_context(entries, project_root=PROJECT, handoff=True, native_narrative=True,
                             prior_handoff=previous and previous["machineHandoff"],
                             prior_narrative=previous["summary"] if previous else "",
                             summarizer=lambda _: summary)
    assert result["ok"]
    return result


def _toggle():
    return {"ok": True, "newActive": False, "sceneSaved": False, "readbackVerified": True,
            "readback": {"persisted": False, "inMemory": True, "verified": True,
                         "data": {"objectPath": OBJECT, "active": False, "scenePath": SCENE}}}


def _registered_save_entry(actual_path, actual_guid, *, action="save", saved=True, partial=False, project=PROJECT):
    from agent_tool_result_contract import normalize_agent_tool_result
    from backend.unity.approved_writes import _scene_save_receipt
    from tests.test_runtime_planner_service import service

    # SavePayload identifies the source in scenePath and the saved file in readback.
    core = {"schema": "vrcforge.scene_save.v1", "operation": "scene_save_" + action, "ok": not partial,
            "verified": not partial, "preview": False, "changed": saved, "mutationStarted": saved,
            "commitState": "committed" if saved else "no_change", "projectPath": project,
            "scenePath": SCENE, "destinationScenePath": actual_path if action == "save_as" else "",
            "sceneSaved": saved, "sceneVerified": True, "remainingDirtyAssets": [],
            "readback": {"path": actual_path, "guid": actual_guid,
                         "scene": {"path": actual_path, "loaded": True, "active": True, "dirty": False}}}
    if partial:
        core.update(status="partial", why="Asset readback failed",
                    assetSaveErrors=[{"path": "Assets/Other.mat", "error": "Asset readback failed"}])
    result = _scene_save_receipt({"toolName": "vrc_scene_save"}, core)
    tool = "vrcforge_scene_save"
    receipt_id = "save-clasp-scene"
    step = {"actionId": receipt_id, "kind": "write", "tool": tool, "status": "executed",
            "result": result, "outcome": normalize_agent_tool_result(result, write=True)}
    observation = service().projection.observe_result(step)
    request = {"tool": tool, "arguments": {"projectPath": project, "action": action, "scenePath": SCENE}}
    if action == "save_as":
        request["arguments"]["destinationScenePath"] = actual_path
    return _native_entry(receipt_id, request, observation)


def test_registered_scene_save_uses_the_verified_written_path_and_guid():
    guid = "8b" * 16
    toggle = _toggle()
    toggle["readback"]["data"]["sceneGuid"] = guid
    first = _compress([_transaction("hide", "vrcforge_toggle_scene_object", toggle)])
    for entry in (_registered_save_entry("Assets/Copy.unity", "1a" * 16, action="save_as"),
                  _registered_save_entry(SCENE, "1a" * 16), _registered_save_entry(SCENE, guid, saved=False),
                  _registered_save_entry(SCENE, guid, saved=False, partial=True),
                  _registered_save_entry(SCENE, guid, project="D:/OtherProject")):
        assert "scene edit not saved" in _compress([entry], first)["summary"]
    for partial in (False, True):
        updated = _compress([_registered_save_entry(SCENE, guid, partial=partial)], first)
        assert "At receipt hide: Verified inactive" in updated["summary"]
        assert "scene edit not saved" not in updated["summary"]


def test_newer_readback_replaces_only_the_same_project_scene_and_object():
    tool = "vrcforge_toggle_scene_object"
    first = _compress([_transaction("hide", tool, _toggle())])
    [hidden] = parse_handoff_graph(first["machineHandoff"])["nodes"]["verified-receipt-facts"]["verifiedReceiptFacts"]
    assert hidden["value"] is False and hidden["sceneSaved"] is False
    stale = f"At receipt hide: {hidden['text']}"
    inspection = {"ok": True, "scenePath": SCENE, "gameObjectPath": OBJECT, "activeSelf": True}
    read = "vrcforge_get_gameobject"
    ignored = _compress([_transaction("other-scene", read, {**inspection, "scenePath": "Assets/Other.unity"}),
                         _transaction("other-project", read, inspection, project="D:/Other"),
                         _transaction("failed", read, inspection, status="failed")], first)
    assert ignored["summary"].count(stale) == 1 and "Verified active" not in ignored["summary"]
    latest = _compress([_transaction("live", read, inspection)], ignored,
                       summary="Verified Facts:\n- " + stale + "\n- Keep the original clasp.")
    assert latest["summary"].count("At receipt live: Verified active") == 1
    assert "Keep the original clasp." in latest["summary"] and stale not in latest["summary"]


def test_verified_save_clears_only_the_matching_unsaved_edit():
    toggle = _toggle()
    guid = "8b" * 16
    toggle["readback"]["data"]["sceneGuid"] = guid
    first = _compress([_transaction("hide", "vrcforge_toggle_scene_object", toggle)])
    inspection = {"ok": True, "scenePath": SCENE, "gameObjectPath": OBJECT, "activeSelf": False,
                  "hierarchyPathCount": 1, "globalObjectId": f"GlobalObjectId_V1-2-{guid}-717-0"}
    read = "vrcforge_get_gameobject"
    after_read = _compress([_transaction("inspect", read, inspection),
                            _transaction("inspect-again", read, inspection),
                            _transaction("other-project", read, inspection, project="D:/Other"),
                            _transaction("other-guid", read, {**inspection, "globalObjectId":
                                f"GlobalObjectId_V1-2-{'1a' * 16}-717-0"})], first)
    assert "At receipt inspect-again: Verified inactive" in after_read["summary"]
    assert after_read["summary"].count("scene edit not saved at receipt hide") == 1
    save = {"ok": True, "scenePath": SCENE, "sceneGuid": guid, "sceneVerified": True, "sceneSaved": True}
    tool = "vrcforge_save_current_scene"
    held = _compress([_transaction("wrong", tool, {**save, "scenePath": "Assets/Other.unity"}),
                      _transaction("wrong-project", tool, save, project="D:/Other"),
                      _transaction("wrong-guid", tool, {**save, "sceneGuid": "33" * 16}),
                      _transaction("preview", tool, {**save, "preview": True}),
                      _transaction("unverified", tool, {**save, "sceneVerified": False})], after_read)
    assert held["summary"].count("scene edit not saved") == 1
    current = _compress([_transaction("save", tool, save)], held)
    assert current["summary"].count("At receipt inspect-again: Verified inactive") == 1
    assert "scene edit not saved" not in current["summary"]
    [fact] = parse_handoff_graph(current["machineHandoff"])["nodes"]["verified-receipt-facts"]["verifiedReceiptFacts"]
    assert "sceneSaved" not in fact and "unsavedReceiptId" not in fact


def test_receipt_requires_verified_target_and_does_not_infer_install_or_save():
    tool = "vrcforge_toggle_scene_object"
    toggle = _toggle()
    package = deepcopy(_RECEIPTS["package_import"]["result"])
    package["unityImports"].append({"ok": False, "path": "D:/Partial.unitypackage"})
    stamp_missing = {k: v for k, v in toggle.items() if k != "sceneSaved"}
    result = _compress([
        _transaction("readback-only", tool, stamp_missing),
        _transaction("preview", tool, {**toggle, "preview": True}),
        _transaction("no-proof", tool, {**toggle, "readback": {}, "after": False}),
        _transaction("conflict", tool, {**toggle, "objectPath": "Avatar/Other"}),
        _transaction("partial-install", "vrcforge_import_outfit_package", package),
    ])
    facts = parse_handoff_graph(result["machineHandoff"])["nodes"]["verified-receipt-facts"]["verifiedReceiptFacts"]
    assert [fact["receiptId"] for fact in facts] == ["readback-only"]
    assert facts[0]["value"] is False and "sceneSaved" not in facts[0]


def test_existing_install_marker_outlives_a_later_inspection_of_the_same_path():
    receipt = _RECEIPTS["package_import"]
    first = _compress([_transaction(receipt["receiptId"], receipt["tool"], receipt["result"])])
    path = receipt["result"]["unityImports"][0]["path"]
    old_line = f"At receipt {receipt['receiptId']}: Verified package source: `{path}`."
    first["summary"] = f"Verified Facts:\n- {old_line}"
    inspection = {"ok": True, "source": {"path": path, "type": "unitypackage"}}
    second = _compress([_transaction("inspect-again", "vrcforge_inspect_outfit_package", inspection)], first,
                       summary=first["summary"])
    assert second["summary"].count(path) == 1 and old_line not in second["summary"]
    assert f"At receipt {receipt['receiptId']}: Verified installed" in second["summary"]
