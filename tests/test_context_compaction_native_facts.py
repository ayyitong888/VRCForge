import json
from pathlib import Path

from context_compaction import NATIVE_TRANSACTION_PREFIX, compact_context, redact_context_text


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
        assert "ShapeA=99" not in result["summary"]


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
    assert summary.count("Blendshape Smile:") == 1
    assert "Blendshape Smile: 35" not in summary
    assert "Blendshape Smile: 20" in summary
    assert "Verified Facts:" not in summary
    for fact in ("Source package: Packages/com.example.avatar", "Hierarchy: Avatar/Body/Face", "Menu value: 0.75"):
        assert fact in summary


def test_native_unbound_paths_and_model_only_fact_updates_remain_redacted_or_unchanged():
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
    assert "Blendshape Smile: 99" not in summary
