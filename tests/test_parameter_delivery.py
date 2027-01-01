from types import SimpleNamespace

from backend.agent.settlement import settle_public_reply


def notices(*steps, reply="完成"):
    events = []
    plan, _, _ = settle_public_reply(
        {"nextStep": "done", "steps": list(steps)}, handoff_terminal=None,
        task_loop=SimpleNamespace(snapshot=lambda: {"actions": []}), assess_task_terminal=lambda plan: plan,
        native_binding=False, last_plan={}, params={}, native_turn=SimpleNamespace(settle=lambda plan: None),
        turn_id="turn", model_messages={"reply": {"phase": "final_answer", "text": reply}},
        iterations=1, budget_pause=None, vision_payload=None, publish_model_messages=lambda *args, **kwargs: None,
        append_timeline_event=lambda kind, **payload: events.append((kind, payload)),
    )
    assert plan["reply"] == reply
    assert [item["text"] for item in plan["publicMessages"]] == [reply]
    return [event["summary"] for kind, event in events
            if kind == "assistant" and event["author_role"] == "runtime" and event["status"] == "notice"]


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


def test_budget_warning_is_delivered_separately_without_another_model_or_write_call(tmp_path):
    from tests.test_native_runtime_gateway import call, finish, run, setup_gateway

    tool = "vrcforge_scan_parameters"
    gateway, model, _ = setup_gateway(tmp_path, [
        call("scan", tool, {"avatarPath": "Model", "projectPath": str(tmp_path)}), finish,
    ])
    gateway.register_tool(tool, "Read parameter costs.", "read/debug", lambda args: scan(271, args["avatarPath"])["result"],
                          write=False)
    result = run(gateway, tmp_path, message="Check the synchronized parameter budget for Model.")
    assert len(model.requests) == 2
    assert [step["tool"] for step in result["steps"]] == [tool]
    assert result["plan"]["nextStep"] == "done"
    assert result["plan"]["reply"] == result["plan"]["summary"] == "Checked"
    assert [m["text"] for m in result["plan"]["publicMessages"]] == ["Checked"]
    answer, notice = [e["payload"] for e in result["timeline"] if e["kind"] == "assistant"]
    assert answer["authorRole"] == "model" and answer["summary"] == "Checked"
    assert notice["authorRole"] == "runtime" and notice["status"] == "notice"
    warning = notice["summary"]
    assert "Model" in warning and "271 / 256" in warning and "15" in warning
    assert "Hat" in warning and "Local" not in warning and "确认" in warning


def test_budget_uses_latest_scan_per_avatar_and_only_warns_for_overage():
    assert not notices(scan(271), scan(256))
    warning, = notices(scan(271), scan(271), scan(255, "Other"))
    assert warning.count("271 / 256") == 1 and "Other" not in warning
    source = scan(250)
    source["result"]["mergedParameterUsage"] = {"available": False}
    source["result"]["sourceDescriptorUsage"]["totalBitUsage"] = 260
    warning, = notices(source)
    assert "源参数" in warning and "260 / 256" in warning and "NDMF" not in warning
    source["result"]["mergedParameterUsage"] = {"available": True, "totalBitUsage": 260}
    warning, = notices(source)
    assert warning.count("260 / 256") == 1 and "源参数" in warning and "NDMF" in warning


def test_only_unreported_overruns_reach_the_notice():
    assert not notices(scan(271), reply="构建前合并估算为 271 / 256 bit，超出 15 bit。")
    assert not notices(scan(271), reply="同步参数 **271/256** bits")
    assert not notices(scan(271), reply="同步参数 271 bit，超过 15 bit。")
    assert not notices(scan(271), reply="使用了 271 bits（上限 256 bits）")
    warning, = notices(scan(271), scan(271, "Other"), reply="Model 的同步预算 271/256 bit。")
    assert "Other" in warning and "Model" not in warning
    warning, = notices(scan(271), scan(271, "Model2"), reply="Model2 271 / 256 bit。")
    assert "Model" in warning and "Model2" not in warning
    assert notices(scan(271), reply="旧版记录为 1271/256，当前未核实。")


def test_failed_or_missing_measurements_do_not_generate_or_clear_a_warning():
    failed = scan(300)
    failed["result"]["ok"] = False
    assert not notices(failed, {"tool": "vrcforge_scan_parameters", "historical": True})
    incomplete = {"tool": "vrcforge_scan_parameters", "result": {"ok": True, "avatarPath": "Model"}}
    warning, = notices(scan(271), failed, incomplete, dict(scan(256), status="failed"))
    assert "271 / 256" in warning and "300" not in warning
