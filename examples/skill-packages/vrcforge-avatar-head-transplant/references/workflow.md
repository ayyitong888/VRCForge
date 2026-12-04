# VRChat 换头操作说明

通用目标、红线与验收时机以 [SKILL.md](../SKILL.md) 为准。要求 VRCForge 1.7.9+（真 `Bottom` 视角、因果契约与变形诊断能力），默认 Unity 内通过 Modular Avatar 完成，不要求先导 FBX 或进 Blender；仅操作用户有权使用并允许改作的资产，全程保留原 Prefab。

## 1. 清点身份、固定基线与分支分型
1. 确认工程已安装 VRChat Avatar SDK、Modular Avatar 与所需 Shader；放入身体侧和头部侧后，以身体侧为唯一最终 Avatar，保留它的 Descriptor、骨架、衣柜、体型调节与当前身体材质（不得用假设默认或第三方皮肤替代）。
2. 用 `vrcforge_list_avatars`、`vrcforge_read_avatar_descriptor`、`vrcforge_get_gameobject`、`vrcforge_get_property` 读清双方；加载 `materials` 块并用 `vrcforge_scan_materials` 记录当前身体 Renderer、材质槽、Shader、贴图与 Probe Anchor。
3. **LipSync 分型**：只读回当前模式；若为 `Default`，先请求批准再决定 SDK Auto Detect 或指定模式，未解析报 `capabilityGap=true`。`Viseme Blend Shape` 需 `VisemeSkinnedMesh`，`Jaw Flap Blend Shape` 需 Jaw renderer/shape，`Jaw Flap Bone` 需可读 `JawBone`，`Viseme Parameter Only` 需参数消费者；允许多活跃头部 Renderer，但须各自解析。
4. **扫描骨骼与分类分支**：用 `vrcforge_inspect_skinned_mesh_bone_usage` 检查非零权重骨（骨槽存在不等于活权重，零权重槽不等于可安全删骨）。结合 BlendShape、FX、参数、菜单与动画绑定确认属于 `face-tracked`（四件套闭环）还是 `gesture-only`（仅相似 BlendShape 命名不算面捕）。
5. **Prefab 解包**：结构修改目标是场景 Prefab instance 时，先调用只读 `vrcforge_preview_unpack_prefab`（`mode=completely`）核对 `globalObjectId`、`prefabGuid`、`dependencyHash`、`scenePath`，再经单独审批和 checkpoint 调用 `vrcforge_unpack_prefab`（不传 `preview=true`），重绑定新身份并读回（只读扫描与独立材质/贴图资产写入豁免）。

## 2. 准备头部工作副本与局部定位
1. 建立 checkpoint 后，`vrcforge_preview_scene_object_duplicate` 预览所需来源头部工作分支，审批后 `vrcforge_duplicate_scene_object` 创建副本（不复制第二个 Avatar Descriptor、Pipeline Manager、全身 Animator 或无关身体；删多余组件须先审批并确认不是面捕/动画必需组件）。
2. 副本先保持未激活，用 `vrcforge_reparent_gameobject` 放入目标 Avatar 层级，仅用 `vrcforge_set_property` 调整头部容器或来源 Head 的局部位置、旋转和统一 XYZ 缩放；**绝不缩放目标身体、原骨架或衣服**。若真实颈口形状仍不匹配，停下转 DCC 网格处理，不强改矩阵。
3. 隐藏头发、衣领和遮挡手臂，从前、两侧、后及必要底部检查下巴、颈口与比例；整脸肤色差不是几何漏洞。
4. **附属猫耳 / 尾巴**：走 `independent_skeleton_physbone`，连同完整摇摆骨链复制，分别建 `installContainer`（负责统一缩放与位置；猫耳挂 `Head`、尾巴挂 `Hips`）与 `swayChainRoot`（及所有子骨保持 Rest local scale `(1,1,1)`）；闭合 PhysBone Root、Collider、Probe Anchor、Constraint Source、Contact 全部外部引用（零来源引用），闭合非零权重骨。

