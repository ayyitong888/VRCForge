---
name: vrcforge-avatar-accessory-switch
title: VRChat 饰品安装与开关
description: 为 VRChat 头像增加饰品开关、互斥道具或可拆装挂件，诊断关不掉、跟错骨和状态串联。整套换装或只读盘点另有对应知识。
permission-mode: approval_required
risk-level: high
entrypoint-tool: vrcforge_list_avatars
recommended-tools:
  - vrcforge_list_avatars
  - vrcforge_read_avatar_descriptor
  - vrcforge_get_gameobject
  - vrcforge_inspect_skinned_mesh_bone_usage
  - vrcforge_scan_modular_avatar
  - vrcforge_scan_avatar_controls
  - vrcforge_scan_fx_animator
  - vrcforge_scan_animation_bindings
  - vrcforge_add_modular_avatar_component
  - vrcforge_ensure_expression_menu_control
support-files:
  - references/workflow.md
---

# VRChat 饰品安装与开关

## 机制与常见误判

- 单个刚性道具可以锚在目标骨骼上，也可用 Modular Avatar（MA）Bone Proxy 在构建时挂接。带权重的网格依赖实际骨骼与绑定姿势，单改父级无法换骨。
- 新开关可用 MA Menu Item 配合 Object Toggle，或 VRCFury Toggle。已有原生 FX 的选择器可以沿用原参数和开关曲线，避免两个来源争用同一属性。
- 挂件的显示对象与驱动入口可以分开。关闭承载控制组件的父节点，可能让其他开关和动态骨一起失效。
- 菜单名称相同不代表参数共用。多个开关引用同一参数，或同时控制同一对象时，互斥和独立显隐的结果不同。
- Prefab 覆盖和构建期重挂会改变最终路径。工程里能找到源挂件，无法证明成品仍指向它。

## 验收标准

- 确认目标是用户所指的头像实例、挂件与挂点。入口、初始可见性、保存和同步符合用户选择。
- 开启、关闭及与相邻开关组合时，实际改变的是目标部件。其他饰品、原套装和控制入口仍可使用，恢复后的状态有依据。
- 有动态要求时，能看清挂点和轮廓的运动画面证明跟随正确，未漂移、重复跟随或残留副本。静态层级只能证明配置。
- 交付说明区分已保存、构建后可达和实际运行的范围。看不到的背面或未测试的状态组合明确列出。

## 按需参考

- [挂接、状态冲突与驱动归属](references/workflow.md) 适用于道具会消失、回弹或越过预期层级的情况。
