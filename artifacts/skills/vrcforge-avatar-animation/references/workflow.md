# VRChat 动画与体型补偿：操作说明

通用原则与边界以 [SKILL.md](../SKILL.md) 为准。

<a id="existing-clip-targeted-read"></a>

## 1. 目标绑定与局部精读
- 绑定用户指定的 Avatar 与实际驱动该功能的 Controller（例如头像 FX Controller 或服装的 MA Merge Animator 源 Controller），只深入足以判定目标的路径，不把全项目或无关 Controller 扫描当成前提。
- 已有换衣动画只需改少量曲线时，先从衣柜状态定位现有 clip，再用 `vrcforge_scan_animation_bindings` 的 `clipPaths` 和 `bindingSelectors` 精读目标属性（先 `bindingView=index` 确认绑定身份，再按需读 `details` 页）；key 列表未完整返回时按 `nextKeyRequest` 续读，clip/binding 页跟随 `paging.nextRequest`，不要改 offset 猜页或枚举完整 FX、面捕。调用前以当前目录和已加载 block 的 `selectedTools` 为准。
- 涉及作者资产安装或做法存疑时，先读本地 README 与现有配置；不足或异常时再查作者说明、官方文档和社区线索，对照本地版本核实。

<a id="menu-driven-motion"></a>

### 参数、状态和曲线