## 3. Modular Avatar 合骨与面部替换
1. 对头部副本执行 `[ModularAvatar] > Setup Outfit`（`vrcforge_preview_setup_outfit` → `vrcforge_setup_outfit`）。
2. 检查 Armature 上的 `MA Merge Armature`，确认 `Merge Target` 指向目标 Avatar 对应骨骼；骨名不一致时使用 `Adjust bone names to match target`，按需通过 `vrcforge_preview_add_modular_avatar_component` / `vrcforge_add_modular_avatar_component` 增配组件。
3. **条件性 `MA Replace Object`**：仅当旧脸与新脸须沿用目标既有表情/动画路径时，在新脸 renderer 对象添加 `MA Replace Object` 并精确指向目标 Avatar 的旧脸 renderer（两边都叫 `Body` 时先根据材质与 BlendShape 区分旧脸与身体躯干；同一旧对象不可重复替换）。若无精确 MA 写原子，停下交用户在 Inspector 手配，报 `capabilityGap=true`、`ready=false`。
4. 仅在依赖扫描、替换关系和活跃 Renderer 闭环都确认后，再把目标旧头/旧脸标为 `EditorOnly`。

## 4. Descriptor 与两分支控制闭环
1. 重指最终 Avatar Descriptor 的 `LeftEye`、`RightEye`、LipSync/Viseme Skinned Mesh、Eyelids Mesh 与 `ViewPoint`。
2. **`gesture-only` 分支**：只合并保留头部所需的左右手势层，保留目标身体调节、衣柜、移动与原有控制，不复制任何面捕参数、菜单或孤立动画。
3. **`face-tracked` 分支**：将脸部 Mesh/BlendShape、FX/手势与面捕动画、Expression Parameters、Expressions Menu 作为完整闭环合并；保留左右手普通手势降级，最终参数位数以 MA/NDMF 合并结果为准且不超 VRChat 上限。
4. 用 `vrcforge_scan_animation_bindings` 与 `vrcforge_scan_inbound_reference_closure` 核对每条曲线都指向最终**启用**的新脸 renderer（不得指向 staging 分支、旧脸或隐藏来源对象）。普通面捕编辑态配置读回与 Play 运行验收分开报告。

## 5. 颈部接缝分层排查与材质处理
1. 隐藏头发与衣领，水平检查实际露出的下巴前缘、颈口与肩颈交界，按序排除：**真实几何开口 → 转头才现的骨权重断层 → Shader/受光差 → 错误 renderer 材质槽 → 局部纹理边界**。
2. **材质模板路线**：保留用户当前身体材质与贴图；如需统一质感，可 `vrcforge_preview_project_asset_duplicate` → `vrcforge_duplicate_project_asset` 复制身体侧兼容材质作模板，再用 `vrcforge_preview_material_texture_assignment` → `vrcforge_set_material_texture` 放回来源脸部主贴图（眼睛、泪膜、表情层保留原材质）。对照 lilToon Shader、Probe Anchor、Lighting Min/Max、Shadow 与 HSVG，用 `vrcforge_plan_shader_tuning` → `vrcforge_apply_shader_tuning` 做最小调光。
3. **局部颈缝贴图**：仍有一圈色界时，先确认真实皮肤材质槽（不误改表情/眼球槽）。VRCForge 无局部 UV 绘制或重拓扑原子，需要时返回 `capabilityGap=true`、`ready=false`、`failureCause=seam_authoring_atom_unavailable`；等用户在外部分色取样并只修可见颈口/下颌 UV 岛（保护原身体贴图、嘴/鼻/眼/异色瞳、alpha 与界外像素）后，再预览赋值。
4. `MeshHoleShrinker`（须用户允许，正下方对准并从侧面校验不卷入舌头和脸部 shape key）、项圈或重叠仅作用户明确选择的遮盖方案，不宣称已修好几何或色差。

## 6. 必需验收与局部返工收敛
1. **静态与 Gesture Manager 视图**：使用 Scene View（非 Game 相机），临时隐藏遮挡物前先记录状态并在完成后恢复。按需记录并恢复基线参数，检查 Rest、AFK、低头、左右转头、移动（`VelocityZ`）、转向（`AngularY`）、目标体型/默认衣柜及对应手势/面捕控制，并在亮/暗灯下用 `vrcforge_capture_status` + `vrcforge_capture_screenshot` 拍摄包含下巴、颈口与肩线的无遮挡正交视图（斜角仅作辅助）：
   | View | Rotation | 必须覆盖 |
   |---|---:|---|
   | Front | pitch 0, yaw 0, roll 0 | 全脸、颈圈与双肩 |
   | Side left | pitch 0, yaw +90, roll 0 | 下颌至颈部轮廓与肩颈交界 |
   | Side right | pitch 0, yaw -90, roll 0 | 下颌至颈部轮廓与肩颈交界 |
   | Back | pitch 0, yaw 180, roll 0 | 后颈圈与发际线 |
   | Bottom | pitch -90, yaw 0, roll 0 | 真实下巴底视角的完整颈口与肩界 |
