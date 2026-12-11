from backend.agent.todo_gate_hooks import pre_write_pointer_decision


class _Progress:
    def active_harness_pointer(self, *_args):
        return None


class _NativeTurn:
    def __init__(self, graph):
        self.graph = graph

    def compaction_epoch(self):
        return 1

    def native_handoff_graph(self):
        return self.graph


def _graph(facts):
    return {"nodes": {"verified-receipt-facts": {"verifiedReceiptFacts": facts}}}


def _write(native, *, tool="vrcforge_import_outfit_package", arguments=None, steps=()):
    return pre_write_pointer_decision(
        _Progress(), native, "session", r"D:\Unity\Avatar", "write", None,
        tool=tool,
        arguments=arguments or {
            "packagePath": r"D:\Booth\Outfit.unitypackage",
            "projectPath": r"D:\Unity\Avatar",
        },
        steps=steps,
    )


def test_reimport_of_a_verified_installed_source_requests_exact_project_plan_read():
    fact = {
        "kind": "path", "target": r"d:/booth/outfit.unitypackage", "property": "path",
        "value": r"D:\Booth\Outfit.unitypackage", "installed": True,
        "source": "vrcforge_import_outfit_package", "receiptId": "import-1",
    }
    decision, warning = _write(_NativeTurn(_graph([fact])))

    assert warning is None
    assert decision["result"]["code"] == "restored_install_readback_required"
    assert decision["result"]["pointerReadCall"] == {
        "tool": "vrcforge_plan_outfit_import",
        "arguments": {
            "packagePath": r"D:\Booth\Outfit.unitypackage",
            "projectPath": r"D:\Unity\Avatar",
        },
    }


def test_unverified_or_different_source_does_not_block_import():
    facts = [
        {"kind": "path", "target": r"d:/booth/outfit.unitypackage", "property": "path",
         "value": r"D:\Booth\Outfit.unitypackage", "source": "vrcforge_import_outfit_package"},
        {"kind": "path", "target": r"d:/booth/other.unitypackage", "property": "path",
         "value": r"D:\Booth\Other.unitypackage", "installed": True,
         "source": "vrcforge_import_outfit_package"},
    ]
    decision, warning = _write(_NativeTurn(_graph(facts)))
    assert decision is None
    assert warning is None


def test_completed_fact_only_matches_same_avatar_install_write():
    fact = {
        "kind": "completion", "target": "Assets/Avatar.prefab", "property": "capability:face_tracking",
        "capability": "face_tracking", "status": "completed", "receiptId": "read-1",
    }
    decision, warning = _write(
        _NativeTurn(_graph([fact])),
        tool="vrcforge_install_vpm_package",
        arguments={"projectPath": r"D:\Unity\Avatar", "packageId": "com.example.ft", "avatarPath": "Assets/Avatar.prefab"},
    )
    assert warning is None
    assert decision["result"]["code"] == "restored_install_readback_required"
    assert decision["result"]["pointerReadCall"] == {
        "tool": "vrcforge_package_install_plan",
        "arguments": {"projectPath": r"D:\Unity\Avatar", "packageId": "com.example.ft"},
    }


def test_completed_fact_for_another_avatar_does_not_match():
    fact = {
        "kind": "completion", "target": "Assets/Other.prefab", "property": "capability:face_tracking",
        "capability": "face_tracking", "status": "completed", "receiptId": "read-1",
    }
    decision, warning = _write(
        _NativeTurn(_graph([fact])),
        tool="vrcforge_install_vpm_package",
        arguments={"projectPath": r"D:\Unity\Avatar", "packageId": "com.example.ft", "avatarPath": "Assets/Avatar.prefab"},
    )
    assert decision is None
    assert warning is None


def test_matching_vpm_plan_state_is_reused_without_a_second_gate():
    fact = {
        "kind": "completion", "target": "Assets/Avatar.prefab", "property": "capability:face_tracking",
        "capability": "face_tracking", "status": "completed", "receiptId": "read-1",
    }
    step = {
        "tool": "vrcforge_package_install_plan", "status": "ok",
        "result": {"ok": True, "readOnly": True, "projectPath": r"D:\Unity\Avatar",
                   "packageState": {"packageId": "com.example.ft", "installed": True}},
    }
    decision, warning = _write(
        _NativeTurn(_graph([fact])),
        tool="vrcforge_install_vpm_package",
        arguments={"projectPath": r"D:\Unity\Avatar", "packageId": "com.example.ft", "avatarPath": "Assets/Avatar.prefab"},
        steps=[step],
    )
    assert decision is None
    assert warning is None


def _outfit_plan_step(*, historical=False, failed=False):
    return {
        "tool": "vrcforge_plan_outfit_import", "status": "error" if failed else "ok",
        "historical": historical,
        "outcome": {"status": "error" if failed else "ok",
                    **({"error": {"code": "read_failed"}} if failed else {})},
        "result": {"ok": True, "preview": True, "plan": {
            "projectPath": r"D:\Unity\Avatar",
            "source": {"path": r"D:\Booth\Outfit.unitypackage"},
        }},
    }


def test_current_matching_outfit_plan_unlocks_when_write_omits_project_path():
    fact = {
        "kind": "path", "target": r"d:/booth/outfit.unitypackage", "property": "path",
        "value": r"D:\Booth\Outfit.unitypackage", "installed": True,
        "source": "vrcforge_import_outfit_package", "receiptId": "import-1",
    }
    decision, warning = _write(
        _NativeTurn(_graph([fact])),
        arguments={"packagePath": r"D:\Booth\Outfit.unitypackage"},
        steps=[_outfit_plan_step()],
    )
    assert decision is None
    assert warning is None


def test_failed_matching_plan_does_not_unlock_write():
    fact = {
        "kind": "path", "target": r"d:/booth/outfit.unitypackage", "property": "path",
        "value": r"D:\Booth\Outfit.unitypackage", "installed": True,
        "source": "vrcforge_import_outfit_package", "receiptId": "import-1",
    }
    decision, warning = _write(_NativeTurn(_graph([fact])), steps=[_outfit_plan_step(failed=True)])
    assert warning is None
    assert decision["result"]["code"] == "restored_install_readback_required"


def test_historical_matching_plan_does_not_unlock_after_restore():
    fact = {
        "kind": "path", "target": r"d:/booth/outfit.unitypackage", "property": "path",
        "value": r"D:\Booth\Outfit.unitypackage", "installed": True,
        "source": "vrcforge_import_outfit_package", "receiptId": "import-1",
    }
    decision, warning = _write(
        _NativeTurn(_graph([fact])), steps=[_outfit_plan_step(historical=True)],
    )
    assert warning is None
    assert decision["result"]["code"] == "restored_install_readback_required"
