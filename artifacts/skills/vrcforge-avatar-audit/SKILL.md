---
name: vrcforge-avatar-audit
title: VRChat Avatar 检查与验收
description: 只读盘点 VRChat 头像、定位菜单、服装、材质或构建异常并解释证据范围。需要实际编辑、安装或发布时不适用。
permission-mode: read_only
risk-level: low
entrypoint-tool: vrcforge_list_avatars
recommended-tools:
  - vrcforge_list_avatars
  - vrcforge_read_avatar_descriptor
  - vrcforge_scan_avatar_items
  - vrcforge_scan_modular_avatar
  - vrcforge_scan_wardrobe
  - vrcforge_scan_avatar_controls
  - vrcforge_scan_parameters
  - vrcforge_scan_fx_animator
  - vrcforge_scan_animation_bindings
  - vrcforge_inspect_material_properties
  - vrcforge_get_ndmf_errors
  - vrcforge_run_validation_report
support-files:
  - references/workflow.md
---

# VRChat Avatar 检查与验收

## 机制与常见误判

- 同名 Prefab、场景实例、预览副本和构建产物可能同时存在。路径、实例、激活状态与 Descriptor 的对应关系决定结论适用的对象。
- MA 和 VRCFury 可在 NDMF 构建中合并骨架、追加控制器、生成菜单并重命名参数。编辑态 FX 缺少某项，无法单独证明最终缺失。
- 原生 FX 的动效归属可由层、状态、混合树、曲线和真实 Renderer 交叉定位。只看到一个参数或对象名称不足以判断它控制什么。
- 资源目录可能同时保留备份、未引用素材和平台变体。工程资产数不能替代实际被头像使用的数量。
- SDK 报告、性能评级、穿模和动作表现是不同问题，使用当前目标平台和对应的证据解释。

## 验收标准

- 报告明确工程、场景、目标头像和用户要求的检查范围。每条发现能定位到对象、资产、绑定或实际报错。
- 对每项风险说明触发条件、影响和证据来源。区分已证实的缺陷、可疑线索、明确不适用和资料缺失。
- 对构建前后差异或画面问题，说明实际看到的阶段和部位。未读取的资源、被遮挡的部位、未执行的运行测试均保留为未验证。
- 结论覆盖目标中的例外、默认状态与既有设计。审计本身不改变项目或把推测写成修复结果。

## 按需参考

- [构建阶段、证据定位与常见误读](references/workflow.md) 适用于判断扫描结果与实际成品是否矛盾。
