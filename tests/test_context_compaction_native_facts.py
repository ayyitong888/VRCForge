import json
import re
from pathlib import Path

import pytest

from agent_tool_result_reader import bind_tool_result_context, read_tool_result
from context_compaction import NATIVE_TRANSACTION_PREFIX, compact_context, redact_context_text


def _runtime_readback(avatar="Avatar", *, parameter="FT/Eye"):
    return {"tool": "vrcforge_gesture_manager_status", "kind": "skill", "status": "executed",
            "harnessObservedAt": "2026-12-11T10:00:00+00:00", "actionId": "read-manager",
            "outcome": {"status": "ok"}, "result": {"ok": True, "isPlayMode": True, "managers": [{
                "managerActive": True, "moduleConnected": True, "avatarPath": avatar,
                "runtimeParameterSelection": {"prefix": "FT/"}, "runtimeParameterCount": 12,
                "returnedRuntimeParameterCount": 1, "runtimeParameters": [{"name": parameter}],
                "menuTree": {"controls": [{"subMenu": {"controls": [{"subParameters": ["FT/Eye"]}]}}]},
            }]}}


def _tracking_steps(avatar="Avatar"):
    parameter = "custom/MouthInput"

    def step(tool, action_id, stamp, result):
        return {"tool": tool, "kind": "skill", "status": "executed", "actionId": action_id,
                "harnessObservedAt": stamp, "outcome": {"status": "ok"}, "result": result}

    descriptor = step("vrcforge_read_avatar_descriptor", "descriptor", "2026-12-11T09:59:55+00:00", {
        "ok": True, "avatarPath": avatar, "visemeSkinnedMeshPath": avatar + "/Face",
        "visemeBlendShapes": ["", "JawOpen"],
    })

    def manager(action_id, stamp, value):
        return step("vrcforge_gesture_manager_status", action_id, stamp, {
            "ok": True, "isPlayMode": True, "managers": [{"managerActive": True, "moduleConnected": True,
                "avatarPath": avatar, "runtimeParameters": [{"name": parameter, "type": "Float", "value": value}]}],
        })

    def scan(action_id, stamp, weight):
        return step("vrcforge_scan_blendshape_drivers", action_id, stamp, {
            "ok": True, "avatarPath": avatar, "driverScanComplete": True, "unreadableDriverSources": [],
            "observationMode": "play", "fxClipSources": [{"clipPath": "Assets/Face.anim",
                "blendTreeBranch": [{"blendParameter": parameter}]}],
            "fxClipDrivers": [{"sourceIndex": 0, "clipPath": "Assets/Face.anim", "rendererPath": avatar + "/Face",
                "blendshapeName": "JawOpen", "propertyName": "blendShape.JawOpen", "minValue": 0.0, "maxValue": 100.0}],
            "playPose": {"observed": True, "weights": [{"rendererPath": avatar + "/Face", "blendshapeName": "JawOpen",
                "currentWeight": weight, "observed": True}], "animationBindings": [{"rendererPath": avatar + "/Face",
                "blendshapeName": "JawOpen", "clipPath": "Assets/Face.anim", "phase": "current", "clipWeight": 1.0}]},
        })

    return [descriptor, manager("gm-1", "2026-12-11T09:59:56+00:00", 0.2),
            scan("scan-1", "2026-12-11T09:59:57+00:00", 20.0),
            manager("gm-2", "2026-12-11T09:59:58+00:00", 0.8),
            scan("read-manager", "2026-12-11T10:00:00+00:00", 60.0)]


def test_manager_only_read_does_not_claim_installed_or_verified_tracking():
    from agent_receipt_facts import extract_receipt_facts

    step = _runtime_readback()
    step["result"]["managers"][0].update(runtimeParameters=[{"name": "FT/Eye", "type": "Float", "value": 0.5}])
    facts = extract_receipt_facts([step])
    assert not any(fact["capability"].startswith("face_tracking") for fact in facts)
    assert not extract_receipt_facts([{**step, "outcome": {"status": "failed"}}])


