from tests.test_engram_graph_and_suspicion_loop import _record
from tests.test_todo_dual_gates_and_epoch import AVATAR, SCOPE, progress, step


def test_measured_chest_stack_and_outfit_switch_do_not_add_checks(progress):
    domain, _, _ = progress
    report = step("vrcforge_inspect_blendshape_impact", "measured", {"analyses": [
        {"shapeName": name, "currentWeight": 24, "rendererPath": AVATAR + "/Body",
         "affectedRegions": [{"region": "chest", "vertexCount": 4}]} for name in ("Chest A", "Chest B")]})
    _record(domain, report)
    assert not domain.find("a", SCOPE).get("harnessChecks")
    wardrobe = step("vrcforge_add_wardrobe_outfit", "add", {"parameterName": "Outfit"}, write=True)
    _record(domain, wardrobe)
    checks = domain.find("a", SCOPE)["harnessChecks"]
    assert [check["requiredEvidenceKind"] for check in checks] == ["wardrobe_roundtrip_readback"]
    scan = {**step("vrcforge_scan_wardrobe", "scan", {"wardrobes": [
        {"parameterName": "Outfit", "outfits": [{}, {}]}]}), "status": "executed"}
    switch = step("vrcforge_gesture_manager_set_parameter", "switch", {
        "parameterName": "Outfit", "beforeValue": 0, "afterValue": 1, "readbackVerified": True}, write=True)
    _record(domain, switch, steps=[scan])
    assert domain.find("a", SCOPE)["harnessChecks"] == checks
