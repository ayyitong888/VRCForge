---
name: vrcforge-avatar-accessory-switch
title: VRChat 饰品安装与开关
description: Install or maintain one VRChat accessory switch using the user's confirmed design for new work and preserving existing Avatar parameters, menu paths, animation timing and proven attachment structure.
permission-mode: approval_required
risk-level: high
entrypoint-tool: vrcforge_list_avatars
allowed-tools:
  - vrcforge_list_directory
  - vrcforge_find_files
  - vrcforge_read_text_file
  - vrcforge_list_avatars
  - vrcforge_read_avatar_descriptor
  - vrcforge_get_gameobject
  - vrcforge_get_property
  - vrcforge_preview_unpack_prefab
  - vrcforge_unpack_prefab
  - vrcforge_inspect_skinned_mesh_bone_usage
  - vrcforge_scan_modular_avatar
  - vrcforge_scan_inbound_reference_closure
  - vrcforge_scan_parameters
  - vrcforge_scan_fx_animator
  - vrcforge_scan_animation_bindings
  - vrcforge_scan_avatar_controls
  - vrcforge_preview_add_modular_avatar_component
  - vrcforge_add_modular_avatar_component
  - vrcforge_preview_ensure_expression_parameter
  - vrcforge_ensure_expression_parameter
  - vrcforge_preview_manage_expression_parameters
  - vrcforge_manage_expression_parameters
  - vrcforge_preview_ensure_animator_state
  - vrcforge_ensure_animator_state
  - vrcforge_preview_write_animation_curve
  - vrcforge_write_animation_curve
  - vrcforge_preview_ensure_expression_menu_control
  - vrcforge_ensure_expression_menu_control
  - vrcforge_preview_constraint_sources
  - vrcforge_set_constraint_sources
  - vrcforge_preview_unity_constraint_conversion
  - vrcforge_convert_unity_constraint
  - vrcforge_capture_screenshot
  - vrcforge_call_user
  - vrcforge_select_scene_object
  - vrcforge_preview_manage_fx_animator
  - vrcforge_manage_fx_animator
  - vrcforge_preview_manage_expression_menu
  - vrcforge_manage_expression_menu
  - vrcforge_run_validation_report
  - vrcforge_build_test_readiness
support-files:
  - workflows/accessory-switch.json
  - references/workflow.md
---

# VRChat 饰品安装与开关

## 目标与红线
1. **现状优先**：维护已有 Avatar 时按现场证据保留原有参数、菜单路径、动画时序和有效挂载结构，不强制套用独立 Bool、固定菜单路径或 `time=0`。
2. **新建按设计**：新建开关采用用户确认的参数、菜单与动画方案；不和跨 Avatar 提取/移植配件混为一谈。
3. **观察边界**：对象启用（`activeSelf=true`）、Renderer 存在、权重归零或静态读回成功，都不等于视觉外观完整或运行态正常。

## 什么时候使用 / 不使用
- **使用**：给目标 Avatar 安装或调整用户指定的饰品开关。
- **不使用**：整套服装 Setup Outfit、盲目替换已经有效的 constraint、未经授权的外部资源、暴露隐藏参数或跨 Avatar 批量复制。

## 观察、验收与按需研究
- 按参考图与接触点对齐，自查正面与能看清接触面的斜侧近景。取景、验收和提问时机见[公共约定](references/common-avatar-rules.md#观察验收与提问时机)。
- 需要用户手调位置时用 `vrcforge_select_scene_object` 选中目标并写明部位，交回后读回变换和绑定。
- 查阅作者说明或处理贴图时见[素材说明与按需研究](references/common-avatar-rules.md#素材说明与按需研究)。

## 核心实操
1. **Prefab 解包**：修改场景中 Prefab instance 前，先调用只读 `vrcforge_preview_unpack_prefab` 核对 `globalObjectId`、源 `prefabGuid`、`dependencyHash` 与 `scenePath`，再经正式审批和 checkpoint 调用 `vrcforge_unpack_prefab`（`mode=completely`，不给写工具传 `preview=true`）；解包后重绑定并持久读回新对象身份。保留源 prefab、作者 MA 组件、骨架、动画与约束引用（普通材质字段写入按材质工具契约处理）。
2. **挂载分型**：按真实结构区分 MA Bone Proxy、Unity ParentConstraint、VRChat VRCParentConstraint、已有 MA constraint 或受权重骨骼，不因习惯替换有效约束。
3. **双向关联清理**：删菜单时同步清理不再使用的 Expression Parameters 和 Animator 参数；删参数时同步处理引用它的菜单控件与驱动；保留仍服务其他功能的共享用途，不顺手删饰品对象、共享动画或源资产。FX 行为改变时只复查受影响开关与恢复路径。
4. **面捕与审批边界**：普通面捕编辑态配置读回与 Play 运行验收分开报告。每笔写入经过当前权限策略、精确 preview 与 checkpoint 并写后读回；回滚需单独批准。

详细步骤见 [操作说明](references/workflow.md) 和 [工作流契约](workflows/accessory-switch.json)。
