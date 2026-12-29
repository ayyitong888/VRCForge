from __future__ import annotations

import json
import runpy
from pathlib import Path

import pytest

from backend.host import composition
from backend.skills.catalog import RUNTIME_SKILL_SUPPORT_MAX_FILES, parse_skill_markdown
from skill_packages import SkillPackageService
from test_skill_package_projection_service import _projection


ROOT = Path(__file__).resolve().parents[1]
ARTIFACTS = ROOT / "artifacts" / "skills"
CASES = (
    ("vrcforge-avatar-wardrobe", "com.vrcforge.skills.avatar_wardrobe", "VRChat 衣柜制作", False),
    ("vrcforge-avatar-hairstyle", "com.vrcforge.skills.avatar_hairstyle", "VRChat 发型切换", False),
    ("vrcforge-avatar-accessory-switch", "com.vrcforge.skills.avatar_accessory_switch", "VRChat 饰品安装与开关", False),
    ("vrcforge-avatar-expression-menu", "com.vrcforge.skills.avatar_expression_menu", "VRChat 菜单制作", False),
    ("vrcforge-avatar-animation", "com.vrcforge.skills.avatar_animation", "VRChat 动画与体型补偿", False),
    ("vrcforge-avatar-breast-physics-audit", "com.vrcforge.skills.avatar_breast_physics_audit", "VRChat 胸部动态骨骼检查", True),
    ("vrcforge-avatar-audit", "com.vrcforge.skills.avatar_audit", "VRChat Avatar 检查与验收", True),
)
ALL_OFFICIAL_SOURCE_ROOTS = (
    ROOT / "examples" / "skill-packages" / "vrcforge-avatar-head-transplant",
    ROOT / "examples" / "skill-packages" / "vrcforge-avatar-part-transplant",
    *(ARTIFACTS / slug for slug, _package_id, _title, _read_only in CASES),
)
BOOTH_EVIDENCE_LOCAL_READ_TOOLS = {
    "vrcforge_list_directory",
    "vrcforge_find_files",
    "vrcforge_read_text_file",
}


def _json(path: Path) -> dict[str, object]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    return payload


@pytest.mark.parametrize("root", ALL_OFFICIAL_SOURCE_ROOTS, ids=lambda path: path.name)
def test_official_avatar_package_runtime_projection_preserves_declared_content(
    tmp_path: Path, root: Path,
) -> None:
    manifest = _json(root / "manifest.json")
    parsed = parse_skill_markdown(root / "SKILL.md")
    target = tmp_path / "skills" / str(manifest["skill_name"])
    service = _projection(tmp_path / "skills")

    service.project_installed(root, manifest)

    assert (target / "SKILL.md").read_bytes() == (root / "SKILL.md").read_bytes()
    for relative in parsed["supportFiles"]:
        assert (target / relative).read_bytes() == (root / relative).read_bytes()


