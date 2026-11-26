from pathlib import Path


WORKFLOW = (
    Path(__file__).resolve().parents[1]
    / "artifacts"
    / "skills"
    / "vrcforge-avatar-wardrobe"
    / "references"
    / "workflow.md"
)
SKILL = WORKFLOW.parents[1] / "SKILL.md"
WORKFLOW_JSON = WORKFLOW.parents[1] / "workflows" / "wardrobe-authoring.json"


def test_upload_budget_warning_does_not_block_approved_local_editing():
    text = SKILL.read_text(encoding="utf-8")
    assert "区分本地制作与 Build／上传目标" in text
    assert "不能单独作为停止已获批准的本地创建或编辑的理由" in text
    assert "不要擅自关闭同步、削减面捕或修改无关参数" in text
    assert "用户要求 Build／上传时，再按相应检查结果判断是否可完成" in text
    assert "实际工具错误、目标或批准方案不一致、待审批仍按原流程处理，不得绕过" in text
    assert "未验证的上传或运行效果不得宣称通过" in text


def test_wardrobe_prompt_uses_live_execution_target_discovery():
    skill_text = SKILL.read_text(encoding="utf-8")
    workflow_text = WORKFLOW_JSON.read_text(encoding="utf-8")
    assert "vrcforge_list_execution_targets" in skill_text
    assert "vrcforge_bind_execution_target" not in skill_text
    assert '"vrcforge_list_execution_targets"' in workflow_text
    assert '"vrcforge_bind_execution_target"' not in workflow_text
    assert "头像 GlobalObjectId 一致的记录" in skill_text


def test_wardrobe_sequence_preserves_saved_clips_and_repairs_only_evidence_differences():
    text = WORKFLOW.read_text(encoding="utf-8")
    section = text.split("## 通用写入约束", 1)[1].split("## 运行观察的生命周期", 1)[0]

    assert "全量重写所有已批准 clip 矩阵" not in section
    assert "220" not in text
    assert "只修证据证明与批准目标不符的内容" in section
    assert "修改后回读真实结果，与批准差异比较" in section
    assert "验证范围包含实际受影响的依赖，而不是固定服装矩阵" in section
    assert "220" not in section
    assert "保留正确行为与源时间线" in section
    assert "执行权限与精确 preview 批准缺一不可" in section
    assert "引用发生变化时旧证据不能直接当作新证据" in text
    creation = text.split("## 从零新建与个人偏好", 1)[1]
    assert "检查、扩展、修复不进入此分支" in creation
    assert "不能把瞬时矩阵强写到过渡过程" in creation
    assert "再逐套独立回读、运行观察和视觉验收" in creation
