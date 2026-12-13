import pytest

from agent_native_history_store import project_native_binding
from agent_runtime_native_turn import NativeRuntimeTurn
from tests.test_native_ledger_model_input import (
    SESSION, _gateway, _replay, _request_after_handoff, _write_receipt,
)
from tests.test_scene_receipt_handoff import OBJECT, SCENE, _compress, _transaction


PROPERTY = "vrcforge_set_property"
CURVE = "vrcforge_write_animation_curve"
CLIP = "Assets/Buckle.anim"
OTHER = "Assets/Spare.anim"


def renderer(enabled, *, changed=True, index=0):
    return dict(ok=True, committed=True, verified=True, preview=False, readbackVerified=True,
                inMemoryReadback=True, persistedReadback=False, sceneSaved=False, scenePath=SCENE,
                gameObjectPath=OBJECT, componentType="UnityEngine.MeshRenderer", componentIndex=index,
                propertyPath="enabled", changed=changed, after=enabled, newValue=enabled)


def binding(value, path=""):
    return dict(bindingPath=path, componentType="UnityEngine.GameObject", propertyName="m_IsActive",
                curve={"keys": [{"time": 0, "value": value}]})


def animation(shape, value=0):
    row = binding(value)
    data = dict(ok=True, preview=False, committed=True, verified=True, persistedReadback=True,
                schema="vrcforge.animation_curve_write.v1", action="set_curve")
    if shape == "single":
        curve = row.pop("curve")
        data.update(row, clipPath=CLIP, readback=dict(persisted=True, clipPath=CLIP, curve=curve, keyCount=1))
    elif shape == "batch":
        data.update(batch=True, clipPath=CLIP, readback=dict(persisted=True, clipPath=CLIP, curves=[row]))
    else:
        data.update(batch=True, readback=dict(persisted=True, clips=[
            dict(clipPath=CLIP, curves=[row]), dict(clipPath=OTHER, curves=[binding(value, "Spare")])]))
    return data


def test_renderer_previous_state_update_and_scene_save():
    first = _compress([_transaction("already", PROPERTY, renderer(False, changed=False))])
    assert "already disabled" in first["summary"] and "scene edit not saved" not in first["summary"]
    changed = _compress([_transaction("disable", PROPERTY, renderer(False)),
                         _transaction("second", PROPERTY, renderer(False, index=1))], first)
    assert changed["summary"].count("scene edit not saved") == 2
    save = dict(ok=True, scenePath=SCENE, sceneGuid="8b"*16, sceneVerified=True, sceneSaved=True)
    updated = _compress([_transaction("enable", PROPERTY, dict(renderer(True), propertyPath="m_Enabled")),
                         _transaction("save", "vrcforge_save_current_scene", save)], changed)
    assert "At receipt enable:" in updated["summary"] and "At receipt second:" in updated["summary"]
    assert "At receipt disable:" not in updated["summary"] and "scene edit not saved" not in updated["summary"]


def test_curve_binding_replacement_and_retarget_source():
    first = _compress([_transaction("disable", CURVE, animation("multi"))])
    rewrite = animation("single", 1)
    current = _compress([_transaction("rewrite", CURVE, rewrite)], first)
    assert current["summary"].count("disabling key") == 1 and "At receipt rewrite:" in current["summary"]
    moved = dict(animation("single"), action="retarget_curve", bindingPath="Hat", sourceBindingPath="",
                 sourceComponentType="UnityEngine.GameObject", sourcePropertyName="m_IsActive", deleteSource=True)
    current = _compress([_transaction("move", CURVE, moved)], current)
    assert "At receipt rewrite:" not in current["summary"] and "removed" in current["summary"]
    deletion = dict(animation("single"), action="delete_curve", bindingPath="Hat",
                    readback=dict(persisted=True, clipPath=CLIP, curve=None, keyCount=0))
    current = _compress([_transaction("delete", CURVE, deletion)], current)
    assert current["summary"].count("disabling key") == 1 and "At receipt delete:" in current["summary"]


