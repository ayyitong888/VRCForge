from backend.agent import todo_gate_hooks
from backend.agent.wardrobe_auto_checks import attach_wardrobe_auto_checks
from backend.tasks.wardrobe_chest_evidence import EVIDENCE_KIND

from tests.test_todo_dual_gates_and_epoch import AVATAR, SCOPE, progress


TIME = "2026-01-01T12:00:00+00:00"


def wardrobe_receipt():
    return {"kind": "write", "tool": "vrcforge_add_wardrobe_outfit", "arguments": {"avatarPath": AVATAR},
            "result": {"avatarPath": AVATAR, "ok": True}}


def shapes_receipt(rows, *, measured=True):
    return {"kind": "read", "tool": "vrcforge_inspect_blendshape_impact" if measured else "vrcforge_scan_blendshapes",
            "arguments": {"avatarPath": AVATAR},
            "result": {"avatarPath": AVATAR, "analyses" if measured else "blendshapes": rows, "ok": True}}


def attach(domain, receipt, observed_at=TIME):
    attach_wardrobe_auto_checks(domain, SCOPE["sessionId"], SCOPE["projectRoot"], receipt, observed_at)
    return domain.find("a", SCOPE).get("harnessChecks", [])


def active_shape(name, weight, renderer=None, region="chest"):
    return {"shapeName": name, "currentWeight": weight, "rendererPath": renderer or f"{AVATAR}/Body",
            "affectedRegions": [{"region": region, "vertexCount": 4}]}


def test_outfit_write_attaches_chest_and_exact_sided_limb_checks(progress, monkeypatch):
    monkeypatch.setenv("VRCFORGE_WARDROBE_AUTO_CHECKS", "1")
    monkeypatch.setenv("VRCFORGE_WARDROBE_CHEST_EVIDENCE", "1")
    domain, _, _ = progress
    checks = attach(domain, wardrobe_receipt())
    assert len(checks) == 11 and all(row["origin"] == "harness" and row["avatarPath"] == AVATAR for row in checks)
    assert {row["region"] for row in checks if row["requiredEvidenceKind"] == "wardrobe_limb_geometry"} == {
        f"{region}_{side}" for region in ("upper_arm", "forearm", "thigh", "calf", "foot") for side in ("left", "right")}
    assert checks[0]["requiredEvidenceKind"] == EVIDENCE_KIND
    assert "编辑模式" in checks[0]["summaryOneLine"] and "Play" in checks[0]["summaryOneLine"]
    assert all(driver in checks[0]["summaryOneLine"] for driver in ("动画绑定", "Modular Avatar", "VRCFury"))


def test_scoped_chest_suspicion_is_idempotent_and_does_not_assume_mutual_exclusion(progress, monkeypatch):
    monkeypatch.setenv("VRCFORGE_WARDROBE_AUTO_CHECKS", "0")
    monkeypatch.setenv("VRCFORGE_CHEST_STACK_AUTO_CHECK", "1")
    monkeypatch.setenv("VRCFORGE_WARDROBE_CHEST_EVIDENCE", "1")
    domain, _, _ = progress
    assert not attach(domain, wardrobe_receipt())
    assert not attach(domain, shapes_receipt([active_shape("Bust A", 1), active_shape("Bust B", 1)], measured=False))
    assert not attach(domain, shapes_receipt([active_shape("Bust A", 1), active_shape("Bust B", 1, region="thigh_left")]))
    assert not attach(domain, shapes_receipt([active_shape("Bust A", 1), active_shape("Bust B", 0)]))
    assert not attach(domain, shapes_receipt([active_shape("Bust A", 1), active_shape("Bust B", 1, "Other/Body")]))
    assert not attach(domain, shapes_receipt([active_shape("Bust A", 1), active_shape("Bust B", 1, f"{AVATAR}/Top")]))
    report = shapes_receipt([active_shape("k001", 1), active_shape("k002", -2)])
    checks = attach(domain, report)
    assert len(checks) == 1
    check = checks[0]
    assert check["requiredEvidenceKind"] == EVIDENCE_KIND
    assert check["rendererPath"] == f"{AVATAR}/Body" and check["blendshapeNames"] == ["k001", "k002"]
    assert "capture_screenshot" in check["summaryOneLine"] and "checkObservation" in check["summaryOneLine"]
    assert "互斥" not in check["summaryOneLine"]
    assert attach(domain, report, "2026-01-01T12:03:00+00:00") == checks


def test_chest_flag_does_not_disable_outfit_checks(progress, monkeypatch):
    monkeypatch.setenv("VRCFORGE_WARDROBE_AUTO_CHECKS", "1")
    monkeypatch.setenv("VRCFORGE_CHEST_STACK_AUTO_CHECK", "0")
    domain, _, _ = progress
    assert not attach(domain, shapes_receipt([active_shape("Bust A", 1), active_shape("Bust B", 2)]))
    assert len(attach(domain, wardrobe_receipt())) == 11


def test_gesture_manager_change_requires_known_wardrobe_and_actual_changed_readback():
    change = {"kind": "write", "tool": "vrcforge_gesture_manager_set_parameter", "arguments": {"avatarPath": AVATAR},
              "result": {"parameterName": "Selector", "beforeValue": 0, "afterValue": 1, "readbackVerified": True}}
    read = {"status": "executed", "tool": "vrcforge_scan_wardrobe", "result": {
        "avatarPath": AVATAR, "wardrobes": [{"parameterName": "Selector", "outfits": [{}, {}]}]}}
    assert not todo_gate_hooks._is_wardrobe_switch(change, [])
    assert todo_gate_hooks._is_wardrobe_switch(change, [read])
    change["result"]["afterValue"] = 0
    assert not todo_gate_hooks._is_wardrobe_switch(change, [read])


def test_runtime_roundtrip_preserves_the_original_check_window(progress, monkeypatch):
    monkeypatch.setenv("VRCFORGE_WARDROBE_AUTO_CHECKS", "1")
    domain, _, _ = progress
    first = attach(domain, wardrobe_receipt())
    switch = {"kind": "write", "tool": "vrcforge_gesture_manager_set_parameter", "arguments": {"avatarPath": AVATAR},
              "result": {"avatarPath": AVATAR, "ok": True}}
    attach_wardrobe_auto_checks(domain, SCOPE["sessionId"], SCOPE["projectRoot"], switch,
                                "2026-01-01T12:05:00+00:00", known_wardrobe_switch=True)
    assert domain.find("a", SCOPE)["harnessChecks"] == first
