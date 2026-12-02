import json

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


def test_verified_readback_retains_exact_package_prefab_hierarchy_and_weight_after_two_compacts():
    package = r"D:\Outfit Packages\Target.unitypackage"
    prefab = "Assets/Outfits/Holiday.prefab"
    renderer = "Avatar/Body/heels"
    user = f'使用 "{package}"。'
    receipt = {"role": "tool", "text": NATIVE_TRANSACTION_PREFIX + json.dumps([{
        "role": "tool", "tool_call_id": "receipt-1", "content": json.dumps({"observations": [{
            "outcome": {"status": "ok"},
            "readback": {"packagePath": package, "prefabAssetPath": prefab,
                         "gameObjectPath": renderer,
                         "verifiedChanges": [{"shapeName": "Foot_heel2", "actualWeight": 100}]},
        }]}),
    }])}
    first = compact_context(
        [{"role": "user", "text": user}, receipt],
        handoff=True, native_narrative=True, project_root=r"D:\Project",
        summarizer=lambda _: "已导入服装。",
    )
    second = compact_context(
        [{"role": "assistant", "text": "继续检查。"}], handoff=True, native_narrative=True,
        project_root=r"D:\Project", prior_narrative=first["summary"],
        summarizer=lambda _: "下一步预览。",
    )
    for summary in (first["summary"], second["summary"]):
        assert "Verified Facts:" in summary
        assert package in summary and prefab in summary and renderer in summary
        assert "Foot_heel2: 100" in summary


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
    assert "Verified Facts:" in result["summary"]
    assert "0.75" in result["summary"]
    assert "fixture-secret" not in result["summary"]
    assert "avtr_12345" not in result["summary"]


def test_native_verified_facts_are_deterministic_and_new_values_supersede_old_keys():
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
    assert "Blendshape Smile: 35" in summary
    assert "Blendshape Smile: 20" not in summary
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
