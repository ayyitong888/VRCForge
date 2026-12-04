---
name: vrcforge-avatar-animation
title: VRChat 动画与体型补偿
description: Author or repair one evidence-backed VRChat outfit, hair or accessory animation while preserving authored timelines and changing only the exact user-approved FX, object or body/heel BlendShape behavior.
permission-mode: approval_required
risk-level: high
entrypoint-tool: vrcforge_list_avatars
allowed-tools:
  - vrcforge_list_directory
  - vrcforge_find_files
  - vrcforge_read_text_file
  - vrcforge_list_avatars
  - vrcforge_read_avatar_descriptor
  - vrcforge_scan_fx_animator
  - vrcforge_scan_animation_bindings
  - vrcforge_scan_blendshapes
  - vrcforge_get_gameobject
  - vrcforge_scan_avatar_controls
  - vrcforge_scan_parameters
  - vrcforge_preview_manage_expression_menu
  - vrcforge_manage_expression_menu
  - vrcforge_preview_manage_expression_parameters
  - vrcforge_manage_expression_parameters
  - vrcforge_preview_ensure_animator_state
  - vrcforge_ensure_animator_state
  - vrcforge_preview_write_animation_curve
  - vrcforge_write_animation_curve
  - vrcforge_preview_manage_fx_animator
  - vrcforge_manage_fx_animator
  - vrcforge_run_validation_report
  - vrcforge_build_test_readiness
support-files:
  - workflows/animation.json
  - references/workflow.md
---

# VRChat 动画与体型补偿

## 目标与红线
1. **保留真实时间线**：既有 `AnimationClip` 保留原有关键帧时间点；仅当用户批准的新设计明确为静态值时，新曲线才放在 `time=0`。
2. **不猜 OFF motion**：不统一强制保留或自动补建空 OFF motion；结合 Write Defaults、恢复曲线与过渡证据判断，只按批准差异修改。
3. **观察边界**：配置读回、曲线写回、权重归零或 `vrcforge_build_test_readiness` 就绪检查，都不等于实际构建、视觉外观完整或运行态验收通过。

## 什么时候使用 / 不使用
- **使用**：单独制作或修复服装、发型、饰品 `AnimationClip`、对象启停，或胸型/袜子/尾巴/鞋跟等有实证依据的体型补偿。
- **不使用**：完整衣柜制作无需另装本 Skill；不凭猜测写 BlendShape、整套替换 controller、修改无关 menu 或改动第三方物理。

## 按需研究与能力边界
- 先看素材本地 README 与项目已有配置；方法拿不准、本地说明不足或操作异常时，再查官方文档、作者说明或社区解法（社区旧帖仅作线索，动手前对照本地版本核实）。内部 Agent 受工具范围限制时可通过 `vrcforge_exit_skill` 临时退出研究再按需重读。
- 涉及贴图替换时先区分底图、局部补充、overlay、decal、alpha、mask，不凭文件名直接替换 MainTex；付费资产保持本地。

## 核心实操
1. **局部精读**：修改已有衣柜少量曲线时，按 [局部精读步骤](references/workflow.md#existing-clip-targeted-read) 用 `vrcforge_scan_animation_bindings` 的 `clipPaths` 与 `bindingSelectors` 精读指定绑定，不展开整个 FX 或面捕。
2. **替换同一功能**：先读 `references/workflow.md` 的替换分支，列清旧/新驱动、目标 bindings、参数及临时共存结束条件；新组件存在不证明替换完成或运行冲突。新链路验证后精确退役旧驱动，核对 neutral、开/关及受影响手势/表情。
3. **同控制器批量删层**：在同一 controller 删除多个精确层且实时 schema 支持 `edits[].action=delete_layer` 时，用单个有序批次（先删同步依赖层再删目标层），整批 preview、批准、checkpoint 与回读一次完成，不拆并发写入。
4. **删除联动**：删菜单或参数时同步清理不再使用的 Expression Parameters、Animator 参数与悬空引用，保留仍服务其他功能的共享用途与共享动画资产；FX 行为改变时核验受影响开关与恢复路径。
5. **写后回读**：写后精确回读受影响的 state、clip、binding 与值；每笔写入遵守当前权限策略、精确 preview 与 checkpoint，回滚另行审批。

详细操作见 [操作说明](references/workflow.md) 和 [工作流契约](workflows/animation.json)。