@pytest.mark.parametrize(
    "slug,package_id,title,read_only",
    [
        pytest.param(*case, id=case[0])
        for case in CASES
    ],
)
def test_avatar_domain_skills_are_agentic_bounded_and_use_real_tools(
    slug: str, package_id: str, title: str, read_only: bool
) -> None:
    root = ARTIFACTS / slug
    manifest = _json(root / "manifest.json")
    skill = parse_skill_markdown(root / "SKILL.md")
    workflow = _json(root / manifest["entrypoints"]["workflow"])
    external_execution = {
        tool["name"]
        for tool in composition.AGENT_GATEWAY.build_external_mcp_tools(
            "execution", tool_blocks=["*"]
        )
    }

    assert manifest["id"] == package_id
    assert manifest["skill_name"] == slug
    assert manifest["name"] == skill["title"] == title
    assert manifest["execution"] == "agentic"
    assert "executionPlan" not in manifest["entrypoints"]
    assert not (root / "workflows" / "execution-plan.json").exists()
    assert len(skill["supportFiles"]) == (3 if slug == "vrcforge-avatar-wardrobe" else 2)
    assert len(skill["supportFiles"]) <= RUNTIME_SKILL_SUPPORT_MAX_FILES
    expected_support_files = {
        manifest["entrypoints"]["workflow"],
        manifest["entrypoints"]["guide"],
    }
    if slug == "vrcforge-avatar-wardrobe":
        expected_support_files.add("references/physbone-preset-integration.md")
    assert set(skill["supportFiles"]) == expected_support_files
    internal_execution = {
        tool.runtime_name
        for tool in composition.create_runtime_planner_catalog().read(
            "execution", project_context_active=True,
        ).routable_tools
    }
    assert workflow["schema"] == "vrcforge.skill-package.workflow.v1"
    assert workflow["selfContained"] is True
    assert workflow["requiresOtherSkills"] == []
    expected_sources = [
        "mature_community_guides",
        "asset_author_instructions",
        "official_documentation",
    ]
    if slug in {"vrcforge-avatar-animation", "vrcforge-avatar-wardrobe"}:
        expected_sources = ["asset_author_instructions", "official_documentation", "mature_community_guides"]
    assert workflow["uncertaintyPolicy"]["consult"] == expected_sources
    expected_uncertainty = {
        "capabilityGap": True,
        "ready": False,
        "action": "stop_and_report",
    }
    if slug == "vrcforge-avatar-wardrobe":
        expected_uncertainty.update(
            action="stop_and_report_before_writes",
            after="allowed_read_paths_or_actual_capability_or_task_budget_exhausted",
        )
    assert workflow["uncertaintyPolicy"]["onInsufficientEvidence"] == expected_uncertainty
    declared = set(skill.get("recommendedTools") or skill["allowedTools"])
    assert all(
        tool in declared
        for step in workflow["steps"]
        for tool in [step["tool"], *step.get("tools", [])]
    )
    write_steps = [step for step in workflow["steps"] if step["writes"]]
    if read_only:
        planning_tools = {
            tool["name"]
            for tool in composition.AGENT_GATEWAY.build_external_mcp_tools(
                "planning", tool_blocks=["*"]
            )
        }
        assert skill["permissionMode"] == "read_only"
        assert set(skill["allowedTools"]) <= planning_tools
        assert set(manifest["permissions"]) <= {
            "read_project", "unity_scan_scene", "unity_run_validation"
        }
        assert not write_steps
        assert workflow["approval"]["required"] is False
        assert workflow["checkpoint"]["required"] is False
    else:
        assert skill["permissionMode"] == "approval_required"
        assert "write_project_files" in manifest["permissions"]
        assert write_steps
        assert all(step["runtimePermissionGateRequired"] is True for step in write_steps)
        assert all(step["runtimeApprovalRequired"] is True for step in write_steps)
        assert workflow["approval"]["required"] is True
        assert workflow["checkpoint"]["required"] is True
        assert workflow["rollback"]["requiresSeparateApproval"] is True

    missing = declared - (internal_execution & external_execution)
    assert not missing


def test_wardrobe_skill_preserves_capabilities_without_project_presets() -> None:
    root = ARTIFACTS / "vrcforge-avatar-wardrobe"
    manifest = _json(root / "manifest.json")
    workflow = _json(root / manifest["entrypoints"]["workflow"])
    skill = parse_skill_markdown(root / "SKILL.md")
    assert manifest["version"] == "1.1.49"
    assert not skill.get("allowedTools")
    assert {
        "vrcforge_setup_outfit", "vrcforge_add_wardrobe_outfit",
        "vrcforge_ensure_expression_parameter", "vrcforge_ensure_animator_state",
        "vrcforge_write_animation_curve", "vrcforge_ensure_expression_menu_control",
        "vrcforge_get_runtime_observation", "vrcforge_scan_inbound_reference_closure",
    } <= set(skill["recommendedTools"])
    assert workflow["selectionPolicy"]["presetProjectDesign"] is False
    assert workflow["steps"][0]["name"] == "inspect_local_author_instructions"
    assert workflow["steps"][0]["writes"] is False
    assert all(step["optional"] for step in workflow["steps"][1:])
    contract = workflow["communityWardrobeContract"]
    assert not {"name", "type", "default", "saved", "synced"} & contract["selector"].keys()
    assert "newBasicDefaults" not in contract["fx"]
    assert contract["fx"]["existingVerifiedMustPreserve"] is True
    assert contract["animation"]["repairStableValueOnlyWhenEvidenceDiffers"] is True
    assert contract["animation"]["noUnapprovedBindingDeletion"] is True
    assert contract["protectedSystems"]["preserveAllUserConfiguredPhysics"] is True
    assert contract["menu"]["preserveUserApprovedRootStructure"] is True
    assert not {"targetProjectRootControls", "targetProjectWardrobeParent"} & contract["menu"].keys()
    assert contract["replacementCleanup"]["deleteRequiresSeparateApproval"] is True
    assert contract["replacementCleanup"]["neverDeleteSourceAvatarOrSourceAsset"] is True
    assert contract["runtimeEvidence"]["observationLifecycle"]["completedDoesNotMeanVisualAcceptance"] is True
    assert contract["perOutfitGate"]["editModeDefaultStateEnforcement"] is True
    assert contract["perOutfitGate"]["editModeDefaultStateScope"] == "managed_wardrobe_only"
    assert workflow["requiresOtherSkills"] == []


