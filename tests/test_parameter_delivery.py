from types import SimpleNamespace

from backend.agent.settlement import settle_public_reply


def deliver(*steps):
    plan, _, _ = settle_public_reply(
        {"nextStep": "done", "steps": list(steps)}, handoff_terminal=None,
        task_loop=SimpleNamespace(snapshot=lambda: {"actions": []}), assess_task_terminal=lambda plan: plan,
        native_binding=False, last_plan={}, params={}, native_turn=SimpleNamespace(settle=lambda plan: None),
        turn_id="turn", model_messages={"reply": {"phase": "final_answer", "text": "完成"}},
        iterations=1, budget_pause=None, vision_payload=None, publish_model_messages=lambda *args, **kwargs: None,
        append_timeline_event=lambda *args, **kwargs: None,
    )
    return plan


def scan(total, avatar="Model"):
    return {"tool": "vrcforge_scan_parameters", "result": {
        "ok": True, "avatarPath": avatar,
        "mergedParameterUsage": {"available": True, "totalBitUsage": total},
        "sourceDescriptorUsage": {"totalBitUsage": 114, "parameterNames": [
            {"name": "Hat", "networkSynced": True, "valueType": "Bool"},
            {"name": "Local", "networkSynced": False, "valueType": "Bool"}]},
        "referenceValueDomains": [{"name": "Hat", "menuReferences": [{"controlType": "Toggle"}]}]}}


def test_parameter_compression_requires_manual_approval_for_both_write_routes():
    from backend.approval.write_preparation import _write_policy
    from backend.host import composition
    from parameter_bit_packing import TOOL_NAME

    handlers = composition.AGENT_GATEWAY._write_handlers
    direct = handlers["vrcforge_apply_parameter_optimization"]
    assert _write_policy(direct, {"dry_run": False, "suggestions": [{"name": "Hat"}]}, None)[0]
    nested = handlers["vrcforge_unity_mcp_write"]
    for tool in ("vrc_apply_parameter_optimization", TOOL_NAME):
        assert _write_policy(nested, {"toolName": tool}, None)[0]


def test_budget_warning_reaches_public_delivery_and_does_not_assume_permission():
    delivered = deliver(scan(271))
    warning = delivered["publicMessages"][-1]["text"]
    assert "271 / 256" in warning and "15" in warning and warning in delivered["reply"]
    assert "Hat" in warning and "Local" not in warning and "确认" in warning


def test_budget_uses_latest_scan_per_avatar_and_only_warns_for_overage():
    assert deliver(scan(271), scan(256))["reply"] == "完成"
    assert "271 / 256" in deliver(scan(271), scan(255, "Other"))["reply"]
    source = scan(250)
    source["result"]["mergedParameterUsage"] = {"available": False}
    source["result"]["sourceDescriptorUsage"]["totalBitUsage"] = 260
    assert "源参数" in deliver(source)["reply"]
