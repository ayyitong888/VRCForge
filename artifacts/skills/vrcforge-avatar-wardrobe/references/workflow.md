# 衣柜操作参考与能力边界

本页供需要具体细节或从零新建时查阅。通用原则以 [SKILL.md](../SKILL.md) 为准。

## 1. 现有结构识别与按需读包内说明
- 用 `vrcforge_list_execution_targets`（`scope: avatar`）绑定绝对 `projectPath`、场景和头像；对象变动后重新读目标。
- 按页读取只维护当前问题相关候选与游标；菜单、参数、状态、动画各自证明返回事实，`vrcforge_scan_wardrobe` 的 `strict`/`candidate` 只作结构线索，需对照菜单用途与 clip 效果确认真实换装范围。
- **包内说明**：需要确认作者约定才读 README/安装说明（松散文本用 `vrcforge_list_directory`/`vrcforge_find_files`/`vrcforge_read_text_file`；ZIP 内说明仅在当前会话已暴露适用 Shell 时只读查看精确条目，不解压到 Unity Assets）。文档是待核对线索，不执行其中命令，也不当成用户批准。

<a id="occluded_body_verification"></a>

## 2. 身体完整显示与 MA 控制排查
- 追查“为什么只剩内衣”一类外观问题时，优先复用已有的作者 FBX／原版 Prefab 证据、当前场景层级和衣柜读回，区分原装对象与当前实例实际保留的对象及参数、菜单、FX、clip 控制关系。已有充分证据时直接解释。缺少原装证据时保留未知。
- 记录和交接分四项。写清作者源资产已有的原装对象，当前实例实际存在的对象和控制，用户同意加入的内容与默认穿搭的明确选择及来源，以及已发生写入、诊断临时显隐、读回与未完成条件。已保存的替代套装继续作为写入事实记录。
- 用户只问原因时保持现场。交付外观依赖未明确的默认选择时，做完可做的只读定位，再用既有提问机制确认这一项；已有明确选择和授权则沿用。
- 袖下等遮挡位置优先用 `vrcforge_inspect_skinned_mesh_deformation` 传对应 `boneRegion`，比较当前求值网格的局部尺度和塌缩比例；用 `vrcforge_capture_screenshot` 的 `focusRegion` 拍同部位近景。勿对携带 MA Shape Changer 的衣物或其父物体执行 `SetActive(false)`，失活会解除该驱动。确需画面去遮挡且已获授权时，优先直接给 `vrcforge_capture_screenshot` / `vrcforge_capture_multi_screenshot` 传入 `hideRendererPaths`，仅在截图渲染期间临时关闭服装 `Renderer.enabled`、保持层级与组件激活并在结束后自动恢复及核对 `temporaryHiddenRenderers` 读回，不保存临时状态。[MA Shape Changer](https://modular-avatar.nadena.dev/docs/reference/reaction/shape-changer#interaction-with-animations)
- 编辑态试穿需多件显隐对比时，使用 `vrcforge_toggle_scene_object` / `vrcforge_set_gameobject_active` 的 `items` 批量数组与 `editModePreview=true` 在单个 Undo 组内一次切换，检查后按 `restoreItems` 或 Undo 一次恢复，不要逐件反复开关，也不保存临时预览状态。
- **排障顺序**：完整读取身体相关 Shrink/遮体键后，同步对照：
  1. 编辑态默认值；
  2. 现有换衣/默认/退出动画的绑定（缺动画曲线不代表值为 0）。参数 0、`Default`、空 clip 或只有 timing curve 的 clip 均不能证明恢复原装；没有对象显隐绑定的 clip 也不能证明主动关掉全部服装；
  3. **Modular Avatar Shape Changer / Delete** 组件（MA 官方不建议 Shape Changer 与其他动画同时控制同一个 BlendShape；多组件按顺序有实际优先级，Delete 也有静态与可动画差别；权重归零、对象启用或 Renderer 存在都不等于身体视觉完整，不要只看组件存在就整组件删除）。
- 返工或换装状态改变后，只复查受影响的身体区域与驱动；把身体完整显示与服装专属体型分开，避免相互覆盖。
- **读回与截图不一致**。对齐同一头像实例、穿搭、姿势和运行帧，用 Renderer 路径和键名追踪实际写入方。先沿 FX 与合并层查同一绑定的状态、Blend Tree、覆盖权重和参数来源，再查 MA、VRCFury 的生成驱动。没有菜单入口的作者参数也可能在写，例如 `Breast size`；沿参数找到实际曲线。确定生效驱动后再决定改哪条。

<a id="wardrobe_fit_acceptance"></a>

### 身体与衣服验收

- **手臂和腿**：分左右检查上臂、前臂、大腿和小腿。身体部位是否存在，以当前求值网格的有效表面、塌缩和缺面为准；`activeSelf`、Renderer 启用或层级里有对象只能定位。用 `vrcforge_inspect_skinned_mesh_deformation` 的 `clothingRendererPaths` 传当前套装已核实的衣物，核对衣物实际覆盖的曲面及对应肢段蒙皮权重。饰品、邻接肢段的权重和挂在同一骨骼上的对象都不能证明覆盖。短袖或开衩只遮住部分时，露出的部分仍须完整。证据不足处记为未判定。
- **缩体与删面**：实际被衣物遮住的区域保留作者既有缩体。露出的皮肤因缩体塌缩或删面出现缺口时，定位受影响表面和实际生效的驱动。多个部位共用一个驱动时，先查它对各部位及其他套装的作用，再在批准范围内调整。构建期永久删面只有在所有可达套装（含原装）都实测遮住受影响表面时才可保留；衣物开关或权重归零无法复原永久删除的面。改完按同姿势读回拓扑、塌缩和切回后的外观。
- **胸部**：从作者默认动画找候选映射，用实际几何和同姿势试穿核对素体与启用衣物的键值和共存效果。用试穿确认的值落到每套状态，已验证可共存的键可以叠加。证据不足的映射或权重标为未知。
- **疑似穿模**：在编辑态或已停稳的目标穿搭中看到身体穿出衣料先按穿模排查。运行时先核对目标层的实际动画和姿势，排除准备动作、过渡和切回后的画面。仅过渡中露出就单记闪现，缺少停稳画面时不判通过或穿模，也不据此修改。先看该套问题部位的衣料边界，必要时在同姿势下补近景或侧视，核对身体、衣物的求值网格交叠。实际确认为开口时再归为设计。
- **脚跟与足部**：在同姿势和同一参考面核对脚跟、前掌、鞋底，确认脚在鞋内，无明显穿出鞋面、穿地或悬空。保留无法判定的点。
- **轻微版型穿出**：核心部位已实测通过、穿出只发生在局部版型、现有调节项已试且无合适设置时，保留位置、实测程度和无法判定范围，作为提示汇报，不阻断核心验收。明确要求该部位无穿出的任务仍按该要求验收。禁止为了消除这类穿出克隆或重做作者衣物网格。

<a id="原模服装叠穿与切换"></a>

## 3. 原模服装叠穿与切换
1. 从原模层级、默认穿搭及动画/MA 组件找出可能影响当前新衣的自带内搭、袜子、袖口、系带等小件，按部位记下精确路径和现有绑定。
2. 保持同一新衣、姿势与体型。接触面太小时补侧面或近景；被遮挡时按[局部排查](#occluded_body_verification)保持身体驱动状态。对有疑点且能独立控制的小件做显隐对照，区分作者设计开口、意外露肤与穿模。
3. 贴合不穿模的保留遮盖。穿出新衣时先核实是否为原模残留，排查自身调节键和跨网格同名键。仅在授权范围内处理已确认的残留件，隐藏当前套装自带可见部件须用户明确同意。父级开关仅在所有子件期望状态一致时使用。无法拆分的联动件如实记录未决取舍。
4. 写入该套、默认/退出及其他受影响状态后，独立读回 `activeSelf`、父级状态和 FX/MA 驱动，并验证原装与各套服装间的往返切换。

<a id="身体与衣服形态同步"></a>

## 4. 身体与衣服形态同步及体型适配
- **MA Blendshape Sync**：从作者配置、实际驱动和目标效果确认衣服应跟随身体后，沿用现有同步关系，以身体为源、衣服为目标；先查已有绑定及组件，避免同名键被重复驱动，不建“身体→衣服→另一件衣服”的链式同步；不同名键只按作者说明映射。写后读回源 Renderer、源 Shape、目标 Shape 与权重，空组件不算完成，单次拉权重不能替代同步；若工具暂不支持写入绑定列表，如实报告能力缺口。运行态 MA 通过复制动画实现同步，不顺带承诺表情或口型同步。依据：[MA Blendshape Sync 官方文档](https://modular-avatar.nadena.dev/docs/reference/blendshape-sync)。
- **适配范围与外观取舍**：用户说“袖子下面手臂有缺口”时，默认保留用户体型，主动使用衣服已有的适配键、修正上一套残留的遮体状态，并把有效改动落到这套衣服。技术试调沿用写入审批和 checkpoint。只有仍需改变用户希望保留的外形，或需在版型、身材、删套装之间取舍时，才说明可见差异，请用户决定。沿用当前明确选择，不从旧偏好推导。删套装只涉及该套实例与专属引用，全局改变胸部尺寸或身材比例仍需用户明确授权。

### 从试调到逐套配置

<a id="multi_wardrobe_isolation"></a>

先按实际 Renderer 和键名列出衣柜范围内需要控制的胸型、缩体与身材键集合。每套状态的 Motion 把这组键完整写一遍，包含本套要恢复的基线值；原装与受影响的退出状态也明确写自己的值。作者适配只提供候选，不用上一套残留值填空。脸、表情、口型和面捕键及驱动保持原样。已有 MA Shape Changer 或 Blendshape Sync 时检查生成后的实际职责，同一目标由确定的驱动负责，再验证原装、退出和邻套恢复。保留素体静态默认权重，`checkpoint` 用于试错恢复。TODO 的 `wardrobe:scan` 指针失效时，按回执精确重读同一 Avatar 的 `vrcforge_scan_wardrobe`。

1. 在该套衣服的现有 TODO 上记录要修的部位。从层级读取实际身体和衣服 Renderer 的完整路径；调用 `vrcforge_scan_blendshapes` 时传 `scope="all"` 与 `rendererPaths=[身体路径, 衣服路径]`，先看实际键和当前权重。已知精确键名时，可加 `blendshapeNames` 缩小读回。记录当时的衣物、状态、视角与现场值。
2. 选择能看出差异的现有控制量，保留同一姿势和问题视角。多衣柜缩体在衣物自己的 MA 或 FX 驱动中试调。其余获批的静态形态试调先走 `vrcforge_preview_blendshape_apply` 再走 `vrcforge_apply_blendshapes`，均传 `scope="all"`。公开写入口用 `avatar` 和 `adjustments[].renderer_path / blendshape_name / target_weight`。用新扫描和问题视图读回实际影响。

   | 试调后看到什么 | 接下来做什么 |
   | --- | --- |
   | 缺口消失，衣服轮廓仍合适 | 把实际有效值和观察回执记在该套 TODO，查它运行时由哪个 clip 或组件控制。 |
   | 外观没改善，或影响其他部位 | 恢复这次试调前的现场值，读回确认；记下已试参数及效果，从现场发现的其他候选继续。 |
   | 编辑态改善，换衣或 Play 后又回跳 | 记录回跳时的参数、state、对象和实际值。沿 state/motion 检查目标 clip 的这条绑定及相关 MA 配置；已授权的运行观察可补时间点与逐帧读数。 |

3. 区分试调前的现场值和各状态要恢复的基线。例如，[工作流的合成示例 `fitExample`](../workflows/wardrobe-authoring.json) 中残留值为 80；试穿确认 A 应为 65，B 自己的有效读回为 25，原装基线为 10。撤销这次临时试调可恢复 80；完成换装后分别切回 A、B、原装，则应读回 65、25、10。在各套 TODO 的 `observed` 写清受影响的 Renderer/属性、该状态的目标值及其依据（原配置读回、试穿或用户确认的回执）。`lastAttempt` 记本次起点、试值与效果。依据不足的状态写入 `remaining`，保留原配置。示例中的路径、控制名、数值和组件身份仅供说明。
4. 对动画拥有的属性，从实际 state/motion 定位现有 clip。用 `vrcforge_scan_animation_bindings` 查 `bindingView="index"`，再按目标 `clipPaths` 与精确 `bindingSelectors` 取 `details`。动画写入的 `bindingPath` 相对 Animator 根，例如扫描到的 `Avatar/Body` 在根 `Avatar` 下写作 `Body`。沿现有预览和审批用 `vrcforge_write_animation_curve` 写 `UnityEngine.SkinnedMeshRenderer` 的 `blendShape.<实际键名>`。每个现有 clip 收到自己的值，保留其他显隐与无关属性。新 clip 先用现有单 clip 或衣柜创建入口建立，再纳入多 clip 请求。每个 `clips[]` 条目二选一：用内联 `curves` 保留该套差异，或用 `curveSet` 引用整组绑定、常量或关键帧都一致的曲线。替换实读且需要调整的既有曲线时才传 `overwriteExisting=true`。示例中 A/B 的另一个属性 `CuffClearance` 同为 40，可共享该片段；三套的 `SleeveFit` 仍分别写入。
5. 对 MA 拥有的目标属性，修改实际驱动它的既有配置。示例 `updateSync` 对已定位的 Blendshape Sync 用 `action="update"`、实读的 `componentIndex` 和 `expectedComponentGlobalObjectId`，用现有预览与审批提交完整 `fields.Bindings`，保留已有的无关绑定。读回 `ReferenceMesh.referencePath`、`Blendshape`、`LocalBlendshape`，核对源权重与目标效果；同步目标沿组件取得效果，避免再向相同目标写一份曲线。`saveScene=false` 的配置仍在内存里，按既有审批完成所需的持久化，并以实际回执记录。
6. 读回已写的绑定、关键值或组件字段，再按授权实际切换相关状态（如 A → B → 原装 → A），复看原问题。用同构图全身图确认整套切换，再把每处问题与改后该套对应部位的清晰画面配对。先看画面中实际穿的是哪套、能否看清接触面；其他套装、改前画面或别处的近景不能代替。遮挡位置使用[局部凭据](#occluded_body_verification)。看见额外衣层时按[叠穿排查](#原模服装叠穿与切换)核对是否为原模内衣，不能凭服装名称推断需要保留。LOD 推测、参数切换、写入或保存成功都不能证明穿模已消失。分别交代编辑态试调、持久配置、运行切换与视觉结果。更新同一 TODO 的 `investigation`，用 `lastAttempt` 保留动作回执、`deliveryRefs` 指向真实 clip 或组件，并记录剩余问题。

## 5. 写入、解包与作者物理组件
- **实例化与解包**：用 `vrcforge_preview_add_outfit` / `vrcforge_add_outfit` 放置时传 `manageWardrobe=false`、`setupOutfit=false`、`unpackPrefab=false`。对象为场景 Prefab instance 时，先调只读 `vrcforge_preview_unpack_prefab`（`mode=completely`）核对 `gameObjectPath`、`unpackMode`、`globalObjectId`、`prefabGuid`、`dependencyHash` 与 `scenePath`，一致后再走审批和 checkpoint 调 `vrcforge_unpack_prefab`（不传 `preview=true`），重绑定身份并持久读回后再 Setup Outfit。素材包与源 prefab 资产保持完整。
- **精确写入**：高级工具有默认分配行为（如省略参数触发 `max+1`）时必须显式传入批准值；写后读回实际状态与受影响依赖，保留无关层与来源资产。
- **作者 PhysBone / Marshmallow**：作者 prefab 已带组件时先保留并核对，按需先运行作者初始化/预设并读回再微调，详情见 [PhysBone 集成参考](physbone-preset-integration.md)。

<a id="wardrobe_write_defaults"></a>

### FX 和 Write Defaults

1. 新增或修改 FX 状态、动画前，用 `vrcforge_scan_fx_animator(writeDefaultsOnly=true)` 读头像 FX WD 概况，定位目标层的状态及 motion。读相关 MA Merge Animator 的源控制器、目标 playable 层和 `matchAvatarWriteDefaults`。核对合并后的有效模式或如实记未知。已有混用先定位来源，避免把新改动叠到混用上，也不擅自批量翻转原状态。
2. **WD Off**：按实际属性归属，在目标套装、原装和受影响邻套的相应状态配置该套需要的显隐、缩体、材质或特效值及退出后的恢复。跨层共享的属性先定位负责恢复的层，逐条读回绑定和值。
3. **WD On**：核对换装后会由默认值接管的属性，例如素体 Renderer 默认权重、对象 `activeSelf`、父级显隐与材质槽。按实际状态往返读回。

<a id="outfit-motion"></a>

### 每套服装的动画

- 从菜单选择值追到 Animator 的转换和状态 Motion。共用 Controller 时可以为每套配置不同的状态、clip 或层。服装已有独立 Controller 时，可用 Modular Avatar 的 Merge Animator 将它的层追加到头像的 FX。读回实际的参数名与值、合并目标、Layer Priority 和 Path Mode。`Relative` 路径从指定根解析。控制服装根之外的身体或配件时，核对从 Avatar 根解析的路径（MA 的 `Absolute` 模式）。[VRChat Expressions Menu](https://creators.vrchat.com/avatars/expression-menu-and-controls/) · [MA Merge Animator](https://modular-avatar.nadena.dev/docs/reference/merge-animator) · [MA Parameters](https://modular-avatar.nadena.dev/docs/reference/parameters)
- 例如，选外套时对应的状态可以显示外套、补偿胸部形态、切换材质并播放溶解淡入。切到雨衣时，其状态可以换一套材质并启动雨滴粒子。给每套列出目标和恢复值，按实际切入、切走、回到默认三个场景核对。服装的独立 Controller 合并后也可能同时写入共用的身体、材质或特效属性，先确认各属性由哪一层驱动以及何时恢复，避免上一套的值残留或覆盖下一套。[VRChat Playable Layers](https://creators.vrchat.com/avatars/playable-layers/#fx)
- 方案碰到新效果时按需求查官方文档。渐变或定时换装查 Unity 状态与转换，材质和粒子查 VRChat FX，简单的显隐、遮体或换材质可查项目已装版本的 MA Reactive Components。静态组合与带时间线的动画各自按需求选择，并核对工具能否编辑目标绑定。[Unity Animation States](https://docs.unity3d.com/2022.3/Documentation/Manual/class-State.html) · [Unity Animation Transitions](https://docs.unity3d.com/2022.3/Documentation/Manual/class-Transition.html) · [VRChat Playable Layers](https://creators.vrchat.com/avatars/playable-layers/#fx) · [MA Reactive Components](https://modular-avatar.nadena.dev/docs/reference/reaction)

## 6. 运行观察与面捕边界
- 执行模式下，逐步审批、自动审批、完全权限均可直接进行任务所需的有限本地 Play/Gesture Manager 观察，包括进入和退出 Play、换装往返与面捕冲突检查，无需单独提问。结束或失败后恢复原 Play 状态，资产写入仍遵循原审批规则。设有限 `duration`/`frame` 预算并保留 `jobId`；pending 或超时只续读原 job 分页。有 Gesture Manager 时优先复用 `vrcforge_start_runtime_observation` 的 `parameterSteps`（可配 `rendererProbes`）在单次运行观察内依次切换原装、目标服装与切回原装并采样画面及形态键，避免重复进出 Play 或逐件切换场景对象。`completed` 不等于视觉通过；结束或失败后恢复原 Play 状态并独立读回。
- 使用 NDMF Apply On Play 时，进入 Play 才为该次运行处理头像和生成合并控制器。改完源 clip 或 Controller 后，退出并重新进入 Play，再绑定新运行实例，复测状态、键值、求值网格和截图。仍在旧 Play 实例中的读数不用于验收这次源改动。[MA Manual Processing](https://modular-avatar.nadena.dev/docs/manual-processing)
- 普通面捕的编辑态安装与配置读回独立于 Play/视觉运行验收，互不冒充或阻塞。

<a id="从零新建与个人偏好"></a>

## 7. 从零新建与个人偏好
仅在用户明确要求从零新建、且确认范围内无须保留已有衣柜时进入（检查/扩展/修复或读取失败不进此分支）。
- **设计来源**：保留用户已确认的默认整套互斥方案和初始选择；用户未明确要求更改时沿用，不额外询问偏好或主动变更。用户明确提出套内单件开关、跨套混搭或命名预设时，再根据现有参数、动画绑定和部件依赖组合实现。预设可由 Animator Parameter Driver 批量设置部件参数，之后允许单独调整。参数类型、互斥关系、可组合性、身体形态联动和菜单布局由现场证据及用户意图确定。新建写入仍经 preview、审批和 checkpoint。
- **Int 骨架与原子路线**：
  - 仅批准 Int 选择器时使用 `vrcforge_create_wardrobe`。`wardrobeStage="skeleton"` 只证明 Int 默认 0、FX Equals 0 与菜单骨架，原装服装未自动接入，也不满足 `manageWardrobe=true` 所需的多值 strict 识别。勿重复创建；首套可用 `add_outfit(manageWardrobe=false)` 后经 `preview_add_wardrobe_outfit` / `add_wardrobe_outfit` 显式传批准值衔接，再在默认态和受影响套装补齐完整互斥曲线并 `vrcforge_scan_wardrobe`。
  - Bool、Float 或其他批准拓扑直接走 `ensure_expression_parameter`、`ensure_animator_state`、`manage_fx_animator`、`write_animation_curve`、`ensure_expression_menu_control` 原子路线。
- **组织与交付**。可在同一轮声明多套已确定的独立动作。宿主按顺序写入，依赖新身份、审批或读回的步骤等结果再提。清晰命名、相关对象相邻。调整顺序、父级或名称前先核对动画路径、骨架、MA 相对引用与入站引用，不破坏现有引用。逐套完成安装读回、开关/恢复/形态补偿核对及多角度检查。