@pytest.mark.parametrize(
    "root",
    [
        root
        for root in ALL_OFFICIAL_SOURCE_ROOTS
        if parse_skill_markdown(root / "SKILL.md")["permissionMode"] != "read_only"
    ],
    ids=lambda path: path.name,
)
def test_avatar_authoring_packages_start_with_local_author_evidence(
    root: Path,
) -> None:
    manifest = _json(root / "manifest.json")
    skill = parse_skill_markdown(root / "SKILL.md")
    workflow = _json(root / manifest["entrypoints"]["workflow"])

    shared = ARTIFACTS / "_shared" / "common-avatar-rules.md"
    assert workflow["authorGuidance"] == f"references/{shared.name}"
    assert workflow["authorGuidance"] in skill["body"]
    assert "boothAssetEvidenceContract" not in workflow
    declared = set(skill.get("recommendedTools") or skill["allowedTools"])
    assert set(BOOTH_EVIDENCE_LOCAL_READ_TOOLS) <= declared
    assert set(BOOTH_EVIDENCE_LOCAL_READ_TOOLS) <= {
        tool["name"]
        for tool in composition.AGENT_GATEWAY.build_external_mcp_tools(
            "planning", tool_blocks=["*"]
        )
    }
    assert "vrcforge_web_search" not in declared
    assert "vrcforge_web_fetch" not in declared
    assert "vrcforge_read_local_image" not in declared
    evidence_step = workflow["steps"][0]
    assert evidence_step["name"] == "inspect_local_author_instructions"
    assert evidence_step["writes"] is False
    assert evidence_step["tool"] == "vrcforge_list_directory"
    assert set(evidence_step["tools"]) <= BOOTH_EVIDENCE_LOCAL_READ_TOOLS


def test_booth_web_and_image_readers_are_internal_only_in_public_mcp_inventory() -> None:
    public = {
        tool["name"]
        for tool in composition.AGENT_GATEWAY.build_external_mcp_tools(
            "execution", tool_blocks=["*"]
        )
    }
    assert BOOTH_EVIDENCE_LOCAL_READ_TOOLS <= public
    assert not public & {
        "vrcforge_web_search", "vrcforge_web_fetch", "vrcforge_read_local_image"
    }


def test_new_wardrobe_guidance_requires_reference_and_bounded_delivery_checks() -> None:
    root = ARTIFACTS / "vrcforge-avatar-wardrobe"
    body = (root / "SKILL.md").read_text(encoding="utf-8")
    guide = (root / "references/workflow.md").read_text(encoding="utf-8")
    assert "references/workflow.md" in body and "workflows/wardrobe-authoring.json" in body
    defaults = _json(root / "workflows/wardrobe-authoring.json")["newBuildDefaults"]
    assert defaults["requiresVerifiedNoExistingWardrobeInScope"]
    assert defaults["emptyOrFailedReadDoesNotProveAbsence"]
    assert {"inspect_existing", "extend_existing", "repair_existing"} <= set(defaults["excludedOperations"])
    assert defaults["design"]["referenceProjectIsNotUniversalDefault"]
    assert "从零新建" in body and "从零新建" in guide