@pytest.mark.parametrize("stage", ["after-compaction", "after-cold-start"])
def test_visibility_in_resumed_model_input(tmp_path, stage):
    project = tmp_path / "Project"
    project.mkdir()
    gateway = _gateway(tmp_path)
    binding_id = project_native_binding(str(project))
    steps = []
    turn = NativeRuntimeTurn(gateway.runtime_sessions, gateway.turns.runtime_planner.projection.observe_result,
                             SESSION, "visibility", binding_id, "Inspect visibility.", steps,
                             None, None, None, project_context_active=True)
    root_clip = animation("single")
    root_clip["bindingPath"] = "Hat"
    for tool, receipt, raw in [(CURVE, "hat", root_clip), (PROPERTY, "renderer", renderer(False)), (CURVE, "multi", animation("multi")),
                               (CURVE, "single", animation("single", 1)), (CURVE, "batch", animation("batch"))]:
        _replay(turn, steps, _write_receipt(tool, receipt, raw), arguments={"projectPath": str(project)})
    request = dict(projectPath=str(project), gameObjectPath=OBJECT, componentIndex=1,
                   componentType="MeshRenderer", serializedPropertyPath="m_Enabled", value=True)
    ambiguous = dict(ok=False, scenePath=SCENE, mutationStarted=True, commitState="unknown")
    _replay(turn, steps, _write_receipt(PROPERTY, "uncertain-component", ambiguous), arguments=request)
    messages = "\n".join(_request_after_handoff(gateway, project, binding_id, stage))
    for receipt, term in [("renderer", "disabled"), ("batch", CLIP), ("multi", OTHER), ("hat", "Hat")]:
        lines = [line for line in messages.splitlines() if f"At receipt {receipt}:" in line and term in line]
        assert len(lines) == 1
        if receipt != "renderer":
            assert "disabling key read back" in lines[0] and "Current scene visibility unknown" in lines[0]
    assert messages.count("At receipt uncertain-component: Renderer `UnityEngine.MeshRenderer[1]` state unknown") == 1
    assert "At receipt single:" not in messages

def test_preview_rejection_partial_effects_and_limited_curve_readback():
    first = _compress([_transaction("disable", PROPERTY, renderer(False))])
    ignored = _compress([
        _transaction("preview", PROPERTY, dict(renderer(True), preview=True)),
        _transaction("rejected", PROPERTY, dict(renderer(True), ok=False), status="failed"),
        _transaction("restored", PROPERTY, dict(renderer(True), mutationStarted=True, commitState="rolled_back"),
                     status="failed"),
        _transaction("unsupported", PROPERTY, dict(renderer(False), componentType="UnityEngine.GameObject",
                                                   propertyPath="m_IsActive")),
        _transaction("elsewhere", PROPERTY, renderer(True), project="D:/Other")], first)
    assert ignored["summary"] == first["summary"]
    partial = dict(renderer(True), mutationStarted=True, commitState="unknown", readbackVerified=False)
    current = _compress([_transaction("partial", PROPERTY, partial, status="partial")], ignored)
    assert "state unknown" in current["summary"] and "disabled" not in current["summary"]
    limited = animation("single", 1)
    limited["readback"]["keyCount"] = 20
    current = _compress([_transaction("limited", CURVE, limited),
                         _transaction("preview-clip", CURVE, dict(animation("batch"), preview=True))], current)
    assert "enabled key read back" in current["summary"] and "Current scene visibility unknown" in current["summary"]
    assert "At receipt preview-clip:" not in current["summary"]


def test_checkpoint_restore_retires_only_reported_files():
    first = _compress([_transaction("disable", PROPERTY, renderer(False)),
                       _transaction("clips", CURVE, animation("multi"))])
    restore = dict(ok=True, restoredFiles=[SCENE, CLIP], deletedFiles=[])
    current = _compress([_transaction("restore", "vrcforge_restore_checkpoint", restore)], first)
    assert current["summary"].count("At receipt restore:") == 2
    assert "state unknown" in current["summary"] and "disabled" not in current["summary"]
    assert current["summary"].count("disabling key") == 1 and OTHER in current["summary"]

