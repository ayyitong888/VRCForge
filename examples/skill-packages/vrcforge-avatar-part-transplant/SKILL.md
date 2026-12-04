---
name: vrcforge-avatar-part-transplant
title: VRChat 配件移植
description: Copy one bounded hair, ear, tail, accessory, mesh, or supporting branch from a source VRChat avatar into a target avatar; use when dependencies and attachment motion must be preserved, not for whole-avatar copying or donor deletion.
permission-mode: approval_required
risk-level: high
allowed-tools:
  - vrcforge_list_directory
  - vrcforge_find_files
  - vrcforge_read_text_file
  - vrcforge_list_avatars
  - vrcforge_read_avatar_descriptor
  - vrcforge_get_gameobject
  - vrcforge_get_property
  - vrcforge_scan_inbound_reference_closure
  - vrcforge_inspect_skinned_mesh_bone_usage
  - vrcforge_inspect_skinned_mesh_deformation
  - vrcforge_scan_animation_bindings
  - vrcforge_scan_avatar_controls
  - vrcforge_scan_parameters
  - vrcforge_scan_fx_animator
  - vrcforge_preview_scene_object_duplicate
  - vrcforge_duplicate_scene_object
  - vrcforge_reparent_gameobject
  - vrcforge_set_property
  - vrcforge_set_gameobject_active
  - vrcforge_preview_setup_outfit
  - vrcforge_setup_outfit
  - vrcforge_preview_atomic_reference_rename
  - vrcforge_atomic_reference_rename
  - vrcforge_preview_add_modular_avatar_component
  - vrcforge_add_modular_avatar_component
  - vrcforge_preview_ensure_expression_parameter
  - vrcforge_preview_ensure_animator_state
  - vrcforge_preview_ensure_expression_menu_control
  - vrcforge_ensure_expression_parameter
  - vrcforge_ensure_animator_state
  - vrcforge_ensure_expression_menu_control
  - vrcforge_gesture_manager_enter_play_mode
  - vrcforge_gesture_manager_set_parameter
  - vrcforge_capture_status
  - vrcforge_capture_screenshot
  - vrcforge_build_test_readiness
  - vrcforge_build_test_avatar
support-files:
  - workflows/avatar-part-transplant.json
  - references/workflow.md
---

# VRChat 配件移植

## 目标与红线
1. **授权与默认路线**：仅操作用户合法拥有且许可改作的源模型。默认全程在 Unity 内完成（复制准确分支 → 挂载定位 → 闭合引用 → Play 态验证）；Blender、MochiFitter 或 Module Creator 仅在证实有网格形状、异体权重或导出需求时才作为外部后备。VRCForge 无 Module Creator 导出原子，若确实需要，返回 `capabilityGap=true`、`ready=false` 及 `failureCause=module_creator_export_atom_unavailable`。
2. **版本与隔离**：需要 VRCForge 1.7.9+（底部视角与因果契约，低于则返回 `ready=false`）。先复制到未启用的目标暂存分支，核对闭环通过后再启用；绝不修改或删除来源模型，也**绝不缩放目标身体或骨架**，不复制来源 Avatar Descriptor、Pipeline Manager 或全身 Animator。
3. **时间盒与观察边界**：单步超过 20 分钟仍无可见候选时停下截图问方向。权重归零、对象启用（`activeSelf=true`）、Renderer 存在、静态读回或 Build 成功，都不等于视觉外观完整或运行态正常（本配置是 VRCForge 项目验收标准，not a VRChat or Unity standard）。

## 观察、验收时机与按需研究
- **按需取景与默认集中验收**：根据挂载部位与遮挡补拍必要角度（刚性小件不凑五视角，底部遮挡依赖件才用真 `Bottom` 视角），中间由 Agent 自查自修，完成后统一提交给用户验收（用户另有指定除外）。只在真实偏好冲突、授权缺口、不可逆取舍或实际阻断时提前 `vrcforge_call_user`；调用后会阻塞等待回复。
- **按需研究**：先扫本地 README 与安装说明；本地不足、方法拿不准或操作异常时，再查商品页、官方文档或社区线索（对照本地版本核实）。内部 Agent 受工具范围限制时可通过 `vrcforge_exit_skill` 临时退出研究再按需重读。贴图先分清底图、局部补充、overlay、decal、alpha、mask，不凭文件名直接替换 MainTex；付费资产保持本地。