def test_wardrobe_guidance_distinguishes_default_outfits_and_local_verification(tmp_path: Path) -> None:
    root = ARTIFACTS / "vrcforge-avatar-wardrobe"
    _projection(tmp_path / "skills").project_installed(root, _json(root / "manifest.json"))
    installed = tmp_path / "skills" / root.name
    body = (installed / "SKILL.md").read_text(encoding="utf-8")
    guide = (installed / "references/workflow.md").read_text(encoding="utf-8")
    assert "整套互斥" in body and "单件" in body and "混搭" in body
    assert "当前套装、部位和改后状态" in body and "全身图只判断整套切换" in body
    assert "实际所见" in body and "疑似" in body and "看不清" in body
    assert "其他套装" in guide and "LOD" in guide and "原模内衣" in guide
    for text in (body, guide):
        assert "逐步审批、自动审批、完全权限" in text and "Gesture Manager" in text
        assert "观察需另行明确批准" not in text and "仅在用户批准运行方案后启动" not in text


def test_wardrobe_physbone_reference_preserves_author_initialization_boundary() -> None:
    root = ARTIFACTS / "vrcforge-avatar-wardrobe"
    body = (root / "SKILL.md").read_text(encoding="utf-8")
    reference = (root / "references/physbone-preset-integration.md").read_text(encoding="utf-8")
    assert "references/physbone-preset-integration.md" in body
    assert "wataameya → MarshmallowPB" in reference
    assert "marshmallow_PB_Setup" in reference
    assert "marshmallow_PB_L" in reference and "marshmallow_PB_R" in reference
    assert "Breast_L" in reference and "Breast_R" in reference
    assert "wataameya.marshmallow_PB.ndmf.marshmallow_PB_MA" in reference
    assert "_avatar" in reference and "_Breast_L" in reference and "_Breast_R" in reference
    assert "4A0AB2945F54312B2DAB47F1736CCD4407B85DCA8A5706C47E241E13DF40BF0C" in reference
    assert "初始化可能覆盖 PhysBone 字段" in body
    assert "Run the author's normal initialization or preset selection first" in reference
    assert "不要添加另一个副本" in reference
    assert "C# component namespace" in reference


def test_animation_replacement_guidance_requires_driver_retirement_and_runtime_checks() -> None:
    root = ARTIFACTS / "vrcforge-avatar-animation"
    body = (root / "SKILL.md").read_text(encoding="utf-8")
    guide = (root / "references/workflow.md").read_text(encoding="utf-8")
    assert "替换同一功能" in body and "替换同一功能" in guide
    for boundary in ("旧/新驱动", "临时共存", "结束条件", "新链路验证后", "bindings", "neutral", "开/关", "手势", "运行冲突"):
        assert boundary in guide
    assert "schema 明确支持" in guide and "delete_layer" in guide
    assert "不改无关层、参数域或源资产" in guide
    assert "当前权限策略" in guide and "限定预算" in guide and "恢复原 Play 状态" in guide


@pytest.mark.parametrize("slug,package_id,title,read_only", CASES, ids=[case[0] for case in CASES])
def test_avatar_domain_skills_export_as_signed_agentic_packages(
    tmp_path: Path, slug: str, package_id: str, title: str, read_only: bool
) -> None:
    root = ARTIFACTS / slug
    service = SkillPackageService(tmp_path / "store", vrcforge_version="1.7.9")
    signer = service.generate_signing_keypair()
    package = service.export_release(root, tmp_path / f"{slug}.vsk", signer.private_key_pem)
    preview = service.inspect_package(package.package_path)

    assert preview.signature_status == "signed"
    assert preview.signer_fingerprint == signer.fingerprint
    assert preview.manifest["id"] == package_id
    assert preview.manifest["name"] == title
    assert preview.manifest["version"] == _json(root / "manifest.json")["version"]
    assert preview.manifest["execution"] == "agentic"
    assert ("write_project_files" in preview.manifest["permissions"]) is not read_only


def test_official_preparation_replaces_old_avatar_bundle_with_nine_real_domains() -> None:
    helper = runpy.run_path(
        str(ROOT / "scripts" / "prepare_official_workflows.py")
    )
    packages = helper["PACKAGES"]
    expected_ids = {
        "com.vrcforge.workflows.avatar_head_transplant",
        "com.vrcforge.workflows.avatar_part_transplant",
        *(case[1] for case in CASES),
    }

    assert len(packages) == len(expected_ids) == 9
    assert {item[0] for item in packages} == expected_ids
    assert helper["LEGACY_PACKAGE_ID"] == "community.personal.avatar-authoring-workflow"
    assert helper["LEGACY_PACKAGE_ID"] not in expected_ids
