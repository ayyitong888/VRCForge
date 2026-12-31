---
name: vrcforge-avatar-hairstyle
title: VRChat 发型切换
description: 制作或诊断 VRChat 发型切换、发束叠戴、头发跟随及默认发型恢复。整头移植或全身衣柜不属于单独换发。
permission-mode: approval_required
risk-level: high
entrypoint-tool: vrcforge_list_avatars
recommended-tools:
  - vrcforge_list_avatars
  - vrcforge_read_avatar_descriptor
  - vrcforge_scan_avatar_controls
  - vrcforge_scan_parameters
  - vrcforge_scan_fx_animator
  - vrcforge_scan_animation_bindings
  - vrcforge_inspect_skinned_mesh_bone_usage
  - vrcforge_scan_modular_avatar
  - vrcforge_add_modular_avatar_component
  - vrcforge_start_runtime_observation
support-files:
  - references/workflow.md
---

# VRChat 发型切换

## 机制与常见误判

- 刚性发件可通过 MA Bone Proxy 锚到 Head。蒙皮发型要看实际权重和绑定姿势，发梢独立链、碰撞体与作者 Prefab 根通常有各自用途。
- MA Menu Item 与 Object Toggle、VRCFury Toggle 的互斥标签都可表达发型组。现有原生 FX 的选择器和恢复曲线同样有效。
- 整顶互斥和刘海、侧发、发饰叠戴是不同需求。选项数量本身不足以决定迁移 Bool、Int 或 Float。
- 旧发型可能分布在多个对象、材质槽或 BlendShape 上。仅关闭顶层同名物体可能保留发片，或同时关闭共用头饰。
- OFF 状态的空 Motion 是否能复原，取决于 Write Defaults、初始值以及其他层对同一属性的写入。

## 验收标准

- 目标头像、头部挂点和发件身份清楚。保留原有参数语义、菜单位置、切换时序、默认发型与用户要求保留的独立配件。
- 实际切换时能辨认每种目标发型和允许的叠戴组合。恢复后没有多出旧发、意外秃发、残留变形或错误材质。
- 需要跟随验收时，能看清发际、后脑和长发接触区的真实动作支持结论。没有脱离、重复跟随、明显穿插或意外丢失的物理链。
- 保存、构建和运行观察分别注明。受遮挡区域与没有覆盖的动作仍属未验证，试调状态有复位依据。

## 按需参考

- [头部挂点、发梢物理与恢复](references/workflow.md) 适用于漂发、残影和切回失败。