def test_face_tracking_requires_real_descriptor_driver_input_and_live_effect():
    from agent_receipt_facts import extract_receipt_facts

    facts = extract_receipt_facts(_tracking_steps())
    assert {fact["capability"] for fact in facts} == {
        "face_tracking:runtime_connected", "face_tracking:installed", "face_tracking"}
    effect = next(fact for fact in facts if fact["capability"] == "face_tracking")
    assert effect["evidenceStage"] == "face_tracking:tracking_effect_verified"

    # The wardrobe namespace alone is never enough, even when it includes /v2/.
    for rejected_parameter, rejected_shape in (("Wardrobe/v1/Color", "Color"),
                                               ("Wardrobe/v2/Color", "Color"),
                                               ("FT/ShowCape", "ShowCape")):
        negative = _tracking_steps()
        for read in (negative[1], negative[3]):
            manager = read["result"]["managers"][0]
            manager["runtimeParameters"][0]["name"] = rejected_parameter
            manager["menuTree"] = {"controls": [{"parameter": rejected_parameter}]}
            assert not extract_receipt_facts([read])
        for scan_step in (negative[2], negative[4]):
            scan_step["result"]["fxClipSources"][0]["blendTreeBranch"][0]["blendParameter"] = rejected_parameter
            driver = scan_step["result"]["fxClipDrivers"][0]
            driver["blendshapeName"] = rejected_shape
            driver["propertyName"] = "blendShape." + rejected_shape
            scan_step["result"]["playPose"]["weights"][0]["blendshapeName"] = rejected_shape
            scan_step["result"]["playPose"]["animationBindings"][0]["blendshapeName"] = rejected_shape
        assert not any(fact["capability"].startswith("face_tracking") for fact in extract_receipt_facts(negative))
    # A static descriptor/controller binding establishes setup, but not live connection or effect.
    static = _tracking_steps()
    facts = extract_receipt_facts([static[0], static[2]])
    assert {fact["capability"] for fact in facts} == {"face_tracking:installed"}

    # One Play sample still cannot establish changing tracking effect.
    facts = extract_receipt_facts(_tracking_steps()[:3])
    assert "face_tracking:installed" in {fact["capability"] for fact in facts}
    assert "face_tracking:runtime_connected" in {fact["capability"] for fact in facts}
    assert "face_tracking" not in {fact["capability"] for fact in facts}


@pytest.mark.parametrize("problem", ["different_clip", "unbound", "different_avatar", "inactive",
                                      "unchanged_input", "unchanged_output", "incomplete"])
def test_missing_or_unrelated_tracking_evidence_never_confirms_an_effect(problem):
    from agent_receipt_facts import extract_receipt_facts

    steps = _tracking_steps()
    data = steps[-1]["result"]
    if problem == "different_clip":
        data["fxClipSources"][0]["clipPath"] = "Assets/Other.anim"
    elif problem == "unbound":
        data["fxClipSources"][0]["blendTreeBranch"] = []
    elif problem == "different_avatar":
        steps[-2]["result"]["managers"][0]["avatarPath"] = "Other"
    elif problem == "inactive":
        data["playPose"]["animationBindings"][0]["clipWeight"] = 0
    elif problem == "unchanged_input":
        steps[-2]["result"]["managers"][0]["runtimeParameters"][0]["value"] = 0.2
    elif problem == "unchanged_output":
        data["playPose"]["weights"][0]["currentWeight"] = 20.0
    elif problem == "incomplete":
        data["driverScanComplete"] = False
    assert all(f["capability"] != "face_tracking" for f in extract_receipt_facts(steps))


def test_only_bound_tracking_stages_survive_paging_and_recompaction():
    from agent_receipt_facts import extract_receipt_facts
    from tests.test_runtime_planner_service import service

    steps = _tracking_steps()
    steps[-1]["capabilityFacts"] = extract_receipt_facts(steps)
    observation = service().projection.observe_result(steps[-1])
    minimal = {key: observation[key] for key in ("runtimeTool", "actionId", "outcome", "handoffReceipt")}

    def replay(row, prior=None):
        entry = {"role": "tool", "text": NATIVE_TRANSACTION_PREFIX + json.dumps([{
            "role": "tool", "tool_call_id": "host-call", "content": json.dumps({"observations": [row]})}])}
        return compact_context([entry], handoff=True, native_narrative=True,
                               prior_handoff=prior and prior["machineHandoff"],
                               prior_narrative=prior["summary"] if prior else "",
                               summarizer=lambda _: "Check the wardrobe. " * 1800)

    first = replay(minimal)
    second = replay({**minimal, "actionId": "unrelated", "handoffReceipt": {}}, first)
    for result in (first, second):
        assert result["completionFactCount"] == 3
        assert '"evidenceStage":"face_tracking:tracking_effect_verified"' in result["summary"]
        assert '"receiptId":"read-manager"' in result["summary"]
    for change in ({"actionId": "wrong"}, {"runtimeTool": "vrcforge_gesture_manager_status"},
                   {"outcome": {"status": "failed"}}):
        assert replay({**minimal, **change})["completionFactCount"] == 0


