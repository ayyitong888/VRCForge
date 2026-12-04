---
name: vrcforge-avatar-head-transplant
title: VRChat 换头
description: Transplant a VRChat avatar head onto another body, branching explicitly between face-tracked and gesture-only heads; use for full head replacement, not ordinary face-tracking installation, face tuning or outfit work.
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
  - vrcforge_scan_materials
  - vrcforge_plan_shader_tuning
  - vrcforge_apply_shader_tuning
  - vrcforge_preview_material_texture_assignment
  - vrcforge_set_material_texture
  - vrcforge_preview_project_asset_duplicate
  - vrcforge_duplicate_project_asset
  - vrcforge_preview_texture_import_settings
  - vrcforge_set_texture_import_settings
  - vrcforge_read_vrchat_sdk_builder_alerts
  - vrcforge_scan_blendshapes
  - vrcforge_scan_avatar_controls
  - vrcforge_scan_parameters
  - vrcforge_scan_fx_animator
  - vrcforge_scan_animation_bindings
  - vrcforge_scan_inbound_reference_closure
  - vrcforge_inspect_skinned_mesh_bone_usage
  - vrcforge_inspect_skinned_mesh_deformation
  - vrcforge_preview_scene_object_duplicate
  - vrcforge_duplicate_scene_object
  - vrcforge_preview_unpack_prefab
  - vrcforge_unpack_prefab
  - vrcforge_reparent_gameobject
  - vrcforge_set_property
  - vrcforge_set_gameobject_active
  - vrcforge_preview_setup_outfit
  - vrcforge_setup_outfit
  - vrcforge_preview_add_modular_avatar_component
  - vrcforge_add_modular_avatar_component
  - vrcforge_preview_atomic_reference_rename
  - vrcforge_atomic_reference_rename
  - vrcforge_preview_manage_expression_parameters
  - vrcforge_manage_expression_parameters
  - vrcforge_preview_manage_expression_menu
  - vrcforge_manage_expression_menu
  - vrcforge_preview_manage_fx_animator
  - vrcforge_manage_fx_animator
  - vrcforge_preview_write_avatar_descriptor
  - vrcforge_write_avatar_descriptor
  - vrcforge_gesture_manager_enter_play_mode
  - vrcforge_gesture_manager_set_parameter
  - vrcforge_capture_status
  - vrcforge_capture_screenshot
  - vrcforge_build_test_readiness
  - vrcforge_build_test_avatar
support-files:
  - workflows/avatar-head-transplant.json
  - references/workflow.md
---

# VRChat 换头

## 目标与红线
1. **适用边界**：仅用于完整换头。普通面捕安装（已有作者 Patch + Scene/Variant）走 `vrcforge-face-tracking-installation`，不要加载本 Skill。
2. **版本下限**：需要 VRCForge 1.7.9+（真 `Bottom` 视角捕获与因果结果契约）；低于此版本返回 `ready=false` 及缺失能力。
3. **默认路线**：Unity 内 Modular Avatar 换头优先，只调整导入头部副本的局部位置与统一缩放，**绝不缩放目标身体、原骨架或衣服**，也不修改或删除来源模型。
4. **单步时间盒与观察边界**：单步超过 20 分钟仍无可见候选时，停止探索、截图并报告当前状态向用户确认方向。权重归零、对象启用（`activeSelf=true`）、Renderer 存在、静态读回或 Build 成功，都不等于视觉外观完整或无颈部接缝（本配置是 VRCForge 项目验收标准，not a VRChat or Unity standard）。

## 观察、验收时机与按需研究
- **多角度与默认集中验收**：隐藏遮挡头发/衣领观察下巴与颈口；由 Agent 自行补拍前、后、两侧及必要底部近景并完成修正，按用户约定集中交付验收。只在真实偏好冲突、授权缺口、不可逆取舍（如颈缝遮盖方案）或实际阻断时提前 `vrcforge_call_user`；调用后会阻塞等待回复。
- **按需研究**：先扫本地 README 与安装说明；本地不足、方法拿不准或操作异常时，再查商品页、官方文档或社区线索（对照本地插件版本核实）。内部 Agent 受工具范围限制时可通过 `vrcforge_exit_skill` 临时退出研究再按需重读。贴图先分清底图、局部补充、overlay、decal、alpha、mask，不凭文件名直接替换 MainTex；付费资产保持本地。

## 核心路线与实操

### 1. 分支判断与 LipSync 闭环
- **二选一分支**：
  - `gesture-only`：保留兼容的来源手势与目标身体/衣柜控制，不复制面捕资产。
  - `face-tracked`：完整保留 `Mesh/BlendShapes`、`FX/手势动画`、`Expression Parameters`、`Expressions Menu` 四件套闭环（缺任意一环报 `ready=false`）。
