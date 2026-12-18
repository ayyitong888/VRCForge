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


def test_capability_needs_bound_runtime_and_matching_menu_not_old_todo_or_partial_read():
    from agent_receipt_facts import extract_receipt_facts

    step = _runtime_readback()
    [fact] = extract_receipt_facts([step])
    assert (fact["target"], fact["capability"], fact["status"]) == ("Avatar", "face_tracking", "completed")
    assert fact["observedAt"] == step["harnessObservedAt"] and fact["receiptId"] == step["actionId"]
    assert not extract_receipt_facts([{**step, "outcome": {"status": "failed"}}])
    assert not extract_receipt_facts([_runtime_readback(parameter="Clothes")])
    manager = step["result"]["managers"][0]
    manager.update(moduleConnected=False)
    assert not extract_receipt_facts([step])
    manager.update(moduleConnected=True, menuTree={})
    assert not extract_receipt_facts([step])
    manager.update(runtimeParameters=[], returnedRuntimeParameterCount=0, runtimeParameterSelection={"exactNames": ["Clothes"]})
    assert not extract_receipt_facts([step])
    manager.update(runtimeParameterSelection={"prefix": "FT/", "exactNames": []})
    assert not extract_receipt_facts([step])  # FT/ alone cannot exclude nested protocol paths.
    manager.update(runtimeParameterSelection={"includeAll": True}, runtimeParameterCount=0)
    assert extract_receipt_facts([step])[0]["status"] == "invalidated"


def test_capability_supports_vrcft_v2_osc_parameters_and_menu_toggles():
    from backend.compaction.completion_facts import capability_state

    def make_manager(*, params, menu_param, selection, total_count=None):
        return {
            "managerActive": True,
            "moduleConnected": True,
            "avatarPath": "Avatar",
            "runtimeParameterSelection": selection,
            "runtimeParameterCount": total_count if total_count is not None else len(params),
            "returnedRuntimeParameterCount": len(params),
            "runtimeParameters": [{"name": name} for name in params],
            "menuTree": {"controls": [{"parameter": menu_param}]} if menu_param else {},
        }

    # Filtered FT/ query with VRCFT v2 OSC params + EyeTrackingEnable menu toggle
    assert capability_state(make_manager(
        params=["FT/v2/JawOpen"],
        menu_param="EyeTrackingEnable",
        selection={"prefix": "FT/"},
        total_count=20,
    )) == "completed"

    # includeAll query with FT/v2/* + live MouthTrackingEnable menu toggle
    assert capability_state(make_manager(
        params=["FT/v2/JawOpen", "MouthTrackingEnable"],
        menu_param="MouthTrackingEnable",
        selection={"includeAll": True},
    )) == "completed"

    # Bare v2/ prefix param + menu toggle
    assert capability_state(make_manager(
        params=["v2/JawOpen"],
        menu_param="MouthTrackingEnable",
        selection={"prefix": "v2/"},
    )) == "completed"

    # VRCFT inputs do not require menu controls; their labels are not evidence.
    assert capability_state(make_manager(
        params=["FT/v2/JawOpen"],
        menu_param="EyeTrackingEnable",
        selection={"includeAll": True},
    )) == "completed"
    for toggle in ("MyRig/Enable", ""):
        assert capability_state(make_manager(params=["Rig/Nested/v2/JawOpen"],
                                menu_param=toggle, selection={"includeAll": True})) == "completed"
    assert capability_state(make_manager(params=["FT/Other"], menu_param="EyeTrackingEnable",
                            selection={"prefix": "FT/"})) is None

    # Menu toggle without any live FT runtime parameter -> do not complete
    assert capability_state(make_manager(
        params=["Clothes", "EyeTrackingEnable"],
        menu_param="EyeTrackingEnable",
        selection={"prefix": "Clothes"},
    )) is None

    # Empty v2/ filtered query must not falsely invalidate FT/v2/*
    assert capability_state(make_manager(
        params=[],
        menu_param="",
        selection={"prefix": "v2/", "exactNames": []},
        total_count=12,
    )) is None


def test_verified_completion_survives_paging_two_incomplete_narratives_and_then_invalidation():
    from tests.test_runtime_planner_service import service
    from agent_handoff_graph import parse_handoff_graph
    from backend.compaction.handoff import runtime_compaction_audit_view

    def transaction(step, call):
        observation = service().projection.observe_result(step)
        assert observation["handoffReceipt"]["capabilityFacts"]
        # No complete structured payload fits on the first page.
        minimal = {k: observation[k] for k in ("runtimeTool", "outcome", "handoffReceipt")}
        return {"role": "tool", "text": NATIVE_TRANSACTION_PREFIX + json.dumps([{
            "role": "tool", "tool_call_id": call, "content": json.dumps({"observations": [minimal]}),
        }])}

    def compress(entry, prior=None):
        return compact_context([entry], handoff=True, native_narrative=True,
                               prior_handoff=prior and prior["machineHandoff"],
                               prior_narrative=prior["summary"] if prior else "",
                               summarizer=lambda _: "Check the wardrobe. " * 1800)

    read = _runtime_readback()
    first = compress(transaction(read, "verified-install"))
    second = compress({"role": "user", "text": "Continue with the pending outfit check."}, first)
    for result in (first, second):
        facts = parse_handoff_graph(result["machineHandoff"])["nodes"]["verified-receipt-facts"]["verifiedReceiptFacts"]
        assert [(f["target"], f["capability"], f["status"], f["receiptId"]) for f in facts] == [
            ("Avatar", "face_tracking", "completed", "verified-install")]
        assert result["summary"].count('"capability":"face_tracking"') == 1
        assert '"status":"completed"' in result["summary"]
        assert "verified-install" in result["recovery"]["summary"]
        audit = runtime_compaction_audit_view(result)
        assert audit["completionFactsVerified"] is True and audit["completionFactCount"] == 1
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
