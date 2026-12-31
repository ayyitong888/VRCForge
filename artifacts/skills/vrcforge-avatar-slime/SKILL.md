---
name: vrcforge-avatar-slime
title: 半透明 Slime Avatar 制作
description: 制作或修复 VRChat 半透明胶体、Slime 表面、水波高光和正常外观切换。单纯概念讨论或物理交互设计不等同于材质制作。
permission-mode: approval_required
risk-level: high
entrypoint-tool: vrcforge_list_avatars
recommended-tools:
  - vrcforge_list_avatars
  - vrcforge_scan_materials
  - vrcforge_inspect_material_properties
  - vrcforge_duplicate_project_asset
  - vrcforge_set_renderer_material_slot
  - vrcforge_plan_shader_tuning
  - vrcforge_apply_shader_tuning
  - vrcforge_scan_animation_bindings
  - vrcforge_write_animation_curve
  - vrcforge_start_runtime_observation
  - vrcforge_get_runtime_observation
support-files:
  - references/workflow.md
  - references/surface-and-transition.md
  - references/parameter-tuning.md
---

# 半透明 Slime Avatar 制作

## 机制与常见误判

- 表面由实际 Renderer 槽、纹理、颜色层、透明模式和动画共同决定。修改共享材质会波及正常外观、其他部位或其他实例。
- 独立材质变体可保留原件。lilToon 的透明模式、边缘光、反射和小幅法线滚动常能表现胶体，折射另有性能和排序成本。
- 半透明会暴露眼口内部、备用表情片和背面。发梢纹理的轮廓遮罩与实体区透明度用途不同，统一覆盖容易产生矩形发片。
- MA Merge Animator 可组合局部动画，VRCFury Toggle 可切换材质。平滑过渡也可沿用原生 FX 与材质属性曲线，替换材质槽本身是离散变化。
- Color 和 Vector 的各通道会一起参与插值。只检查静态 alpha 无法证明运行时 RGB、遮罩和过渡中间值正确。

## 验收标准

- 明确用户指定的部位、色彩、透光程度、入口、默认外观和同步目标。源材质与范围外的衣装、体型、面捕和物理保持不变。
- 能辨认目标表面、内部轮廓和重叠区域的真实画面证明透光与光泽成立。没有误染眼口、残余肤色、发片方块或意外消失。
- 切换任务覆盖正常与胶体端点、过渡中段和反向恢复。真实状态下的颜色、可见性、表情和目标材质槽符合预期，临时值已复位。
- 区分存档、编辑器实际画面、目标平台性能与客户端表现。未测到的光照、设备或网络端不推定通过。

## 按需参考

- [材质归属与切换机制](references/workflow.md) 解释槽位、动画和覆盖来源。
- [表面与过渡](references/surface-and-transition.md) 解释排序、五官穿出与中途跳色。
- [试调范围](references/parameter-tuning.md) 仅用于当前着色器具备相应属性时。