- **LipSync 分型验收（mode-specific）**：只读回当前模式，不擅自修改。仍为 `Default` 时先请求批准再决定 SDK Auto Detect 或指定模式；`Viseme Blend Shape` 核对 `VisemeSkinnedMesh`，`Jaw Flap Blend Shape` 核对 Jaw renderer/shape，`Jaw Flap Bone` 核对可读 `JawBone`，`Viseme Parameter Only` 核对参数消费者。允许多活跃头部 Renderer，但每个预期绑定必须解析到实际活跃 Renderer，旧头或来源不可作为 Descriptor 或 Animator 的唯一消费者；读不到必需目标报 `capabilityGap=true` 与 `ready=false`。

### 2. Unity-first 社区换头与 Prefab 解包
- **Prefab 解包**：结构修改目标是场景 Prefab instance 时，先调用只读 `vrcforge_preview_unpack_prefab`（`mode=completely`）核对 `globalObjectId`、`prefabGuid`、`dependencyHash`、`scenePath`，再经审批和 checkpoint 调用 `vrcforge_unpack_prefab`（不给写工具传 `preview=true`），重绑定身份并读回；只读扫描与独立材质/贴图资产写入无需解包。
- **社区标准顺序**：整体缩放到位 → 复制来源头部所需分支放入目标 Avatar（不带第二个 Descriptor/Pipeline Manager/全身 Animator）→ `MA Setup Outfit` + `MA Merge Armature`（骨名不一致时匹配目标骨）→ **按条件使用 `MA Replace Object`**（当保留的头部引用需要沿用目标旧脸路径时；若无精确原子则报 `capabilityGap=true`、`ready=false` 交用户手配，不靠猜改名替代）→ 重配 `EyeBone`、LipSync、`Eyelids`、`ViewPoint` 并修复 FX 路径 → 所有闭环与视觉验证通过后，再将旧头/旧脸标为 `EditorOnly`。

### 3. 颈部接缝分层排查
- 按序定位：**真实几何开口 → 转头才现的骨权重断层 → Shader/Probe Anchor/受光差异 → 精确材质槽 → 最后才考虑局部头贴图副本**。
- 保留用户当前身体材质、贴图与细节。常见 Unity 方案是以身体兼容材质为模板复制一份，再放回来源脸部主贴图（不覆盖眼睛/泪膜/表情槽）。需要外部绘制局部颈缝柔边贴图时，VRCForge 无局部 UV 绘制原子，报 `capabilityGap=true`、`ready=false`、`failureCause=seam_authoring_atom_unavailable` 等用户提供副本后再用 `vrcforge_preview_material_texture_assignment` / `vrcforge_set_material_texture` 赋值（保护嘴、鼻、眼、异色瞳、alpha 及界外像素）。MeshHoleShrinker、项圈或重叠仅在用户明确选择时作为遮盖，不能算作修复接缝。

### 4. 附属猫耳 / 尾巴
- 走 `independent_skeleton_physbone`：保留完整摇摆骨链，分设 `installContainer`（负责统一缩放与位置，猫耳挂 `Head`、尾巴挂 `Hips`）和 `swayChainRoot`（及所有子骨保持 Rest local scale `(1,1,1)`）；闭合 PhysBone Root、Collider、Probe Anchor、Constraint Source、Contact 全部外部引用（零来源引用），闭合非零权重骨骼。

## 必需验收 vs 可选诊断
- **必需验收**：正常 1–2 m 视距下同构图无遮挡正/背/左/右及必要底部视角（正交基准，斜角只作辅助）、Gesture Manager 动作与控制验证（动作前后记录并恢复基线）、活跃 Renderer 闭环、本地 Build & Test（视觉与动态通过后才运行，不上传）。普通面捕编辑态配置读回与 Play 运行验收分开报告。
- **返工收敛**：局部返工或恢复只复查本次改动与受影响部位/姿势/绑定，不机械重跑无关全身极限测试。
- **可选诊断（不计入必需验收）**：矩阵、行列式、bindpose、单槽重映射预测比较、`vrcforge_inspect_skinned_mesh_deformation`（含猫耳 AABB/skin-matrix 诊断与 PhysBone A/B 隔离）默认不执行；仅在遇真实疑难且获另行明确授权时用于诊断，绝不作为视觉验收通过或失败依据。

## 监督写入与因果契约
- 工具调用成功（`success=true/status=ok`）与领域就绪（`ready=false`）分开；内外入口一致保留 `failedStep`、`failureCause`、`rootCause`、`causeChain`、`diagnostics`、`commitState` 等字段。commit 状态未知时先读回不重放；回滚需另行审批。

详细操作顺序与排障表见 [操作说明](references/workflow.md) 和 [工作流契约](workflows/avatar-head-transplant.json)。
