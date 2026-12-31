---
name: vrcforge-avatar-part-transplant
title: VRChat 配件移植
description: 跨 VRChat 头像移植耳朵、尾巴、刚性配件或带权重部件，定位挂点、摆动与贴合异常。完整换头或只修改菜单不适用。
permission-mode: approval_required
risk-level: high
recommended-tools:
  - vrcforge_list_avatars
  - vrcforge_read_avatar_descriptor
  - vrcforge_get_gameobject
  - vrcforge_scan_inbound_reference_closure
  - vrcforge_inspect_skinned_mesh_bone_usage
  - vrcforge_scan_animation_bindings
  - vrcforge_scan_modular_avatar
  - vrcforge_add_modular_avatar_component
  - vrcforge_capture_multi_screenshot
  - vrcforge_start_runtime_observation
  - vrcforge_get_runtime_observation
support-files:
  - references/workflow.md
---

# VRChat 配件移植

## 机制与常见误判

- 刚性部件只需要正确挂点与偏移，可直接挂骨或使用 MA Bone Proxy。眼镜、武器和发卡的外观名称无法确定它们是否真的没有蒙皮。
- 猫耳、尾巴等独立摇摆链通常需要完整根到梢骨骼。外层容器可处理位置与统一缩放，链内应保留作者静息姿势与物理关系。
- 兼容的蒙皮件可用 MA Setup Outfit 配置 Merge Armature 或用 VRCFury Armature Link。异体件若权重、比例或绑定姿势不相容，单纯重命名骨骼不能完成适配。
- 局部开关可用 MA Menu Item 与 Object Toggle、VRCFury Toggle，或沿用原生 FX。移动对象会改变动画路径和约束来源。
- Collider、Root Transform、Probe Anchor、Contact 和约束源可能仍指向来源头像，静息时不一定能看出问题。

## 验收标准

- 来源原件保持不变。目标实例、附着位置、方向和尺寸符合要求。活动网格用到的骨骼、根骨、动画和物理引用均有归属，不依赖来源场景对象。
- 刚性件的真实运动能证明挂点正确。蒙皮件在相关关节活动时无脱离、异常拉伸或重复跟随。独立链在静息与摆动时根部贴合，末端可动且无意外穿插。
- 真实稳定无遮挡的画面能辨清接缝和根部下沿。清晰斜下视角可证明实际可见部分，集中观测可以覆盖多个状态。遮挡、开缝或只用静态照证明动态效果均不得通过。
- 原有身体与控制保持可用。涉及开关时，切换和切回均符合目标。临时参数、显隐及测试状态未复位不得通过。
- 对工具无法处理的异体重新蒙皮或未能验证的动态区域，明确缺口与影响，保留其他已验证结论。

## 按需参考

- [挂点、独立链与加权网格](references/workflow.md) 适用于部件错位、根部脱离或摆动失效。
