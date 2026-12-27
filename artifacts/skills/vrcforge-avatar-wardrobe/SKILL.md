---
name: vrcforge-avatar-wardrobe
title: VRChat 衣柜制作
description: Inspect or author avatar clothing behavior using actual project evidence and the user-approved design. Select only relevant tools; do not infer effects from names or impose a parameter, topology, activation pattern or menu layout.
permission-mode: approval_required
risk-level: high
entrypoint-tool: vrcforge_list_avatars
allowed-tools:
  - vrcforge_list_directory
  - vrcforge_find_files
  - vrcforge_read_text_file
  - vrcforge_list_avatars
  - vrcforge_list_execution_targets
  - vrcforge_read_avatar_descriptor
  - vrcforge_scene_save
  - vrcforge_get_gameobject
  - vrcforge_get_property
  - vrcforge_capture_screenshot
  - vrcforge_capture_multi_screenshot
  - vrcforge_call_user
  - vrcforge_select_scene_object
  - vrcforge_preview_unpack_prefab
  - vrcforge_unpack_prefab
  - vrcforge_scan_avatar_controls
  - vrcforge_scan_parameters
  - vrcforge_scan_fx_animator
  - vrcforge_scan_animation_bindings
  - vrcforge_scan_blendshapes
  - vrcforge_preview_blendshape_apply
  - vrcforge_apply_blendshapes
  - vrcforge_scan_wardrobe
  - vrcforge_get_runtime_observation
  - vrcforge_start_runtime_observation
  - vrcforge_set_play_mode
  - vrcforge_scan_modular_avatar
  - vrcforge_inspect_modular_avatar_component
  - vrcforge_preview_add_modular_avatar_component
  - vrcforge_add_modular_avatar_component
  - vrcforge_inspect_skinned_mesh_bone_usage
  - vrcforge_inspect_skinned_mesh_deformation
  - vrcforge_scan_inbound_reference_closure
  - vrcforge_preview_setup_outfit
  - vrcforge_setup_outfit
  - vrcforge_preview_add_outfit
  - vrcforge_add_outfit
  - vrcforge_preview_create_wardrobe
  - vrcforge_create_wardrobe
  - vrcforge_preview_add_wardrobe_outfit
  - vrcforge_add_wardrobe_outfit
  - vrcforge_preview_manage_wardrobe
  - vrcforge_manage_wardrobe
  - vrcforge_preview_ensure_expression_parameter
  - vrcforge_ensure_expression_parameter
  - vrcforge_preview_manage_expression_parameters
  - vrcforge_manage_expression_parameters
  - vrcforge_preview_ensure_animator_state
  - vrcforge_ensure_animator_state
  - vrcforge_preview_manage_fx_animator
  - vrcforge_manage_fx_animator
  - vrcforge_preview_write_animation_curve
  - vrcforge_write_animation_curve
  - vrcforge_preview_manage_expression_menu
  - vrcforge_manage_expression_menu
  - vrcforge_preview_ensure_expression_menu_control
  - vrcforge_ensure_expression_menu_control
  - vrcforge_set_property
  - vrcforge_set_gameobject_active
  - vrcforge_toggle_scene_object
  - vrcforge_delete_gameobject
  - vrcforge_gesture_manager_status
  - vrcforge_gesture_manager_enter_play_mode
  - vrcforge_gesture_manager_set_parameter
  - vrcforge_run_validation_report
  - vrcforge_build_test_readiness
support-files:
  - workflows/wardrobe-authoring.json
  - references/workflow.md
  - references/physbone-preset-integration.md
---

# VRChat 衣柜制作

