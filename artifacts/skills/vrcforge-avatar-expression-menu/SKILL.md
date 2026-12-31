---
name: vrcforge-avatar-expression-menu
title: VRChat 菜单制作
description: 编辑或排查 VRChat 表情菜单、子菜单、翻页、参数和控件。仅改动画曲线或整套换装时按相应领域判断。
permission-mode: approval_required
risk-level: high
entrypoint-tool: vrcforge_list_avatars
recommended-tools:
  - vrcforge_list_avatars
  - vrcforge_read_avatar_descriptor
  - vrcforge_get_asset_info
  - vrcforge_scan_avatar_controls
  - vrcforge_scan_parameters
  - vrcforge_scan_fx_animator
  - vrcforge_scan_inbound_reference_closure
  - vrcforge_manage_expression_menu
  - vrcforge_ensure_expression_menu_control
  - vrcforge_ensure_expression_parameter
support-files:
  - references/workflow.md
---

# VRChat 菜单制作

## 机制与常见误判

- Descriptor 的根菜单决定入口。未挂接的同名菜单、复用的子菜单和构建时生成的控件可能出现在不同位置。
- 新功能可由 MA Menu Installer 把菜单并入指定分支，或让 MA Menu Item、VRCFury Toggle 提供控件。原生菜单已有布局时，局部增改能保留排序、图标和既有链接。
- SDK 每页最多八个控件，翻页入口也占位置。MA 可在合并时自动分页，编辑态资产长度与成品页数可能不同。
- Button、Toggle、Sub Menu、Puppet 对参数保持、复位和子参数的语义不同。菜单负责发值，动作仍取决于接收该值的驱动。
- 参数的类型、默认值、是否保存和是否同步相互独立。菜单标签、参数名和构建后的重命名也不能混用。

## 验收标准

- 用户指定分支可从实际根菜单到达。新增、改名、重排或删除的内容与预期相符，原有链接、图标和其他分支没有误改。
- 控件和相关参数能对应到实际消费方，类型和值域相容。变更后没有悬空引用，共享控件、动画和参数仍有完整用途。
- 对影响发布的分页或同步预算问题说明具体范围。未运行时只报告菜单与参数的静态结果。
- 要求验证操作效果时，实际选择、退出、切回与关联状态符合预期，临时参数已复位。能点到菜单无法单独证明动画效果。

## 按需参考

- [控件值、同步开销与引用关系](references/workflow.md) 适用于无法触发、误删共享参数或菜单意外分裂。