2. **4096 贴图与 SDK/本地构建**：需要保持原图尺寸时用 `vrcforge_preview_texture_import_settings` / `vrcforge_set_texture_import_settings` 核对尺寸与 Streaming Mip Maps。只有视觉、动作与闭环全部通过后，再读 `vrcforge_read_vrchat_sdk_builder_alerts` 与 `vrcforge_build_test_readiness` 并按批准运行本地 `vrcforge_build_test_avatar`（保持 `uploadAttempted=false`、`published=false`）。
3. **返工收敛**：局部返工或回滚恢复后，只围绕本次改动及受影响部位、绑定和动作复查，不机械重跑无关全身极限测试。

## 7. 可选诊断（仅遇疑难且另行授权时使用）与故障排查
> 以下深度诊断**不计入必需验收**；默认不跑矩阵、行列式或 bindpose 比较。仅在遇真实异常且获用户另行明确授权时使用，结果仅供定位：
- **猫耳 `vrcforge_inspect_skinned_mesh_deformation` 与 PhysBone A/B 隔离**：先确认 `Head` 挂载与骨链 Rest scale `(1,1,1)` 及全部外部引用闭合，在 Rest、AFK、低头、左右转头下使用同一近根构图与正交视角采集有限顶点、Rest/world AABB、距离分位和重建 skin-matrix，并用检查点临时关闭/恢复 PhysBone A/B 读回基线；报告根部漂移、随姿势变化的缝隙、AABB 突胀/坍塌或非有限顶点等诊断异常，不把诊断结果冒充视觉通过。
- **权重 SMR 诊断与单槽重映射**：仅对 `same_skeleton_smr` / `foreign_skeleton_smr` 核对 `bones`、`rootBone`、`bindposes`、非零权重索引与混合链闭合（`nullBoneCount` 仅作信息项）；单槽重映射需 `vrcforge_remap_skinned_mesh_bone` 且预测指标明显更接近来源基线时方可执行，否则报 `needsDccRerig=true`、`ready=false`。
- **常见故障排查**：
  1. **浮空或炸裂网格**：父级/bindpose/混合链错误 → 查权重、bones/rootBone/bindposes，勿靠缩放身体掩盖。
  2. **静止对齐但动起来现颈缝**：重复 Neck/Head 双重继承 → 查动态下颈部权重目标，用多视角 Rest/动作对照定位。
  3. **PhysBone 瞬移或碰撞无效**：Collider/Root/Probe 仍指向来源 → 查组件目标引用闭包。
  4. **面捕或菜单无响应**：Mesh/FX/Parameters/Menu 四件套断链或指向旧/未激活 Renderer → 核对闭环与实际启用对象。
  5. **扫描为空但仍有引用**：能力缺失或分页截断 → 保留真实 `failureCause`/`blockingReasons`/`capabilityGap`/`needsDccRerig`，不把空扫描当无引用。
- **监督写入与因果契约**：每次写入遵循 `预览 → 批准 → checkpoint → 单一原子写入 → 持久化读回`，内外入口保留 `success`/`status`/`failedStep`/`failureCause`/`rootCause`/`causeChain`/`diagnostics`/`commitState`/`persistedReadback`；commit 未知时先读回不重放；回滚需另行批准。

## 8. 社区与官方文档
- Unity 直接换头实操：<https://note.com/k_sitiya/n/nf8ea57b8b2a6>
- Unity + MA 换头与 Replace Object：<https://note.com/kesera2_vrc/n/n7f9560916970>
- Unity 换头、MeshHoleShrinker 与身体材质模板：<https://daisuki-vrc.com/kimera>
- Modular Avatar Setup Outfit：<https://modular-avatar.nadena.dev/docs/tutorials/clothing>
- Modular Avatar Merge Armature：<https://modular-avatar.nadena.dev/docs/reference/merge-armature>
- Modular Avatar Replace Object：<https://modular-avatar.nadena.dev/docs/reference/replace-object>
- VRChat PhysBones：<https://creators.vrchat.com/common-components/physbones/>