def test_unbound_menu_never_becomes_tracking_proof_across_paged_narratives():
    from tests.test_runtime_planner_service import service
    from backend.compaction.handoff import runtime_compaction_audit_view

    def transaction(step, call):
        observation = service().projection.observe_result(step)
        assert not observation.get("handoffReceipt", {}).get("capabilityFacts")
        # No complete structured payload fits on the first page.
        minimal = {k: observation[k] for k in ("runtimeTool", "outcome", "handoffReceipt") if k in observation}
        return {"role": "tool", "text": NATIVE_TRANSACTION_PREFIX + json.dumps([{
            "role": "tool", "tool_call_id": call, "content": json.dumps({"observations": [minimal]}),
        }])}

    def compress(entry, prior=None):
        return compact_context([entry], handoff=True, native_narrative=True,
                               prior_handoff=prior and prior["machineHandoff"],
                               prior_narrative=prior["summary"] if prior else "",
                               summarizer=lambda _: "Check the wardrobe. " * 1800)

    read = _runtime_readback()
    read["result"]["managers"][0].update(runtimeParameters=[{"name": "FT/Eye", "type": "Float", "value": 0.0}])
    first = compress(transaction(read, "verified-install"))
    second = compress({"role": "user", "text": "Continue with the pending outfit check."}, first)
    for result in (first, second):
        assert result["completionFactCount"] == 0
        assert '"capability":"face_tracking"' not in result["summary"]
        audit = runtime_compaction_audit_view(result)
        assert audit["summarizerInputComplete"] is result["completeness"]["summarizerInputComplete"]

    read["harnessObservedAt"] = "2026-12-11T11:00:00+00:00"
    read["result"]["managers"][0].update(
        runtimeParameters=[], returnedRuntimeParameterCount=0, runtimeParameterCount=0,
        runtimeParameterSelection={"includeAll": True},
    )
    removed = compress(transaction(read, "verified-removal"), second)
    assert '"status":"completed"' not in removed["summary"]
    assert removed["completionFactCount"] == 0


def test_user_acceptance_survives_only_for_its_own_target_and_newer_revocation_wins():
    accepted = {"source": "authenticated_question_answer", "target": "Avatar", "status": "completed",
                "observedAt": "2026-12-11T10:12:00Z", "capability": "visual_review:coat", "receiptId": "answer-1"}
    card = {"progressId": "coat", "title": "Inspect outfit", "status": "blocked", "summary": "Pending installation",
            "milestones": [accepted]}
    def replay(todos, prior=None):
        return compact_context([{"role": "user", "text": "Check the other outfit."}], handoff=True,
                               native_narrative=True, todo_items=todos, prior_handoff=prior and prior["machineHandoff"],
                               summarizer=lambda _: "The second outfit still needs inspection.")
    first = replay([card])
    assert first["completionFactCount"] == 1 and "answer-1" in first["summary"]
    revoked = {**accepted, "status": "invalidated", "observedAt": "2026-12-11T10:15:00Z", "receiptId": "objection"}
    current = replay([{**card, "milestones": [accepted, revoked]}], first)
    older = replay([card], current)
    for result in (current, older):
        assert result["completionFactCount"] == 0 and "objection" in result["summary"]
        assert "answer-1" not in result["summary"]


def test_redactor_stops_at_chinese_punctuation_and_keeps_whitespace_boundary():
    value = r"读取 C:\Avatar Project\Assets\Face.prefab，随后继续；以及 /home/user/Avatar/Assets/Menu.asset。"
    redacted, report = redact_context_text(value)
    assert "{{project:" in redacted
    assert redacted.endswith("。")
    assert report["paths"] == 2


def test_colon_and_slash_in_chinese_sentence_are_not_paths():
    text = "步骤A:确认发型/材质，结果仍未最终确认　下一句必须完整。"
    assert redact_context_text(text) == (text, {"paths": 0, "secrets": 0, "avatarBlueprintIds": 0, "total": 0})


