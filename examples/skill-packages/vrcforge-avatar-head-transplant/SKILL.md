---
name: vrcforge-avatar-head-transplant
title: VRChat 换头
description: 把一个 VRChat 头像的头部移植到另一身体，保留手势或面捕并验证接缝与动态兼容。普通面捕安装、局部捏脸或单独挂件不适用。
permission-mode: approval_required
risk-level: high
recommended-tools:
  - vrcforge_list_avatars
  - vrcforge_read_avatar_descriptor
  - vrcforge_inspect_skinned_mesh_bone_usage
  - vrcforge_scan_inbound_reference_closure
  - vrcforge_scan_animation_bindings
  - vrcforge_scan_avatar_controls
  - vrcforge_scan_parameters
  - vrcforge_scan_modular_avatar
  - vrcforge_write_avatar_descriptor
  - vrcforge_capture_multi_screenshot
  - vrcforge_start_runtime_observation
  - vrcforge_get_runtime_observation
support-files:
  - references/workflow.md
---

# VRChat 换头

## 机制与常见误判

- 保留来源和目标原件，按目标身体的比例调整导入头部副本。缩放身体、骨架或衣服会改变原有绑定和物理，无法解决权重断层。
- 兼容骨架可用 MA Merge Armature 或 VRCFury Armature Link。已有引用需要沿用旧对象身份时可评估 MA Replace Object，替换节点仍需考虑双方子物体。
- 普通手势头依赖表情、眼骨和口型。面捕头还依赖匹配的网格、FX、参数与菜单，可通过 MA Merge Animator 或 VRCFury Full Controller 合并，或维护原生 FX 的路径和过渡。
- 同名骨、同名 BlendShape 和相同材质名都不足以证明绑定正确。几何缺口、运动时权重断层、法线与受光色差需要不同处理。
- 完整换头仍由目标头像的一套 Descriptor、Pipeline 和全身 Animator 管理。旧脸残影与第二套驱动可能仅在切换时出现。

## 验收标准

- 活动 Renderer 的非零权重骨骼、根骨、眼骨、眼睑、口型、视点和动画引用均指向预期目标。没有悬空来源引用、重复脸或身体驱动冲突。
- 真实稳定、无遮挡的画面能辨清接缝周围，尤其后颈与下沿。清晰斜下视角可证明可见部分，头发、衣领或饰品遮住的区域不能判通过。
- 静息及足以暴露绑定问题的真实动作中，均无开缝、脱离、异常拉伸或重复跟随。可以一次 Play 集中观测，静态照不能替代动态证据。
- 实测表情、手势回退、口型及原身体和衣柜控制的兼容性。面捕分支还需动态驱动证据和同步预算。临时参数、显隐和测试状态未复位不得通过。
- 区分保存结果、运行画面、本地 Build & Test 和真实设备效果。构建成功无法证明接缝或动态表现，未验证项分别列出。

## 按需参考

- [骨骼、口型、接缝与控制器](references/workflow.md) 适用于确定引用归属、定位颈部断层或脸部驱动丢失。
