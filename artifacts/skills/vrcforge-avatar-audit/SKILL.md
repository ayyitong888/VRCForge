---
name: vrcforge-avatar-audit
title: VRChat Avatar 检查与验收
description: Perform a strictly read-only VRChat avatar inventory and final acceptance audit across Descriptor assets, hierarchy, weighted bones, controls, parameters, FX, animation bindings, wardrobe, compile diagnostics and validation readiness.
permission-mode: read_only
risk-level: low
entrypoint-tool: vrcforge_list_avatars
allowed-tools:
  - vrcforge_list_directory
  - vrcforge_find_files
  - vrcforge_read_text_file
  - vrcforge_find_assets
  - vrcforge_get_asset_info
  - vrcforge_inspect_material_properties
  - vrcforge_list_avatars
  - vrcforge_read_avatar_descriptor
  - vrcforge_scan_avatar_items
  - vrcforge_get_gameobject
  - vrcforge_inspect_skinned_mesh_bone_usage
  - vrcforge_scan_modular_avatar
  - vrcforge_scan_wardrobe
  - vrcforge_scan_avatar_controls
  - vrcforge_scan_parameters
  - vrcforge_scan_fx_animator
  - vrcforge_scan_animation_bindings
  - vrcforge_scan_inbound_reference_closure
  - vrcforge_get_compile_errors
  - vrcforge_get_ndmf_errors
  - vrcforge_read_vrchat_sdk_builder_alerts
  - vrcforge_preview_diagnostic_fix
  - vrcforge_run_validation_report
  - vrcforge_build_test_readiness
support-files:
  - workflows/audit.json
  - references/workflow.md
---

# VRChat Avatar 检查与验收

## 目标与红线
1. **严格只读**：只盘点与核验现状，不创建、修改、删除、播放、截图写盘、上传或恢复任何资产，也不把只读请求升级为修复。
2. **需要修复只在报告说明**：发现缺失配置、报错或需修复项时，在结果中写清对象、现象与建议；需要真正修复时，由用户另行明确授权并退出本只读审计后执行。
3. **观察边界（A01）**：序列化字段、权重归零、`activeSelf=true`、Renderer 存在、材质属性或静态校验通过，都不等于 GPU/运行态视觉外观完整或实际游戏通过。

## 什么时候使用 / 不使用
- **使用**：只读盘点现有 Avatar，或检查 Descriptor、骨骼、菜单、参数、FX、动画、编译/NDMF/SDK 告警与构建就绪状态。
- **不使用**：写资产、自动修复、进 Play Mode、重排层级、替换面捕或上传模型。

## 按需查阅资料
- 需要核对作者预期配置时，先扫本地 README 与安装说明；遇到陌生报错或本地说明不足时再查官方文档或社区线索（内部 Agent 如需联网研究，可先通过 `vrcforge_exit_skill` 临时退出本只读范围；外部 Agent 使用宿主能力）。缺外部资料时在报告中如实标注未核实项，不阻塞可完成的只读审计。

## 核心检查范围
1. 固定 `projectPath` 与目标 Avatar（`vrcforge_list_avatars`、`vrcforge_read_avatar_descriptor`）。
2. 盘点层级、物体、加权骨骼、Modular Avatar 组件、衣柜与引用闭包；局部查 `.shader`/`.mat`/`.anim`/preset 时用 `vrcforge_find_assets` + `vrcforge_get_asset_info`（`includeText=true` / `textSearch.literal`）或 `vrcforge_inspect_material_properties`，不批量乱读无关大文件。
3. 核对 `菜单 → 参数 → FX → clip → 实际对象` 闭环，以及编译诊断、`vrcforge_get_ndmf_errors`、`vrcforge_read_vrchat_sdk_builder_alerts`（`vrcforge_preview_diagnostic_fix` 仅作只读解析，不执行修复）。

详细步骤见 [操作说明](references/workflow.md) 和 [工作流契约](workflows/audit.json)。
