---
name: vrcforge-avatar-animation
title: VRChat 动画与体型补偿
description: 制作或排查 VRChat FX、菜单触发动画、显隐回跳和体型补偿。Add Property 可能在片尾留下写回原值的键，先看完整曲线。仅改菜单位置或安装整件服装时无需重建动画。
permission-mode: approval_required
risk-level: high
entrypoint-tool: vrcforge_list_avatars
recommended-tools:
  - vrcforge_list_avatars
  - vrcforge_read_avatar_descriptor
  - vrcforge_scan_fx_animator
  - vrcforge_scan_animation_bindings
  - vrcforge_scan_avatar_controls
  - vrcforge_scan_parameters
  - vrcforge_scan_blendshape_drivers
  - vrcforge_ensure_animator_state
  - vrcforge_write_animation_curve
  - vrcforge_get_runtime_observation
support-files:
  - references/workflow.md
---

# VRChat 动画与体型补偿

## 机制与常见误判

- SDK3 的 FX 适合对象显隐、BlendShape、材质槽和 Shader 属性。骨骼与人形动作还受可播放层、Avatar Mask 和层权重影响。
- 简单开关可由 MA Object Toggle、Shape Changer 或 VRCFury Toggle 生成。自带控制器可通过 MA Merge Animator 或 VRCFury Full Controller 合并。原生 FX 局部修复沿用既有状态和绑定。
- AnimationClip 以相对路径、组件类型和属性确定目标。同一片段能同时改变多个对象。移动节点、换模型或合并控制器会改变最终解析结果。
- 未写属性的值取决于 Write Defaults、其他层及恢复曲线。OFF motion 为空既可能有意，也可能造成状态残留。
- 在第 0 帧直接录制新开关曲线，通常只有当前键。用 Add Property 添加组件属性时，非零时长的片段可能在首尾都记录原值。只改首键，一秒片段就可能在 1.000s 写回原值。
- 回跳时对照实际片长、完整曲线、循环边界和过渡。区分静态开关与作者有意的延迟、溶解或混合。不能凭键的时间推断创建方式或自动删键。

## 验收标准

- 已保存的目标层、条件、状态、片段、曲线与指定效果对应。时间点、插值和未涉及的绑定保持原意，提交结果可追溯至实际对象。
- 切换类需求覆盖稳定端点、相关过渡和退出恢复。动态验收有实际运行证据，兼看受影响的手势、口型和体型，不能只凭片段存在判定。
- 多个效果共用属性时，实际驱动来源可解释。移除或替换功能后，保留共享消费者且无意外双重驱动。
- 区分编辑态读回、构建产物和运行画面，标明未观测的路径。

## 按需参考

- [曲线、时序与驱动冲突](references/workflow.md) 适用于回跳、局部补偿、路径失效和空状态。