def test_native_receipts_survive_two_compactions_and_a_failed_readback():
    samples = json.loads((Path(__file__).parent / "fixtures/verified_receipt_facts.json").read_text(encoding="utf-8"))

    def transaction(step):
        observation = {"runtimeTool": step["tool"], "outcome": step["outcome"],
                       "structuredEvidence": {"data": step["result"]}}
        return {"role": "tool", "text": NATIVE_TRANSACTION_PREFIX + json.dumps([{
            "role": "tool", "tool_call_id": step["receiptId"],
            "content": json.dumps({"observations": [observation]}),
        }])}

    first = compact_context(
        [transaction(samples[name]) for name in ("package_inspect", "blendshape_core")],
        handoff=True, native_narrative=True, project_root=r"D:\Project", summarizer=lambda _: "Checked the avatar.",
    )
    # The next provider sees the earlier verified values as well as a failed edit.
    failed = samples["blendshape_core"] | {"receiptId": "failed-edit", "outcome": {"status": "failed"}}
    failed["result"]["after"][0]["weight"] = 99
    failed["result"]["applied"][0]["currentWeight"] = 99
    second = compact_context(
        [transaction(failed)], handoff=True, native_narrative=True, project_root=r"D:\Project",
        prior_handoff=first["machineHandoff"], prior_narrative=first["summary"],
        summarizer=lambda _: "Verified Facts:\n- ShapeA=99\nReview the result.",
    )
    for result in (first, second):
        assert "Verified Facts:" in result["summary"]
        assert samples["package_inspect"]["result"]["source"]["path"] in result["summary"]
        assert "Avatar/Renderer" in result["summary"] and "ShapeA=100.0" in result["summary"]
        assert "ShapeA=99" not in result["summary"].split("Verified Facts:\n")[1]
    assert "ShapeA=99" in second["summary"].split("Verified Facts:\n")[0]


def test_large_fact_set_keeps_current_work_and_archives_older_facts(monkeypatch):
    fact = {"kind": "recipe", "target": "Avatar/Body", "value": 42}
    old = [{**fact, "property": f"Morph{index}", "receiptId": f"read-{index}",
            "text": f"Avatar/Body fixture blend shape Morph{index}: confirmed weight 42"}
           for index in range(600)]
    current = {**fact, "target": "Avatar/Face", "property": "Smile", "receiptId": "read-face",
               "text": "Avatar/Face: confirmed Smile weight 42"}
    monkeypatch.setattr("context_compaction.extract_receipt_facts", lambda _: [*old, current])
    narrative = "Current goal: Inspect Avatar/Face. Do not change assets. Pending read: Smile. Next: verify the preview."
    prompts = []

    def summarize(prompt):
        prompts.append(prompt)
        return narrative

    result = compact_context([{"role": "user", "text": narrative}], handoff=True,
                             native_narrative=True, summarizer=summarize)

    assert result["summary"].startswith(narrative)
    assert current["text"] in result["summary"]
    assert old[0]["text"] not in result["summary"]
    assert old[0]["text"] in result["recovery"]["summary"]
    assert len(prompts) == 1


def test_native_same_project_handoff_preserves_authorized_paths_but_not_secrets():
    path = r"C:\Avatar Project\Assets\Face.prefab"
    result = compact_context(
        [{"role": "assistant", "text": "已核对。"}],
        handoff=True,
        native_narrative=True,
        authorized_paths=[path],
        project_root=r"C:\Avatar Project",
        prior_narrative=f"Verified Facts:\n- Asset prefab: {path}\n- Menu value: 0.75",
        summarizer=lambda prompt: "下一步继续检查 password=fixture-secret avtr_12345。",
    )
    assert path in result["summary"]
    assert "Earlier handoff notes (unverified):" in result["summary"]
    assert "Verified Facts:" not in result["summary"]
    assert "0.75" in result["summary"]
    assert "fixture-secret" not in result["summary"]
    assert "avtr_12345" not in result["summary"]


