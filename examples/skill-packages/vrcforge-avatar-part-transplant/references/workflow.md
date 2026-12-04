# VRChat 配件移植操作说明

通用原则、分型与验收边界以 [SKILL.md](../SKILL.md) 为准。要求 VRCForge 1.7.9+（真 `Bottom` 视角与因果契约），默认在现有 Unity 场景内通过 Modular Avatar 完成，不要求先导出 Prefab 或使用 Blender；仅在用户拥有合法源文件且许可允许改作时提取，严禁从他人已上传 Avatar、抓取文件或无授权素材取得配件。

## 1. 盘点依赖并选择唯一路线
1. 将来源 Avatar 与目标 Avatar 放入同一场景（保持来源完整），展开来源 Hierarchy 找出真正可见的配件 mesh，不只看 Transform 骨骼图标。
2. 用 `vrcforge_get_gameobject`、`vrcforge_get_property`、`vrcforge_inspect_skinned_mesh_bone_usage`、`vrcforge_scan_inbound_reference_closure` 与动画/菜单扫描清点：
   - 每个 `SkinnedMeshRenderer` 的非零权重骨索引、`bones`、`rootBone` 与 bindpose（用活权重推导最小骨链，不盲抄全部序列化空骨槽）；
   - PhysBone Root、实际消耗的 Collider 列表、Probe Anchor、Constraint Source、Contact；
   - 动画绑定、FX、Menu、Parameters 及框架路径引用（区分源工程引用与目标端真正需要的消费者）。
   - 扫描被截断或失败不得当成“零引用通过”；隐藏/未激活不等于未使用，骨名相同或刚好对齐也不等于已引用目标骨架。
3. **写前必须选定路线**：
   | 路线 ID | 适用对象 | 必须动作 | 严禁动作 |
   | --- | --- | --- | --- |
   | `rigid` | 眼镜、耳环、发卡、武器、刚性翼等无身体蒙皮配件 | 直挂目标骨或 `MA Bone Proxy`，适配并读回局部 TRS，可选开关 | **Never run Setup Outfit or Merge Armature**、复制来源骨架 |
   | `independent_skeleton_physbone` | 猫耳、尾巴等带独立有界摇摆链的配件 | 复制整分支+完整根到梢骨链；建 `installContainer` 与 `swayChainRoot`；猫耳 `MA Bone Proxy` `target=Head` 或直挂 `Head`；仅统一缩放 `installContainer`，`swayChainRoot` 与所有子骨维持 Rest scale `(1,1,1)`；闭合 PhysBone/Collider/Probe/Constraint/Contact 全部外部引用及非零权重骨链 | Setup Outfit、Merge Armature、只拖半条链、留来源引用、改摇摆根缩放掩盖大小错 |
   | `same_skeleton_smr` | 兼容目标骨架的服装或贴身加权件 | 目标兼容 Armature Merge（如 Setup Outfit）或显式用骨重映射，验证权重/bones/rootBone/bindposes 与变形 | 当作刚性物件处理 |
   | `foreign_skeleton_smr` | 不兼容骨架的服装或带来源身体权重的贴身件 | 有双向 profile 优先外部 MochiFitter，否则外部 Blender 缩放/转权重后回 Unity 跑 Setup Outfit | 靠同名猜测、整套复制来源骨架、写 Unity C# 权重脚本 |
   | `animator_menu` | 后置可选行为开关 | 挂载闭环后再补齐精确 Parameter/State/Menu | 用行为资产反向决定几何/骨架路线 |

> **Module Creator 边界**：Module Creator 只是外部手动导出可复用 Prefab 的可选前置；VRCForge 无内部导出原子，若确实需要该导出，返回 `capabilityGap=true`、`ready=false`、`failureCause=module_creator_export_atom_unavailable`。

## 2. 创建未激活副本与本地尺寸适配
1. 建立复制前 checkpoint 后，`vrcforge_preview_scene_object_duplicate` 预览并经审批复制最小有界分支（不复制来源 Descriptor、Pipeline Manager、全身 Animator 或无关身体/骨架）。
2. 先保持副本未激活（inactive），用 `vrcforge_reparent_gameobject` 挂载后读回局部与世界 Transform。**绝不缩放目标身体、骨架或衣服**：
   - 跨模型大小差异先通过局部位置与统一缩放调整 `installContainer`（`independent_skeleton_physbone` 中 `swayChainRoot` 与所有子骨必须维持 Rest local scale `(1,1,1)`）。
   - 只有实际网格开口/形状必须修改或贴身件保留了来源身体专用权重时，才升级到 Blender/DCC；目标骨挂载、PhysBone 引用重绑与容器统一缩放都在 Unity 内完成。

## 3. 按路线重绑依赖并读回
- **`rigid`（眼镜、帽子等）**：用 `vrcforge_reparent_gameobject` 或 `MA Bone Proxy` 挂到目标 `Head`/`Hand`/`Chest`。若用户已在场景里手工摆好位置，Bone Proxy 选 **`As child keep world pose`** 防止跳回骨原点；新通用配件须对齐原点才用 `As child at root`。调局部 TRS 并读回代理目标。
- **`independent_skeleton_physbone`（猫耳、尾巴等）**：
  1. 如用户要求在场景里手动拖动调整猫耳，保留当前骨链与局部位姿证据；经批准后临时解除冲突连接，调整完毕恢复正式左右耳骨与 PhysBone 关系，同时读回**用户实际调好的 mesh 位置**和外轮廓。
  2. 重绑 `VRCPhysBone.Root Transform` 到复制后的自有摇摆根；把 Collider、Constraint Source、Contact、Probe Anchor 等全部改指目标 Avatar 或已复制分支（零来源引用、零未解析引用）。若末端不动，优先查 Root Transform、`Endpoint Position`、Ignore Transforms、Limit、Collider 及是否被冲突的 Constraint 同时驱动。
  3. **保留内部 mesh 到摇摆骨链的蒙皮绑定**，不要仅因为它是 `SkinnedMeshRenderer` 就跨骨架重映射到目标全身骨架。