def failed_request(tool, request, result):
    from tests.test_scene_receipt_handoff import PROJECT, _native_entry
    from tests.test_runtime_planner_service import service

    step = _write_receipt(tool, "ambiguous", result)
    observation = service().projection.observe_result(step)
    return _native_entry("ambiguous", {"tool": tool, "arguments": {"projectPath": PROJECT, **request}}, observation)


def test_core_failure_identifies_only_requested_renderer_and_keeps_restored_prestate():
    first = _compress([_transaction("disabled", PROPERTY, renderer(False)),
                       _transaction("other", PROPERTY, renderer(False, index=1))])
    request = dict(gameObjectPath=OBJECT, componentType="MeshRenderer", serializedPropertyPath="m_Enabled",
                   value=True)
    raw = dict(ok=False, action="set_property", scenePath=SCENE, mutationStarted=True, mutationApplied=None,
               cleanupVerified=False, restored=False, commitState="unknown", requestMayHaveCommitted=True)
    reverted = dict(raw, commitState="rolled_back", restored=True, cleanupVerified=True, requestMayHaveCommitted=False)
    assert _compress([failed_request(PROPERTY, request, reverted)], first)["summary"] == first["summary"]
    current = _compress([failed_request(PROPERTY, request, raw)], first)["summary"]
    assert "At receipt ambiguous: Renderer `UnityEngine.MeshRenderer[0]` state unknown" in current
    assert "At receipt disabled:" not in current and "At receipt other:" in current


def test_ambiguous_batch_and_active_request_are_target_scoped():
    from tests.test_scene_receipt_handoff import _toggle

    first = _compress([_transaction("clips", CURVE, animation("multi")),
                       _transaction("object", "vrcforge_toggle_scene_object", _toggle())])
    raw = dict(ok=False, commitState="unknown", requestMayHaveCommitted=True)
    request = dict(clips=[dict(clipPath=CLIP, curves=[dict(bindingPath="", componentType="GameObject",
                                                           propertyName="m_IsActive", constantFloat=1)])])
    current = _compress([failed_request(CURVE, request, raw)], first)
    assert current["summary"].count("disabling key") == 1 and "curve state unknown" in current["summary"]
    assert OTHER in current["summary"] and "At receipt object:" in current["summary"]
    ambiguous = failed_request("vrcforge_set_gameobject_active", dict(gameObjectPath=OBJECT, active=True),
                               dict(raw, scenePath=SCENE))
    current = _compress([ambiguous], current)["summary"]
    assert "Active state unknown" in current and "At receipt object:" not in current

def test_visibility_notice_on_first_model_request_after_write(tmp_path):
    import json
    from tests.test_native_permission_modes import _set_mode, _write_gateway_for_mode
    from tests.test_native_runtime_gateway import call, run

    project = tmp_path / "UnityProject"
    args = dict(projectPath=str(project), gameObjectPath=OBJECT, componentType="MeshRenderer",
                propertyPath="enabled", value=False)
    gateway, model, _ = _write_gateway_for_mode(tmp_path, [
        call("disable-renderer", PROPERTY, args), {"role": "assistant", "content": "Renderer disabled."}])
    _set_mode(gateway, "roslyn_full_auto")
    gateway.register_tool(PROPERTY, "Set the requested component property.", "write/fixture",
                          lambda _: renderer(False), write=True)
    gateway.approval_transactions.register_write_handler(PROPERTY, "Set the requested component property.",
                                                         "medium", lambda _: renderer(False))
    run(gateway, project, message="Disable the mesh renderer on the brass clasp.")
    assert len(model.requests) >= 2
    message, = [m for m in model.requests[1]["messages"] if m.get("tool_call_id") == "disable-renderer"]
    (tmp_path / "first-model-tool-receipt.json").write_text(message["content"], encoding="utf-8")
    observation, = json.loads(message["content"])["observations"]
    notice = observation["handoffReceipt"]["visibilityNotice"]
    assert OBJECT in notice and "disabled" in notice and "scene edit not saved" in notice
    assert "Changed by this write." in notice
    assert observation["handoffReceipt"]["checkpointId"]