def test_plain_tool_prose_cannot_promote_a_value_to_a_verified_fact():
    prior = (
        "Verified Facts:\n"
        "- Asset prefab: Assets/Avatar.prefab\n"
        "- Source package: Packages/com.example.avatar\n"
        "- Hierarchy: Avatar/Body/Face\n"
        "- Blendshape Smile: 20\n"
        "- Menu value: 0.75"
    )
    result = compact_context(
        [{"role": "tool", "text": "Observed result: Blendshape Smile: 35"}],
        handoff=True,
        native_narrative=True,
        prior_narrative=prior,
        summarizer=lambda prompt: "Verified Facts:\n- Blendshape Smile: 35\n下一步保存。",
    )
    summary = result["summary"]
    assert summary.count("Asset prefab: Assets/Avatar.prefab") == 1
    assert summary.count("Blendshape Smile:") == 2
    assert "Blendshape Smile: 35" in summary
    assert "Blendshape Smile: 20" in summary
    assert "Verified Facts:" not in summary
    for fact in ("Source package: Packages/com.example.avatar", "Hierarchy: Avatar/Body/Face", "Menu value: 0.75"):
        assert fact in summary


def test_native_unbound_paths_are_redacted_and_model_only_claims_stay_unverified():
    path = r"C:\Other Project\Assets\Secret.prefab"
    prior = "Verified Facts:\n- Blendshape Smile: 20"
    result = compact_context(
        [{"role": "assistant", "text": "Model saw " + path}],
        handoff=True,
        native_narrative=True,
        prior_narrative=prior,
        summarizer=lambda _prompt: f"Verified Facts:\n- Blendshape Smile: 99\n- Asset prefab: {path}",
    )
    summary = result["summary"]
    assert path not in summary
    assert "Blendshape Smile: 20" in summary
    assert "Blendshape Smile: 99" in summary
    assert "Verified Facts:" not in summary


@pytest.mark.parametrize("heading", ["Verified Facts:", "## Verified Facts", "Observed Facts:", ""])
def test_scan_and_open_requirement_reach_next_compaction_with_recoverable_source(heading):
    data = {"blendshapes": [{"rendererPath": "Rig/Trim", "blendshapeName": name, "currentWeight": value}
                           for name, value in [("Fold", 31), ("Slope", 76)]]}
    observation = {"runtimeTool": "vrcforge_scan_blendshapes", "outcome": {"status": "done"},
                   "observation": "Scan; structuredEvidence=" + json.dumps({"data": data})}
    raw = json.dumps({"observations": [observation]})
    tx = {"role": "tool", "text": NATIVE_TRANSACTION_PREFIX + json.dumps([
        {"role": "tool", "tool_call_id": "scan-17", "content": raw}])}
    lines = "- Rig/Trim Fold=31 [scan-17]\n- Rig/Trim Slope=76 [scan-17]"
    task = "Task: inspect Rig/Trim."
    pending = "Pending: review configuration."
    draft = "\n".join([task, heading, lines, pending])
    prompts = []

    def first_summary(prompt):
        prompts.append(prompt)
        return draft

    first = compact_context([tx], handoff=True, native_narrative=True, summarizer=first_summary)
    assert all(token in prompts[0] for token in ["currentWeight", "Fold", "31", "Slope", "76"])
    assert all(line in first["summary"] for line in [task, pending, *lines.splitlines()])
    assert "Verified Facts:" not in first["summary"]
    assert "memoryCandidates" not in first
    with bind_tool_result_context("session", "later", "project", [], recovery_lookup=lambda: [first["recovery"]]):
        record = read_tool_result({"receiptId": "scan-17"}, sanitize=lambda text, limit: text)
        assert record["text"] == raw

    def second_summary(prompt):
        prompts.append(prompt)
        # The continuation model can paraphrase the ordinary prose or omit
        # the dedicated observation bullets it has just read.
        return draft if not heading else "\n".join([task, pending])

    second = compact_context([{"role": "user", "text": "Continue."}], handoff=True, native_narrative=True,
                             prior_handoff=first["machineHandoff"], prior_narrative=first["summary"],
                             summarizer=second_summary)
    prior = next(line for line in prompts[-1].splitlines() if line.startswith("PRIOR_HANDOFF="))
    prior_text = json.loads(prior.removeprefix("PRIOR_HANDOFF="))
    # The summarizer sees an addressable ID before each replaceable note.
    visible_lines = re.sub(r"(?m)^- \[prior-note:\d+:\d+\] ", "- ", prior_text).splitlines()
    assert all(visible_lines.count(line) == 1 for line in [pending, *lines.splitlines()])
    assert all(second["summary"].count(line) == 1 for line in [pending, *lines.splitlines()])
    assert "Verified Facts:" not in second["summary"]