## 目标与红线
1. **核心目标**：保留已确认的体型与原有功能，让本次服装在相关可达状态和退出路径中正确显示，不遗留本次改动造成的身体缺失。
2. **分清四件事**：恢复被遮身体、服装遮体、合身调整、用户体型选择各管一摊，不互相偷换。
3. 分别报告显隐写入、形态配置写入和切换后的外观复验。前两项各自读回，最后一项回到用户指出问题的穿搭与视角。
4. **遵循角色自身设计**：先看这个角色的作者说明、实际绑定和换装习惯，按现场证据选安装方式与身体驱动，不套用其他角色的结构。**保留现成方案**：修改既有衣柜时沿用它原有的参数类型、拓扑、菜单和过渡；只有从零新建且确认范围内没有保留衣柜时，才按 [references/workflow.md](references/workflow.md#从零新建与个人偏好) 走新建流程。

## 什么时候使用 / 不使用
- **使用**：检查、创建、扩展或修复 Avatar 的换装行为。
- **不使用**：与换装无关的编辑；只读请求不升级为写入或播放控制；未经授权不动作者组件或用户物理配置。
- 用户只问外观、默认穿搭或原因时，已有充分证据就直接解释。当前实例状态不明时，先做必要的只读取证。仅询问原因不更改未确认的默认穿搭、不启用替代套装、不保存场景。

## 观察、验收与提问时机
- 先拍编辑模式的默认衣柜状态，再在 Play 里用相同取景复查。外观不同就先查实际动画绑定、Modular Avatar 和 VRCFury 的驱动，再判断差异来源。
- **编辑态试穿**：每次试穿都在编辑态用同一姿势和机位对比，重点看胸口、鞋袜和四肢（含手脚），检查穿模、缺失、悬空。看不清就补近景，明显异常未解决不能判通过。多件显隐对比按[操作参考](references/workflow.md#occluded_body_verification)临时预览。
- **运行复验**：执行模式下，逐步审批、自动审批、完全权限均可直接进行任务所需的有限本地 Play/Gesture Manager 观察，包括进入和退出 Play、换装往返与面捕冲突检查，无需单独提问。结束或失败后恢复原 Play 状态，资产写入仍遵循原审批规则。切换复验优先用 `vrcforge_start_runtime_observation` 的 `parameterSteps` 一次提交原装 → 目标服装 → 切回原装的参数序列；无 Gesture Manager 时，对 `vrcforge_toggle_scene_object` / `vrcforge_set_gameobject_active` 传 `items` 与 `editModePreview=true` 批量切换编辑态预览（单 Undo 组），检查后按 `restoreItems` 或 Undo 一次恢复，不要逐件反复调用。
- **换装穿模**只看目标服装和姿势的过渡都已结束、外观已停稳的复看图。每次切换后留首帧，在下次切换前至少隔 1.1 秒复看（`stateBatch` 可重复写入同值）。`diagnostic_only` 只记录闪现，不能据此判穿模、报通过或修衣。`confirm_settled_target_first` 仍须核对目标层实际播放的动画和画面。参数到位、等待时间和 `inTransition=false` 都不能单独证明停稳。缺少证据就记未确认。
- 值和截图对不上时，先查同一 Renderer 的同一键是否被其他层、Blend Tree、参数或生成动画写入。修改 NDMF 参与生成的源动画后，在上述权限范围内退出并重进 Play，再读新生成的控制器和结果。
- **逐处复看**：同构图全身图只判断整套切换。对用户指出或画面中发现的每处异常，先对照当前套装、部位和改后状态，说明实际所见，再判断是否解决。已有清晰局部证据就复用；疑似穿模、额外衣层或看不清时，用 `vrcforge_capture_screenshot(focusRegion=…)` 对准该处，按需换角度。仍无法辨认就写明疑点或未核实范围，不报通过。
- 衣袖等挡住身体时用 `vrcforge_inspect_skinned_mesh_deformation(boneRegion=…)`，保留带 MA Shape Changer 的物体及其父级启用；确需画面去遮挡时给 `vrcforge_capture_screenshot` / `vrcforge_capture_multi_screenshot` 传 `hideRendererPaths` 临时关闭服装 `Renderer.enabled`（保持物体激活并在截图后自动恢复与读回）。见[遮挡部位复核](references/workflow.md#occluded_body_verification)。
- 几何回执有异常而当前图片看不清时，按 `locations.worldMeters` 或衣层交点的 `intersectionMeters` 把镜头对准实测位置，放大或转到侧面再看。
- **核心验收**：左右上臂、前臂、大腿、小腿逐段看当前求值的网格，确认身体表面存在且未缩塌，对象启用状态只用于定位。衣物须在同一肢段有蒙皮权重且实际遮住表面才算覆盖，饰品不算。构建期永久删面须证实所有可达套装都遮住受影响表面。胸部用作者默认动画找键，再按实际几何和试穿核对素体与启用衣物的键值及共存。脚留在鞋内且不穿地或悬空。在编辑态或已停稳的目标穿搭中看到皮肤从衣料中露出先按穿模排查，确认实际开口后才能归为设计。核心通过后，已有服装控制调不掉的轻微局部版型穿出只提示并记录，禁止为消这些点克隆或改原衣网格。见[身体与衣服验收](references/workflow.md#wardrobe_fit_acceptance)。
- 取景、验收和提问时机见[公共约定](references/common-avatar-rules.md#观察验收与提问时机)。
- 需要用户手调位置时用 `vrcforge_select_scene_object` 选中目标并写明部位，交回后读回变换和绑定。

## 素材说明与按需研究
- 查阅作者说明或处理贴图时见[素材说明与按需研究](references/common-avatar-rules.md#素材说明与按需研究)。

## 现状取证与目标绑定
- 先用 `vrcforge_list_execution_targets`（`scope: avatar`）按头像 `globalObjectId` 选出唯一记录，后续调用保持同一 `projectPath`、场景和头像；接受 `executionTarget` 的工具直接传完整记录。
- 对照作者 FBX／原版 Prefab 和实际换装对象时，优先复用已有的作者原装证据、当前场景层级和衣柜读回。用 `vrcforge_get_gameobject` 核对当前场景对象和显隐。证据不足时保留未知项。
- 问“有哪些衣服、默认哪套、怎么切换”时，将 `vrcforge_scan_avatar_controls` 与参数、Descriptor、FX 和动画绑定一起加载；不用 `vrcforge_scan_wardrobe` 候选条目替代完整菜单（同一参数/值的多个菜单入口分别保留）。
- 从每套菜单的参数和值追到实际 Controller、层、状态和 clip。多套衣服可以共用一个 FX Controller 的不同状态，也可以各自用 Controller，经 MA Merge Animator 合入头像的适当层。逐套核对 clip 的实际属性，包括材质、Shader、粒子和需要恢复的值。见[每套服装的动画](references/workflow.md#outfit-motion)。
- 逐套在状态动画里完整写入衣柜范围内已核实的胸型、缩体和身材键，原装和退出状态写对应基线。作者适配只作线索，键值以实际试穿确认。保留脸、表情、口型和面捕键及驱动。见[体型适配](references/workflow.md#身体与衣服形态同步)。
- 逐套核对对象开关时按 clip 身份、绑定身份和分页记录，区分写入 1、写入 0 与未绑定；局部改曲线时用 `vrcforge_scan_animation_bindings` 的 `clipPaths` 与 `bindingSelectors`（先 `bindingView=index` 再 `details`），不扫全 FX 或面捕。
- 识别到 Bool/Float/BlendTree 时按实际结构处理，不隐式迁成 Int；Build 同步参数超限如实报告，但不单独阻断已获批准的本地编辑。
- **FX / Write Defaults**：增改状态或动画前，读取原 FX、目标层和相关 MA Merge Animator 的 `matchAvatarWriteDefaults` 与源状态，遵循已确认的 WD 模式，禁止混用。WD Off 时明确配置各套要驱动或恢复的相关属性。WD On 时核实会接管的默认值并在换装后读回。见[FX 修改规则](references/workflow.md#wardrobe_write_defaults)。

## 换装核心实操

### 1. 默认基线与恢复被遮身体
- 在任务记录、回复和交接中分别保留四项事实。
  1. **作者源资产**。记录 FBX／原版 Prefab 中有哪些相关原装对象。
  2. **当前换装对象与控制**。记录场景实例／换装 Prefab 实际保留哪些原装对象，参数、菜单、FX 和 clip 实际控制什么。临时多套开启的 `activeSelf` 只说明观察到的瞬时状态。
  3. **用户确认**。分别记录用户同意加入的内容和已明确选择的默认穿搭，附原话或现有确认记录。同意加入、工具自动批准和场景保存成功各自只说明相应事实。
  4. **执行与待办**。记录实际写入、诊断临时显隐、读回结果及未完成条件。已写入的替代套装如实列为写入，不能补写成用户已选默认。
- 交付外观确实依赖尚未明确的默认选择时，先完成可做的只读定位，再用现有提问机制确认这一项，随后执行依赖该选择的写入。用户已有明确选择和授权时沿用，不重复问。
- **衣柜交互由用户意图和现场结构决定**：保留用户已确认的默认方案和初始选择；没有明确要求更改时沿用现有默认整套互斥方案，不额外询问偏好、不主动变更。用户明确要求套内单件开关时，让部件显隐同时取决于所属套装和部件开关。要求跨套混搭时，按部位处理互斥，检查遮体和穿模。命名预设可通过 Avatar Parameter Driver 在进入状态时一次设置各部件参数，之后仍可单独调整。参数类型、互斥关系、部件可组合性、身体形态联动和菜单布局根据证据及用户意图确定，不套用统一模板。
- `create_wardrobe` 的 `wardrobeStage="skeleton"` 只证明 Int 参数默认 0、FX Equals 0 和菜单骨架，原装服装还未自动接入。参数 0、`Default` 名称、空 clip 或只有 timing curve 的 clip 都不能证明恢复原装；没有对象显隐绑定的 clip 也不能证明主动关闭了全部服装。
- **先确认身体完整，再逐套覆盖**：在可恢复的编辑态预览中排除服装遮挡和服装驱动的缩体，保留用户体型，确认不穿衣时身体完整显示，记下这组基线。每套从该基线出发，仅在试穿证明确有需要时启用该套专属身体形态，无需调整的部位保持基线。原装缩体只属原装，不照搬到外装。切走时恢复目的套装应有的状态。
- **检查本体与控制**：读出身体 Renderer 相关 Shrink/遮体键，并核对换衣动画、默认/退出状态及 MA Shape Changer 的实际驱动。
- 身体和衣物用 `scope="all"` 加实际 `rendererPaths` 扫描。每套及受影响的退出状态各自记录目标基线和依据；试调前的现场值可能残留上一套 Shrink，只用于解释或撤回本次试调。

### 2. Prefab 解包与安装入口
- **先单独实例化**：用 `vrcforge_preview_add_outfit` / `vrcforge_add_outfit` 放置新衣时传 `manageWardrobe=false`、`setupOutfit=false`、`unpackPrefab=false`（已放入的逐套核对，已解包或普通对象跳过）。
- **先预览再解包**：若场景对象是 Prefab instance，先调只读 `vrcforge_preview_unpack_prefab`（`mode=completely`）核对 `globalObjectId`、`prefabGuid`、`dependencyHash` 与 `scenePath`；一致后再经正式审批和 checkpoint 调 `vrcforge_unpack_prefab`（不给写工具传 `preview=true`），重绑定新身份并持久读回后再检查安装。不解包素材包文件或源 prefab 资产。
- **先装好衣服，再做衣柜**：逐套核实安装，已装好的沿用。需要 Setup Outfit 的先预览、获批执行并读回绑定，按角色原有方式安装的核对相应驱动。确认各套服装随身体正确运动后再配置换装动画和菜单。仅放入场景不算装好。
- **拓扑入口**：只有批准采用 Int 选择器时才用 `create_wardrobe` + `add_wardrobe_outfit`（`add_wardrobe_outfit` 保留旧 clip，需补齐默认与受影响状态的互斥曲线并 fresh scan 后才可用 `manageWardrobe=true`）；批准 Bool/Float 等其他拓扑直接走 `ensure_expression_parameter`、`ensure_animator_state`、`manage_fx_animator`、`write_animation_curve`、`ensure_expression_menu_control` 原子路线。

### 3. 原模叠穿、形态同步与体型适配
- **原模叠穿**。逐套盘点原模内衣、袜子、袖口、系带等底层残留，区分当前套装自带部件。先查父级、绑定和各层网格自身的调节键，再按完整路径对齐身体与衣物的同名键，保留零值。即使完全权限也不得擅自通过关闭物体、禁用 Renderer 或写显隐曲线来掩盖穿模。隐藏当前套装可见部件须先取得用户对具体部件的明确同意。详见[原模服装叠穿与切换](references/workflow.md#原模服装叠穿与切换)。
- **局部量测**。按候选键实际位移影响的骨段和交界线量测，不能用无关骨段的比例证明安全。核对材质混合方式、透明贴图及队列，真半透明衣层下仍能看到身体，不能靠缩体或删面冒充修复。
- **试调复原**。材质队列、FX 曲线或静态权重每次只试一个假设，记录原值、写回执和 checkpoint。在该套 TODO 保留每次试过的值或组合、观察条件、截图引用和结果。再试前先查记录，同条件同值没有新理由不重复试；有新证据时写明变化，结论冲突时对照原图和读回，未解释前保留待确认。用同姿势复验，在该卡 `investigation.lastAttempt` 引用真实观察的 `actionRef`，将 `disposition` 记为 `effective` 或 `ineffective`。未解决或仍不确定时先经批准恢复对应 checkpoint 或精确原值，读回复原结果后再换假设。回滚失败立即保留现场并报告。
- **衣柜往返**。直接写 FX 曲线或静态形态键后也要在同一 Avatar 实测“默认 → 目标 → 切走 → 切回目标”。每次进入目标都读回受影响 Renderer 的键值和部件显隐，核对退出状态，参数变化或写入成功单独不能证明外观通过。
- **多衣柜局部调整**：用户明确要求缩体或局部调整时，保留素体静态默认权重，用该套衣物的 MA Shape Changer 或专属 FX Clip 隔离，并核对退出后原装与邻套的读回。`checkpoint` 用于试错恢复。用服装已有调节项做可恢复试调，在该套 TODO 留下真实驱动与剩余切换。见[逐套隔离与往返](references/workflow.md#multi_wardrobe_isolation)。
- 默认保留全局体型。只有确需在外观效果间取舍时才用外观语言询问，例如保留衣服版型还是调整身形。沿用用户当前选择，旧偏好仅作背景；删套装另按授权处理该套实例与专属引用，保留源包。

### 4. 层级整理与作者物理组件
- **衣服分区标识**：用户要求便于维护的分区时，在第一套衣服前放无业务组件的空同级分隔对象（如 `── 衣服 / Outfits ──`），不重设父级破坏骨骼/动画/MA 路径。
- **作者 PhysBone / Marshmallow**：先读作者说明和现有组件，保留已有组件不重复添加；需要初始化/预设选择时先正常执行并读回，再做最小微调（初始化可能覆盖 PhysBone 字段），详查 [PhysBone 集成参考](references/physbone-preset-integration.md)。

### 5. 运行观察、面捕边界与收尾
- Play/Gesture Manager 观察按上面的运行复验权限执行。限定 `duration` 和 `frame` 预算，pending 时只回读原 `jobId`，不重启。结束或失败后恢复原 Play 状态并读回。
- 普通面捕的编辑态配置读回与 Play 运行验收分开报告，互不阻塞或替代。
- 每次写入经现有 preview、审批和 checkpoint，写后独立读回；只保存本次目标场景与精确资产；清理与回滚各自需要单独批准。

细节与新建流程见 [操作参考](references/workflow.md) 和 [工作流契约](workflows/wardrobe-authoring.json)。