def test_immediate_notice_distinguishes_existing_preview_animation_and_unknown():
    from tests.test_runtime_planner_service import service

    observe = service().projection.observe_result
    cases = [
        (PROPERTY, renderer(False, changed=False), {}, "already disabled"),
        (CURVE, animation("single"), {}, "disabling key read back. Current scene visibility unknown."),
        (CURVE, animation("multi"), {}, "disabling key read back"),
        (PROPERTY, dict(renderer(False), preview=True), {}, None),
        (PROPERTY, dict(renderer(False), componentType="UnityEngine.Animator"), {}, None),
        (PROPERTY, dict(ok=False, scenePath=SCENE, mutationStarted=True, commitState="unknown"),
         dict(gameObjectPath=OBJECT, componentType="MeshRenderer", propertyPath="enabled"), "state unknown"),
    ]
    for tool, raw, args, expected in cases:
        step = {**_write_receipt(tool, "visibility", raw), "arguments": args}
        notice = observe(step).get("handoffReceipt", {}).get("visibilityNotice")
        if expected is None:
            assert notice is None
        else:
            assert expected in notice
            assert "Changed by this write." not in notice
        if raw.get("batch"):
            assert CLIP in notice and OTHER in notice


def test_batch_notice_in_first_model_request_prioritizes_disabled_bindings(tmp_path):
    import json
    from tests.test_native_permission_modes import _set_mode, _write_gateway_for_mode
    from tests.test_native_runtime_gateway import call, run

    project = tmp_path / "UnityProject"
    rows = [binding(1, "EnabledFirst"), *(binding(0, f"Hide{i}") for i in range(5))]
    result = animation("batch")
    result["readback"]["curves"] = rows
    result["curveCount"] = len(rows)
    args = dict(projectPath=str(project), action="set_curve", clipPath=CLIP, animatorRootPath="Avatar",
                curves=[dict(bindingPath=row["bindingPath"], componentType="GameObject", propertyName="m_IsActive",
                             constantFloat=row["curve"]["keys"][0]["value"]) for row in rows])
    gateway, model, _ = _write_gateway_for_mode(tmp_path, [
        call("write-clasp-clip", CURVE, args), {"role": "assistant", "content": "Updated clip."}])
    _set_mode(gateway, "roslyn_full_auto")
    gateway.register_tool(CURVE, "Write the requested clip bindings.", "write/fixture", lambda _: result, write=True)
    gateway.approval_transactions.register_write_handler(CURVE, "Write the requested clip bindings.", "medium",
                                                         lambda _: result)
    run(gateway, project, message="Write the six visibility bindings in the buckle clip.")
    message, = [m for m in model.requests[1]["messages"] if m.get("tool_call_id") == "write-clasp-clip"]
    (tmp_path / "first-model-batch-receipt.json").write_text(message["content"], encoding="utf-8")
    observation, = json.loads(message["content"])["observations"]
    notice = observation["handoffReceipt"]["visibilityNotice"]
    assert all(f"Hide{i}" in notice for i in range(4))
    assert "EnabledFirst" not in notice and "Hide4" not in notice and "2 more" in notice
    assert notice.count("Current scene visibility unknown") == 1

    step = _write_receipt(CURVE, "uncertain-clip", dict(ok=False, commitState="unknown", mutationStarted=True))
    uncertain = gateway.turns.runtime_planner.projection.observe_result({**step, "arguments": args})
    notice = uncertain["handoffReceipt"]["visibilityNotice"]
    assert "EnabledFirst" in notice and "Hide0" in notice and "2 more" in notice
    assert "curve state unknown" in notice and "disabling key read back" not in notice
