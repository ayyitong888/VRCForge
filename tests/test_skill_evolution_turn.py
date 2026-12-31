"""Exercise the internal planner, real VSK storage and the selected permission mode."""

import json

import pytest

from agent_handoff_legacy_receipt import projected_object
from backend.agent.planner import RuntimePlannerService
from backend.host import composition
from backend.host.gateway import AgentGateway
from backend.skills.packages import SkillPackages
from backend.host.register_skill_evolution import register_skill_evolution_writes
from tests.app_turn_fixture import bind_tool_blocks
from tests.skill_evolution_support import export_official_skill
from tests.test_dashboard_server import _TestRuntimePlannerDesktop
from tests.test_native_permission_modes import _set_mode
from tests.test_native_runtime_gateway import NativeModel, NativeTurn, call, finish, run


@pytest.mark.parametrize("mode", ["approval", "auto", "roslyn_full_auto"])
def test_chinese_comparison_then_confirmed_personal_save_at_the_native_boundary(tmp_path, monkeypatch, mode):
    name = "read-only-avatar-audit"
    audit_rule = "检查全部材质。"
    new_rule = "检查全部材质，包括禁用的 Renderer。"
    old_style = "报告只写通过或不通过。"
    chosen_style = "报告用中文列出需要复查的对象。"
    old = audit_rule + "\n" + old_style
    latest = new_rule + "\n" + old_style
    root = tmp_path
    lock = composition.SKILL_PACKAGE_WRITE_LOCK
    gateway = AgentGateway(root / "config/agent_gateway.json", root / "audit", skill_package_write_lock=lock)
    packages = SkillPackages(gateway.skills, lambda: composition.app.version, lock, gateway.local_state_write_guard)
    monkeypatch.setattr(composition, "SKILL_PACKAGES", packages)
    service = packages.skill_package_service()
    keys = service.generate_signing_keypair()
    service.designate_official_signer(keys.fingerprint, reason="isolated internal Skill turn")
    projection = root / "skills" / name / "SKILL.md"
    for version, body in (("1.0.0", old), ("1.1.0", latest)):
        archive = export_official_skill(root, service, keys.private_key_pem, version, body)
        packages.controller.import_package({"packagePath": str(archive)})
        if version == "1.0.0":
            text = projection.read_text(encoding="utf-8")
            projection.write_text(text.replace(old_style, chosen_style), encoding="utf-8")

    destination = root / "personal-audit.vsk"
    proposal = {}

    def suggest(request):
        receipt = next(m for m in request["messages"] if m.get("tool_call_id") == "read-three")
        item, = json.loads(receipt["content"])["observations"]
        versions = projected_object(item["observation"], "skillVersionComparison")
        assert versions["complete"]
        sources = versions["sources"]
        base = sources["previousOfficial"]["instructions"].splitlines()
        ours = sources["userModified"]["instructions"].splitlines()
        theirs = sources["newOfficial"]["instructions"].splitlines()
        assert base == [audit_rule, old_style]
        assert ours == [audit_rule, chosen_style] and theirs == [new_rule, old_style]
        proposal.update({
            "packageId": versions["packageId"], "baseVersion": versions["baseVersion"],
            "mergedVersion": versions["mergedVersion"], "sourceSkillName": versions["sourceSkillName"],
            "userModifiedDigest": sources["userModified"]["projectionDigest"],
            "instructions": "\n".join([theirs[0], ours[1]]),
            "skillId": "my-material-audit", "outputPath": str(destination),
        })
        return {"role": "assistant", "content": (
            f"旧版要求“{base[1]}”，会丢失复查对象。建议采用新版的“{theirs[0]}”，保留你的“{ours[1]}”"
        )}

    read = "unity_compare_skill_versions"
    save = "unity_save_personal_skill_fusion"
    model = NativeModel([
        call("load", "load_internal_tool_block", {"block": "project_environment/files", "tools": [read, save]}),
        call("read-three", read, {"userSkillName": name}),
        suggest, lambda _: call("save-selected", save, proposal), finish,
    ])
    for tool_name in ("vrcforge_load_internal_tool_block", "vrcforge_compare_skill_versions"):
        tool = composition.AGENT_GATEWAY._tools[tool_name]
        handler = packages.compare_skill_versions_sync if tool_name == "vrcforge_compare_skill_versions" else tool.handler
        gateway.register_tool(tool.name, tool.description, tool.category, handler, write=False)
    register_skill_evolution_writes(
        register_write_handler=gateway.approval_transactions.register_write_handler, skill_packages=packages,
    )
    monkeypatch.setattr(composition, "AGENT_GATEWAY", gateway)
    gateway.bind_runtime_planner(RuntimePlannerService(
        catalog=composition.create_runtime_planner_catalog(), desktop=_TestRuntimePlannerDesktop(gateway),
        model=model, turn=NativeTurn(),
    ))
    bind_tool_blocks(monkeypatch, composition, gateway)
    _set_mode(gateway, mode)
    before = service.load_registry()
    transactions = gateway.approval_transactions
    try:
        comparison = run(gateway, tmp_path, message="帮我对比材质检查 Skill 的旧官方版、我的改稿和新版，先提方案。")
        assert chosen_style in comparison["plan"]["reply"] and new_rule in comparison["plan"]["reply"]
        assert not destination.exists() and not transactions.list_approvals()
        assert service.load_registry() == before

        result = run(gateway, tmp_path, clientTurnId="choose-fusion",
                     message=f"采用这份方案，保存到个人层，导出到 {destination}。")
        if mode == "roslyn_full_auto":
            assert result["plan"]["nextStep"] == "done"
            assert not any(row["status"] == "pending" for row in transactions.list_approvals())
        else:
            assert result["write"]["status"] == "awaiting_approval"
            assert not destination.exists()
            approval_id = result["approval_id"]
            transactions.approve(approval_id)
            applied = transactions.apply_approved({"approval_id": approval_id})
            assert applied["status"] == "done", applied
        personal = (root / "skills/my-material-audit/SKILL.md").read_text(encoding="utf-8")
        assert proposal["instructions"] in personal and old_style not in personal
        assert destination.is_file() and chosen_style in projection.read_text(encoding="utf-8")
    finally:
        gateway.continuations.shutdown_runtime_continuations(0)