def test_earlier_write_and_later_scan_remain_distinct_in_the_active_handoff():
    from agent_runtime_session_state import model_handoff_continuation
    from agent_native_handoff_blocks import NATIVE_MACHINE_HANDOFF_ID
    from context_compaction import MODEL_HANDOFF_PREFIX

    step = json.loads((Path(__file__).parent / "fixtures/verified_receipt_facts.json").read_text())["blendshape_core"]
    write = {"runtimeTool": step["tool"], "outcome": step["outcome"], "structuredEvidence": {"data": step["result"]}}
    scan = {"runtimeTool": "vrcforge_scan_blendshapes", "outcome": {"status": "done"},
            "observation": 'scan result; structuredEvidence={"data":{"blendshapes":[{"rendererPath":"Avatar/Renderer",'
                           '"blendshapeName":"ShapeA","currentWeight":27}]}}'}
    history = [{"role": "tool", "text": NATIVE_TRANSACTION_PREFIX + json.dumps([
        {"role": "tool", "tool_call_id": receipt, "content": json.dumps({"observations": [observation]})}
    ])} for receipt, observation in [(step["receiptId"], write), ("new-scan", scan)]]
    later = "Latest observation from new-scan: Avatar/Renderer ShapeA=27"
    result = compact_context(history, handoff=True, native_narrative=True,
                             summarizer=lambda _: "Inspect the discrepancy.\nVerified Facts:\n- " + later)
    resumed = model_handoff_continuation({"role": "assistant", "text": MODEL_HANDOFF_PREFIX + result["summary"]},
                                         handoff_snapshot={"handoffArchive": {
                                             NATIVE_MACHINE_HANDOFF_ID: {"text": result["machineHandoff"]}}})
    notes, receipts = resumed.split("Verified Facts:\n")
    assert later in notes and "unverified" in notes
    assert f"At receipt {step['receiptId']}" in receipts and "ShapeA=100.0" in receipts
    assert "ShapeA=27" not in receipts


def test_embedded_handoff_headings_are_interpreted_as_prose_without_promoting_claims():
    draft = "Inspect the configuration.\nVerified Facts\n- Pending reading from receipt scan-17: slope=76"
    wrapped = json.dumps({"action": "reply", "reply": json.dumps({"handoff": draft})})
    result = compact_context([{"role": "user", "text": "Continue."}], handoff=True, native_narrative=True,
                             summarizer=lambda _: wrapped)
    assert result["summary"].startswith("Inspect the configuration.")
    assert "unverified" in result["summary"] and "slope=76" in result["summary"]
    assert "Verified Facts" not in result["summary"]


def test_many_working_observations_cannot_crowd_out_receipt_or_accumulate_across_compactions():
    step = json.loads((Path(__file__).parent / "fixtures/verified_receipt_facts.json").read_text())["blendshape_core"]
    obs = {"runtimeTool": step["tool"], "outcome": step["outcome"], "structuredEvidence": {"data": step["result"]}}
    history = [{"role": "tool", "text": NATIVE_TRANSACTION_PREFIX + json.dumps([
        {"role": "tool", "tool_call_id": step["receiptId"], "content": json.dumps({"observations": [obs]})}])}]
    notes = [f"fixture observation {i}: " + "x" * 100 for i in range(300)]
    draft = "Inspect current task.\nObserved Facts:\n" + "\n".join("- " + note for note in notes)
    first = compact_context(history, handoff=True, native_narrative=True, summarizer=lambda _: draft)
    assert len(first["summary"]) <= 30_000
    assert notes[0] in first["summary"] and "ShapeA=100.0" in first["summary"]
    assert notes[-1] in first["recovery"]["summary"]
    second = compact_context(history, handoff=True, native_narrative=True, prior_handoff=first["machineHandoff"],
                             prior_narrative=first["summary"], summarizer=lambda _: "Continue inspection.")
    assert notes[0] in second["summary"] and "ShapeA=100.0" in second["summary"]
    assert len(second["summary"]) < 7000
    third = compact_context(history, handoff=True, native_narrative=True, prior_handoff=second["machineHandoff"],
                            prior_narrative=second["summary"], summarizer=lambda _: second["summary"])
    assert third["summary"] == second["summary"]
