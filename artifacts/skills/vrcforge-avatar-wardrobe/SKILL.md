---
name: vrcforge-avatar-wardrobe
title: VRChat 衣柜制作
description: 检查、搭建或扩展 VRChat 衣柜。衣服原本适配且没动素体时，通常用 MA 和形态键即可。换装看露肤区是否缺失、原装缩体及配件是否残留、衣料是否穿模。单独改菜单或曲线时用对应专门知识。
permission-mode: approval_required
risk-level: high
entrypoint-tool: vrcforge_list_avatars
recommended-tools:
  - vrcforge_list_avatars
  - vrcforge_list_execution_targets
  - vrcforge_read_avatar_descriptor
  - vrcforge_scan_avatar_controls
  - vrcforge_scan_fx_animator
  - vrcforge_scan_animation_bindings
  - vrcforge_scan_blendshape_drivers
  - vrcforge_add_outfit
  - vrcforge_setup_outfit
  - vrcforge_add_wardrobe_outfit
  - vrcforge_start_runtime_observation
  - vrcforge_get_runtime_observation
support-files:
  - references/workflow.md
  - references/physbone-preset-integration.md
---

# VRChat 衣柜制作

## 机制与常见误判

- 作者预设已有装配组件时，保留 Prefab 连接和手调覆盖。适配骨架可用 MA Setup Outfit 配置 Merge Armature，也可沿用 VRCFury Armature Link。普通安装无需彻底解包。
- 新建简单换装可用 MA Menu Item、Object Toggle 与 Shape Changer，或 VRCFury Toggle 的互斥标签。既有原生 FX、Bool、Int、Float、Blend Tree 都能表达换装，沿用实际结构和过渡。
- 菜单是入口。参数值进入条件、状态或混合树，最终由动画绑定和组件改变对象、材质或网格。候选扫描、对象名和单个 activeSelf 无法证明完整效果。
- 整套互斥、叠穿、单件开关和跨套混搭的预期不同。默认穿搭取自用户选择或明确要求保留的试调前状态，加入衣柜不等于设为默认。
- 默认保留全局体型。遮体键、版型补偿与用户身形是三件事。单套补偿需能退出，透明布料下的缺面无法用遮挡解释。
- 衣服原本就适配该 Avatar，且没动素体，通常用 MA 装配并调对应形态键即可。胸型可复用素体当前有效的权重读回，衣物对应键和单套补偿分别判断。
- 衣服贴合与用户指定体型发生取舍时，先确认用户当前的选择，再写入改变身形的单套补偿。旧偏好和作者默认动画只能提供候选值，不能代替当前授权。

## 验收标准

- 同一工程、场景和头像上，每个目标款式可从预期入口到达。保存结果的参数、驱动、部件与用户要求相符，原装、共享开关、脸部和物理功能保留。
- 覆盖每套受影响的切入、切出和恢复。实际运行时，原有内搭、鞋袜、缩体与材质没有意外残留，换回后体型符合目的状态。多个状态可在一次 Play 中集中观测。
- 在稳定画面中结合衣料边缘看胸部、手臂、腿部等露肤区是否完整，原装配件是否按预期隐藏，有无穿出。全身图或静态权重不能证明遮挡处无穿模。
- 普通适配未见异常时，无需穷举侧背面和极端动作。出现问题再对照相关部位、角度或动作。用户未指明哪套有问题时，可逐套定位和返修，区分已见缺陷、证据不足与未检查项。
- 露肤区不缺面、不缩塌，脚在鞋内且无穿出、陷地或悬空。用户要求的贴合标准优先，轻微局部瑕疵与核心功能的结论分别给出。
- 临时试调和显示改动均有恢复依据。同步预算超限影响发布就绪性，单独报告本地制作结果。

## 按需参考

- [选择器、恢复路径和贴合诊断](references/workflow.md) 适用于状态互相覆盖、找不到默认穿搭或实际网格与权重不符。
- [作者预设与 PhysBone](references/physbone-preset-integration.md) 适用于预设覆盖手调值或生成组件重复。
