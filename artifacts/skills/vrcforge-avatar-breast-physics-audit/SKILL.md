---
name: vrcforge-avatar-breast-physics-audit
title: VRChat 胸部动态骨骼检查
description: Read-only audit of existing VRChat breast PhysBones, Marshmallow setup, left/right weighted bones, collider or constraint references and NDMF-generated evidence boundaries; never modify physics assets or claim unsupported generated output.
permission-mode: read_only
risk-level: low
entrypoint-tool: vrcforge_list_avatars
allowed-tools:
  - vrcforge_list_directory
  - vrcforge_find_files
  - vrcforge_read_text_file
  - vrcforge_list_avatars
  - vrcforge_read_avatar_descriptor
  - vrcforge_get_gameobject
  - vrcforge_get_property
  - vrcforge_scan_avatar_items
  - vrcforge_scan_modular_avatar
  - vrcforge_scan_inbound_reference_closure
  - vrcforge_scan_animation_bindings
  - vrcforge_scan_parameters
  - vrcforge_scan_fx_animator
  - vrcforge_inspect_skinned_mesh_bone_usage
  - vrcforge_get_ndmf_errors
  - vrcforge_run_validation_report
  - vrcforge_build_test_readiness
support-files:
  - workflows/breast-physics-audit.json
  - references/workflow.md
---

# VRChat 胸部动态骨骼检查

## 目标与红线
1. **严格只读**：只检查、保护和解释已有胸部 PhysBone、Marshmallow setup、左右骨骼、collider、constraint 和 NDMF 构建期生成证据，绝不在本 Skill 内创建、修改或删除任何骨骼、物理、约束或资产。
2. **区分编辑态与构建产物**：明确区分编辑器 authoring setup、Modular Avatar/NDMF 构建阶段与最终生成物；当前 FX 没看到 `MPB_*` 等生成参数，不等于构建产物缺失。
3. **观察边界（A01）**：组件、字段存在或配置读回成功，不代表运行态胸部物理摆动、碰撞或外观效果正常。

## 什么时候使用 / 不使用
- **使用**：只读检查、保护或解释已有胸部 PhysBone、Marshmallow setup、左右骨骼、collider、constraint 及构建期生成证据。
- **不使用**：任何写入修复。目前没有专用 PhysBone / Marshmallow 写原子，禁止用通用字段工具在本 Skill 内冒充修复。

## 按需查阅资料与退出审计后转交
- **按需查阅**：需要确认作者物理安装结构时先扫本地 README/说明；本地不足或遇陌生报错时，再通过 `vrcforge_exit_skill` 临时退出本只读范围或用宿主能力查作者说明/官方文档。
- **退出后转交写入**：若用户明确要求修改已确认的 serialized 字段，先在报告列清事实，再由用户另行授权并在退出审计后转交通用 Core 176 组件/属性写入流程（重新绑定目标、approval、checkpoint、preview 并持久读回；禁止动态 C#、调用作者任意方法或猜测物理值）。

详细步骤见 [操作说明](references/workflow.md) 和 [工作流契约](workflows/breast-physics-audit.json)。