## 先分型，再选路线
写入前先根据实际蒙皮、骨链与引用盘点分清以下五类之一，**严禁张冠李戴**：
1. **`rigid`（刚性配件：眼镜/耳环/发卡/武器/刚性翼）**：无来源身体蒙皮。直接挂载到精确目标骨或添加 `MA Bone Proxy`（用户已手调好位置时用 `As child keep world pose`），微调局部 TRS；**Never run Setup Outfit or Merge Armature**。不做权重转移或矩阵分析。
2. **`independent_skeleton_physbone`（独立摇摆骨链：猫耳/尾巴等）**：连同完整根到梢摇摆链移动。分设 `installContainer`（负责统一大小缩放与位置；猫耳硬性用 `MA Bone Proxy` `target=Head` 或直接挂到目标 `Head`，尾巴挂 `Hips`）和 `swayChainRoot`（及所有子骨保持 Rest local scale `(1,1,1)`）。闭合 PhysBone Root Transform、全部消耗的 Collider、Probe Anchor、Constraint Source、Contact 及所有外部引用（零来源引用），闭合非零权重骨骼；**不要跨骨架重映射局部摇摆骨**，也**Never run Setup Outfit or Merge Armature**。
3. **`same_skeleton_smr` / `foreign_skeleton_smr`（兼容/异体服装或贴身加权件）**：只有这两类适用加权 SMR（`bones`、`rootBone`、`bindposes`、非零权重索引与混合链闭合）检查；`nullBoneCount` 仅作信息项不阻断。兼容服装放进目标下跑 `MA Setup Outfit` 并使用作者文档身体 BlendShape；异体服装有双向 profile 时优先外部 MochiFitter，否则外部 Blender 缩放对位并转权重后再回 Unity 跑 Setup Outfit；禁止 Unity C# 权重转移或顶点对齐脚本。
4. **`animator_menu`（可选开关）**：在挂载完成之后，再按需补全 Parameter、Animator State 与 Menu 闭环。

## 按路线收敛的验收与可选诊断
- **必需验收按路线收敛**：
  - `rigid`：验证实际附着角度（至少 2 个有效视角）、局部 TRS 读回，以及仅在该部位确有移动时核对相关动作；**不扩成五视角、全身动作或身体/面捕极限测试**。
  - `same_skeleton_smr` / `foreign_skeleton_smr`：验证加权贴合变形、相关姿势及对应四视角。
  - `independent_skeleton_physbone`：验证 Rest/AFK 根部贴合、自然摆动不冻结不穿模与全引用闭合；猫耳另需无遮挡正/背/左/右及底部近根视角核对 Rest/AFK/head-down/左右转头（1–2 m 正常视距）。
  - **局部返工收敛**：返工或恢复只复查本次改动与受影响部位和动作，不机械重跑无关全身极限测试。
- **可选诊断（不计入必需验收）**：`vrcforge_inspect_skinned_mesh_deformation`（含猫耳/尾巴有限顶点、Rest/world AABB 与 skin-matrix 指标）、PhysBone A/B 隔离和矩阵/bindpose 分析默认不执行；仅在遇真实疑难且获另行明确授权时用于诊断，绝不作为视觉验收通过/失败依据。

## 监督写入与因果契约
- 每步保留独立的 `step`、`tool`、嵌套 `result`、`success`、`status`、`ready`、`error`、`failureCause`、`rootCause`、`causeChain`、`failedStep`、`diagnostics`（内外入口一致），首错即停不降级报错；commit 未知时先读回不重放；回滚需另行批准。

详细操作清单见 [操作说明](references/workflow.md) 和 [工作流契约](workflows/avatar-part-transplant.json)。
