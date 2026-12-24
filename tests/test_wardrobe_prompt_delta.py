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
    assert "Build 同步参数超限如实报告，但不单独阻断已获批准的本地编辑" in text
    assert "未经授权不动作者组件或用户物理配置" in text
    assert "每次写入经现有 preview、审批和 checkpoint，写后独立读回" in text
    assert "保留脸、表情、口型和面捕键及驱动" in text


def test_wardrobe_prompt_uses_live_execution_target_discovery():
    skill_text = SKILL.read_text(encoding="utf-8")
    workflow_text = WORKFLOW_JSON.read_text(encoding="utf-8")
    assert "vrcforge_list_execution_targets" in skill_text
    assert "vrcforge_bind_execution_target" not in skill_text
    assert '"vrcforge_list_execution_targets"' in workflow_text
    assert '"vrcforge_bind_execution_target"' not in workflow_text
    assert "按头像 `globalObjectId` 选出唯一记录" in skill_text


def test_wardrobe_sequence_preserves_saved_clips_and_repairs_only_evidence_differences():
    text = WORKFLOW.read_text(encoding="utf-8")
    section = text.split("## 5. 写入、解包与作者物理组件", 1)[1].split("## 6. 运行观察与面捕边界", 1)[0]

    assert "全量重写所有已批准 clip 矩阵" not in section
    assert "220" not in text
    assert "写后读回实际状态与受影响依赖，保留无关层与来源资产" in section
    assert "220" not in section
    assert "新建写入仍经 preview、审批和 checkpoint" in text
    creation = text.split("## 7. 从零新建与个人偏好", 1)[1]
    assert "检查/扩展/修复或读取失败不进此分支" in creation
    assert "逐套完成安装读回、开关/恢复/形态补偿核对及多角度检查" in creation
