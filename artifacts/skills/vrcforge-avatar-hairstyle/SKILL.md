---
name: vrcforge-avatar-hairstyle
title: VRChat 发型切换
description: Create or maintain one VRChat hairstyle switch by preserving existing Avatar parameters, menu paths and animation timing, or proposing a default selector design for new work.
permission-mode: approval_required
risk-level: high
entrypoint-tool: vrcforge_list_avatars
allowed-tools:
  - vrcforge_list_directory
  - vrcforge_find_files
  - vrcforge_read_text_file
  - vrcforge_list_avatars
  - vrcforge_read_avatar_descriptor
  - vrcforge_scan_avatar_controls
  - vrcforge_scan_parameters
  - vrcforge_scan_fx_animator
  - vrcforge_scan_animation_bindings
  - vrcforge_inspect_skinned_mesh_bone_usage
  - vrcforge_scan_modular_avatar
  - vrcforge_preview_add_modular_avatar_component
  - vrcforge_add_modular_avatar_component
  - vrcforge_preview_manage_expression_parameters
  - vrcforge_manage_expression_parameters
  - vrcforge_preview_manage_fx_animator
  - vrcforge_manage_fx_animator
  - vrcforge_preview_write_animation_curve
  - vrcforge_write_animation_curve
  - vrcforge_preview_manage_expression_menu
  - vrcforge_manage_expression_menu
  - vrcforge_preview_ensure_expression_parameter
  - vrcforge_ensure_expression_parameter
  - vrcforge_preview_ensure_animator_state
  - vrcforge_ensure_animator_state
  - vrcforge_preview_ensure_expression_menu_control
  - vrcforge_ensure_expression_menu_control
  - vrcforge_run_validation_report
  - vrcforge_build_test_readiness
support-files:
  - workflows/hairstyle.json
  - references/workflow.md
---

# VRChat 发型切换

## 目标与红线
1. **沿用已有结构**：维护已有 Avatar 时，先读现有菜单、参数、FX 和恢复路径，保留原有的参数类型、菜单位置、动画时序与独立/互斥语义；不因选项数量变化自动迁移 Bool/Int（显式授权迁移走 `hair_int_migration`）。
2. **从零新建时的默认建议**：仅在从零新建互斥发型切换且用户未指定技术结构时，参考 VRC School 的省参数建议（少于 8 个互斥选项可用 Bool，8 个及以上用单组 Int）。这是新建时的项目默认建议，不是平台强制规则，也不是“所有用户已确认”的预设偏好；用户只需要选实际效果（如互斥还是可叠戴），具体参数类型与实现由 Agent 拟定并放进 preview。
3. **观察边界**：配置读回、对象启用或验证报告通过，都不替代实际视图检查与运行态切换效果。

## 什么时候使用 / 不使用
- **使用**：新增、调整或检查一个独立发型切换。
- **不使用**：整套服装、独立饰品、跨 Avatar 配件移植、面捕替换或未经单独允许的整组参数迁移。

## 按需研究与能力边界
- 先扫素材本地 README、安装说明与依赖；有明确前置就照做，没特殊要求直接安装。装完异常、拿不准或本地说明不足时，再查商品页、官方文档或社区解法（社区旧帖仅作线索，动手前对照本地版本核实）。内部 Agent 受工具范围限制时可通过 `vrcforge_exit_skill` 临时退出研究再按需重读。
- 涉及贴图替换时先区分底图、局部补充、overlay、decal、alpha、mask，不凭文件名直接替换 MainTex；付费资产保持本地。

## 核心实操
1. **骨骼与物理保护**：实际绑定是 Head Bone Proxy 时才使用对应 MA 组件原子；保留发型局部骨链、PhysBone、collider 与 prefab 根，不把独立头发骨骼盲目合并进主骨架。
2. **动画与 OFF Motion**：按现场 Write Defaults、默认头发恢复路径与动画证据判断 OFF 空 Motion 是否有效（有效则保留，确认错误且获批准才修），不强制 `time=0`。
3. **写后回读**：每笔写入经过当前权限策略、精确 preview 与 checkpoint，写后回读完整 `菜单 → 参数 → FX → 动画 → 发型对象` 链；回滚需单独确认。

详细步骤见 [操作说明](references/workflow.md) 和 [工作流契约](workflows/hairstyle.json)。
