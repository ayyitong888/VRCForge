---
name: vrcforge-avatar-breast-physics-audit
title: VRChat 胸部动态骨骼检查
description: 只读诊断 VRChat 胸部 PhysBone、Marshmallow 预设、衣装跟随和碰撞异常。创建或修改骨骼、约束、预设及物理参数时不适用。
permission-mode: read_only
risk-level: low
entrypoint-tool: vrcforge_list_avatars
recommended-tools:
  - vrcforge_list_avatars
  - vrcforge_read_avatar_descriptor
  - vrcforge_get_gameobject
  - vrcforge_get_property
  - vrcforge_inspect_skinned_mesh_bone_usage
  - vrcforge_scan_modular_avatar
  - vrcforge_scan_inbound_reference_closure
  - vrcforge_scan_animation_bindings
  - vrcforge_scan_parameters
  - vrcforge_get_ndmf_errors
support-files:
  - references/workflow.md
---

# VRChat 胸部动态骨骼检查

## 机制与常见误判

- 作者的 Marshmallow 安装组件、MA 装配设置和 NDMF 生成的 PhysBone 属于不同阶段。编辑态缺少运行参数或生成组件不代表安装失败。
- PhysBone 作用链由根骨、排除集合、分支和末端设置决定。组件挂载点可能与实际根骨不同，左右对称命名也无法证明两边配置相同。
- 衣装既可能共享身体骨骼，也可能通过约束或独立链跟随。合并后仍保留两份模拟或叠加约束会造成抖动和双重驱动。
- Collider 存在不等于参与这条链。引用范围、形状、半径和对象缩放都会改变接触效果。
- 预设可能携带体型或作者调好的数值。仅凭通用默认值，无法判定用户手调项有误。

## 验收标准

- 标出目标实例、身体和衣物的实际受力骨骼、左右根节点、有效链和碰撞引用。说明哪些来自源组件，哪些能在构建结果中确认。
- 对缺失引用、重复模拟、异常缩放或权重脱离的判断，给出具体对象与证据。未见到构建产物时不把生成项判为缺失。
- 动态结论需要同一目标下能观察运动、接触和恢复的证据。静态字段只说明配置，无法证明碰撞、摆动或视觉效果。
- 报告列出应保留的预设和手调覆盖、潜在冲突及未验证范围。审计不产生资产和场景修改。

## 按需参考

- [运动链、作者预设与碰撞](references/workflow.md) 适用于分辨真实冲突、手调差异和构建期生成项。
