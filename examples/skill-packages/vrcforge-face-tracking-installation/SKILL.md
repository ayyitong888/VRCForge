---
name: vrcforge-face-tracking-installation
title: VRChat 面捕安装与配置
description: 依据作者 Patch、Scene 或 Variant 为已有 VRChat 头像安装面捕。FT 补丁程序对当前目标显示 Patch Success 等明确成功提示即可确认补丁安装。完整换头、从零制作表情网格或仅调脸型不适用。
permission-mode: approval_required
risk-level: medium
entrypoint-tool: vrcforge_list_directory
recommended-tools:
  - vrcforge_list_directory
  - vrcforge_read_text_file
  - vrcforge_get_asset_info
  - vrcforge_read_avatar_descriptor
  - vrcforge_scan_blendshapes
  - vrcforge_scan_parameters
  - vrcforge_scan_avatar_controls
  - vrcforge_scan_fx_animator
  - vrcforge_scan_animation_bindings
  - vrcforge_instantiate_prefab
  - vrcforge_scene_save
support-files:
  - references/guide.md
---

# VRChat 面捕安装与配置

## 机制与常见误判

- 作者提供的 Scene、Variant 和补丁通常已经处理了网格与控制器配套。保留 Prefab 连接和现有覆盖能减少重复配置，文件同名无法证明补丁已生效。
- 面捕网格、FX、Expression Parameters 和 Menu 是相互关联的配置。单独替换控制器可能丢失身体动作、衣柜或手势回退。
- 模块化安装可由 MA Merge Animator、Parameters 和 Menu Installer 或 VRCFury Full Controller 在构建时合并。原生 FX 则直接依赖活动层、绑定路径和类型一致的参数。
- Descriptor 口型模式决定需要哪种 Renderer、BlendShape、下颌骨或参数消费方。备用脸和禁用副本上存在同名表情无法证明运行目标正确。
- 同步开销与本地追踪功能不同。预算超限、缺失引用和设备未连接应分别说明。

## 验收标准

- 仅对使用作者补丁程序的 FT 包，程序对当前目标显示 Patch Success 或同义的明确成功提示，即可确认这次补丁安装。已有结果仍适用就复用。参数合并量无法单独证明补丁执行过。直接配置原生面捕参数时，按实际配置验收。
- 若另有配置改动，按改动范围保存并读回。涉及 Descriptor 时关注 FX、参数、菜单和口型引用，涉及动画时关注活动 Renderer 与既有身体控制。同步预算超限及未观察的构建结果另行说明。
- 仅安装时报告“运行效果未验证”，无需为证明安装而进入 Play。文件存在、工具执行成功和配置读回都不能证明表情效果。
- 用户要求运行效果或任务包含完整换头时，真实动态表情、手势回退、身体驱动兼容与临时状态恢复均需证据。编辑器仿真不代表已接入真实硬件。

## 按需参考

- [作者补丁与运行目标](references/guide.md) 适用于安装后未触发、表情绑错网格或配置互相覆盖。