- **`same_skeleton_smr` / `foreign_skeleton_smr`**：
  1. 兼容服装放入目标下跑 `vrcforge_preview_setup_outfit` → `vrcforge_setup_outfit`，确认 `MA Merge Armature` 指向目标骨架（必要时 `Adjust bone names to match target`），并用作者文档的 body hide / breast / body shape 解决穿模；需同步体型时加 `MA Blendshape Sync`。
  2. 异体服装先试 Unity 容器/骨位与作者 BlendShape；仍不行且双方转换 profile 齐全时用外部 MochiFitter，否则走外部 Blender 缩放/转权重再回 Setup Outfit。没有对应 profile 时不宣称 MochiFitter 可用。
- **`animator_menu`（可选开关）**：按需预览并批准 Expression Parameter、Animator State 与 Menu Control（或使用工程内用户选择的 MA Merge Animator / Menu Item / VRCFury Toggle；无精确原子交用户手配），只有引用一致且 On/Off 实测均读回才算完成。
- 全部依赖读回确认闭合后，再启用目标暂存副本。

## 4. 按路线收敛的静态与动态验收
使用 Unity Scene View（非 Game 相机），验证返回的旋转角度、范围并确保根部完整入框（斜角只作辅助，不替代正交验收视角）：
- **`rigid`**：从能看清实际附着边界的至少 **2 个有效角度** 检查（如正面与侧面），仅在该配件确有跟随运动时核对对应动作；**不扩成五视角、全身运动或身体/面捕极限测试**。
- **`same_skeleton_smr` / `foreign_skeleton_smr`**：覆盖前 `(0,0,0)`、左 `(0,+90,0)`、右 `(0,-90,0)`、后 `(0,180,0)`，及加权贴合相关动作姿势。
- **`independent_skeleton_physbone`**：
  - 猫耳：头发开启看整体美观，头发关闭检查耳根是否真正贴入头皮（只调耳朵中上段，不压低耳尖掩盖）；用前/左/右/后与底部近根视图核对 Rest 与 AFK（相同相机位置、目标、投影与裁剪），并在 Gesture Manager 验证 `HeadDown`、左右转头、`VelocityZ`、`AngularY`：耳根不浮空、不突胀、无冻结、无来源引用。
  - 尾巴/后置件：覆盖背面、两侧与尾根近景（必要时加 `Bottom`），确保尾根不穿裙且自然跟随 `Hips` 运动与碰撞。
- **底部依赖件**：确有下方遮挡或底面贴合依赖时，补充真 `Bottom`（pitch -90, yaw 0），不用正面/顶视图冒充。
- **动态验收前后**：记录运行时基线并在每轮姿势后恢复与读回；恢复失败则阻断验收。
- **收尾核对**：来源未改变、目标仅此一份副本、所有非零权重骨与外部引用闭合、无多余 Descriptor/Animator、目标原脸/手势/体型/衣柜未受影响；通过后再视需要跑本地 Build & Test（不上传）。
- **返工收敛**：局部返工或恢复只复查本次改动及受影响部位、绑定与姿势，不强制无关全身五视角或极端表情/体型扫描。

## 5. 可选诊断（仅遇疑难且另行授权时使用）
> 以下深度诊断**不计入必需验收**；默认不跑矩阵、行列式或 bindpose 比较，仅在遇真实疑难且获另行明确授权时用于定位：
- **猫耳/尾巴 `vrcforge_inspect_skinned_mesh_deformation` 与 PhysBone A/B 隔离**：在 Rest 与 AFK、head-down、left-turn、right-turn 姿势下，用相同近根构图与五视角记录有限顶点、Rest/world AABB、距离分位与重建 skin-matrix，并可在检查点下临时关闭/恢复 PhysBone A/B；将耳根漂移、随姿势变化的缝隙、AABB 突胀/坍塌/位移、非有限顶点或 skin-matrix 跳变作为诊断异常报告，不冒充视觉通过/失败。
- **权重 SMR 诊断与单槽重映射**：仅对 `same_skeleton_smr` / `foreign_skeleton_smr` 核对 `bones`、`rootBone`、`bindposes`、非零权重索引与混合链闭合；单槽重映射仅在 `vrcforge_remap_skinned_mesh_bone` 可用且预测指标明显更接近来源基线时执行，否则报 `needsDccRerig=true`、`ready=false`。

## 6. 监督写入与因果契约
- 每笔写入经精确 preview、审批与 checkpoint，写后持久化读回；组合步保留每步 `step`、`tool`、嵌套 `result`、`success`、`status`、`ready`、`error`、`failureCause`、`rootCause`、`causeChain`、`failedStep`、`diagnostics`，首错即停不掩盖原因；commit 未知先读回不重放；回滚需另行审批；清理旧件/来源件属独立流程，须重新做完整引用闭包扫描与单独批准。

## 7. 社区与官方文档
- Modular Avatar 官方服装教程：<https://modular-avatar.nadena.dev/docs/tutorials/clothing>
- Merge Armature 适用范围：<https://modular-avatar.nadena.dev/docs/reference/merge-armature>
- Bone Proxy 及保留世界位置：<https://modular-avatar.nadena.dev/docs/reference/bone-proxy>
- Merge Animator：<https://modular-avatar.nadena.dev/docs/reference/merge-animator>
- VRChat 官方 PhysBones：<https://creators.vrchat.com/common-components/physbones/>
- VRChat 用户内容及版权：<https://hello.vrchat.com/legal>