- 菜单 Toggle 开启时设置参数，关闭时重置。Animator 根据参数条件进入相应状态，播放该状态的 `AnimationClip` 或 `Blend Tree`。同一个参数也可由多个 Animator 层读取，用来联动不同的已确认目标。[VRChat Expressions Menu](https://creators.vrchat.com/avatars/expression-menu-and-controls/#types-of-controls) · [Unity Animation States](https://docs.unity3d.com/2022.3/Documentation/Manual/class-State.html) · [Unity Animation Transitions](https://docs.unity3d.com/2022.3/Documentation/Manual/class-Transition.html)
- 一个 FX clip 可以同时打开外套、设置身体的合身 BlendShape、替换外套材质槽，并随时间改变材质的溶解值。用骨骼展开裤脚时，按骨骼用途与 Avatar Mask 选择合适的 Playable Layer。用 Unity Animation 的 Add Property 核对实际可动画属性，再按对象路径、组件类型、属性与曲线类型定位绑定。[Unity Animating a GameObject](https://docs.unity3d.com/2022.3/Documentation/Manual/animeditor-AnimatingAGameObject.html) · [VRChat Playable Layers](https://creators.vrchat.com/avatars/playable-layers/#fx)
- 有些绑定是数值曲线，有些是对象引用曲线，例如材质槽的材质替换。选择实际支持该绑定类型的写入方式。若当前曲线工具只支持数值，则保留已有材质引用曲线，按授权使用 Unity Animation 编辑对应绑定或说明能力缺口。需要播放过程时保留时间线，按实际需求设置一次播放、循环或切换后的恢复值。

<a id="official-animation-docs"></a>

### 官方文档索引

按本次目标查对应的官方条目，用项目的 Unity、VRChat SDK 和 Modular Avatar 版本确认可用做法，再核对实际属性、目标平台与当前工具能力。

- **怎么触发**。需要保持选择时用 Toggle，短时触发可用 Button，连续调节可用 Radial Puppet 或轴控件。先查使用的是自定义参数、VRChat 内置参数，还是已有的接触或物理反馈参数，再定转换条件和同步需求。[VRChat Expressions Menu](https://creators.vrchat.com/avatars/expression-menu-and-controls/#types-of-controls) · [VRChat Animator Parameters](https://creators.vrchat.com/avatars/animator-parameters/)
- **怎么播放**。保持某个效果用状态里的常量绑定。需要播放过场时，用多关键帧、循环或带 Exit Time 的后续状态。需要用滑杆拖动时间线时查 Motion Time，需要在多个 Motion 之间连续混合时查 Blend Trees。按实际设计验证中途切走与再次进入的结果。[Unity Animation States](https://docs.unity3d.com/2022.3/Documentation/Manual/class-State.html) · [Unity Animation Transitions](https://docs.unity3d.com/2022.3/Documentation/Manual/class-Transition.html) · [Unity Blend Trees](https://docs.unity3d.com/2022.3/Documentation/Manual/class-BlendTree.html)
- **哪些属性放哪一层**。对象、组件、BlendShape、材质、Shader 和粒子通常由 FX 驱动。移动、姿势或骨骼动画按用途查 Base、Additive、Gesture 或 Action，并核对 Avatar Mask 和覆盖关系。涉及组件或平台差异时查允许列表。[VRChat Playable Layers](https://creators.vrchat.com/avatars/playable-layers/) · [VRChat Allowed Avatar Components](https://creators.vrchat.com/avatars/whitelisted-avatar-components/whitelisted-avatar-components/)
- **进状态时要执行什么**。改参数用 Avatar Parameter Driver，调整层权重用 Animator Layer Control 或 Playable Layer Control，播放音效查 Animator Play Audio。涉及跟踪或口型时查 Tracking Control 或当前 SDK 的面捕接口，确认离开状态后如何恢复。[VRChat State Behaviors](https://creators.vrchat.com/avatars/state-behaviors/) · [VRChat Face Tracking](https://creators.vrchat.com/avatars/face-tracking/)
- **怎样接入已有模块**。服装或饰品带独立 Controller 时查 Merge Animator 与参数重命名。现有 MA 开关、形态或材质组件能按同一菜单联动时，沿实际驱动配置编辑，并核对合并后是否重复驱动同一属性。[MA Merge Animator](https://modular-avatar.nadena.dev/docs/reference/merge-animator) · [MA Parameters](https://modular-avatar.nadena.dev/docs/reference/parameters) · [MA Reactive Components](https://modular-avatar.nadena.dev/docs/reference/reaction)

<a id="outfit-animation-verification"></a>

## 2. 体型补偿与换装复验
- 仅在现场证据支持时区分原服装、内衣、袜子、兽尾、胸型和高跟；未证明的补偿一律不写。
- 给衣柜相关状态列同一组已核实的体型绑定，包括胸型、缩体和身材。逐套在对应 Motion 中完整记录该套确认值，默认和退出有各自的恢复值。作者映射与默认动画只作线索，实际值按试穿及求值网格确认。脸、表情、口型、面捕的键和驱动保持原样。
- 值和截图对不上，先对齐同一头像、状态、姿势和帧，再按 Renderer 和属性查哪些层、Blend Tree、参数及 MA/VRCFury 生成动画写同一个键。即使作者的 `Breast size` 之类参数没有菜单入口，也沿实际绑定追到写入层。判断身体部位是否存在，用 `vrcforge_inspect_skinned_mesh_deformation` 查看求值后的表面和塌缩，`activeSelf` 和 Renderer 启用状态只用于定位。皮肤从衣料里露出先查穿模，结合多视角或局部网格交叠证据确认是否为实际开口。
- 使用 NDMF Apply On Play 时，修改源 clip 或 Controller 后，在任务权限范围内退出并重进 Play，让 NDMF 为新运行生成控制器。绑定新运行实例后再切换测试，读实际动画、键值、网格和截图。[MA Manual Processing](https://modular-avatar.nadena.dev/docs/manual-processing)

## 3. 精确原子与写入边界
- 需要 state 时先用 `vrcforge_preview_ensure_animator_state`，批准后调用 `vrcforge_ensure_animator_state`。只有目标行为和条件由证据确定且批准后，才用 `vrcforge_preview_manage_fx_animator` / `vrcforge_manage_fx_animator` 精确调整现有 controller。
- 既有 clip 保留真实 timeline 与未获批准曲线；仅当批准的新设计明确为静态值时，新建曲线才用 `time=0`。每个精确 binding 先 preview，批准后用 `vrcforge_write_animation_curve` 写入；目标状态、恢复行为或 OFF motion 不确定时先核实或询问。

## 4. 替换同一功能与删层批次

### 替换同一功能
- 仅在用户批准替换本功能时使用：列出旧/新驱动的 controller/层/MA 组件、目标 bindings、enable/default 参数和 neutral 状态。若须临时共存，写清验证方法、结束条件与待退役的精确项；新组件已挂载不等于替换完成，共存也不能单独证明运行冲突。
- 新链路验证后，按批准的 preview/checkpoint 精确停用或移除旧驱动及不再需要的 bindings，不改无关层、参数域或源资产（删除资产仍需单独批准）。回读实际绑定和启用状态，再核对 neutral、开/关及受影响的手势/表情。运行控制遵循当前权限策略，限定预算并恢复原 Play 状态。完全权限下，已授权任务所需的常规本地验收无须另行询问。缺运行证据就保留未验证项。

### 同控制器批量删层
- 仅在实际 schema 明确支持这些 action 时合批：`edits` 支持状态/转换编辑及按唯一 `layerName` 的 `delete_layer`；多个删层使用一个有序批次，先删除同步依赖层再删目标层。剩余同步索引由工具校正，共享 state machine、motion、clip 等子资产保留；任一项缺失、重名或依赖不合法则整批失败，重新扫描修正计划，不拆并发写入。

## 5. 写后回读与验收边界
- 写后重新扫描受影响的 FX state/transition/motion 与 AnimationClip binding/key 值，读取目标对象/BlendShape 对照批准差异。
- `vrcforge_run_validation_report` 与 `vrcforge_build_test_readiness` 只提供验证/就绪证据，不替代实际 Unity/VRChat 运行时测试、视觉观察或 SDK/NDMF 构建；未做项目明确标为未验证。
- 每笔写入遵守当前权限策略，绑定精确目标、preview、checkpoint 和写后回读；回滚必须单独确认。

## 参考资料
- [VRC School：Write Defaults](https://vrc.school/docs/Unity-Animations/Write-Defaults/)
- [VRC School：Dissolve Toggles](https://vrc.school/docs/Avatars/Dissolve-Toggles/)
