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
  - vrcforge_get_asset_info
  - vrcforge_get_gameobject
  - vrcforge_get_property
  - vrcforge_capture_screenshot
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
3. **观察边界**：权重归零、对象启用（`activeSelf=true`）、Renderer 存在或静态扫描命中，都不等于视觉外观完整，也不替代多角度视图和运行态验收。
4. **保留现成方案**：修改既有衣柜时沿用它原有的参数类型、拓扑、菜单和过渡；只有从零新建且确认范围内没有保留衣柜时，才按 [references/workflow.md](references/workflow.md#从零新建与个人偏好) 走新建流程。

## 什么时候使用 / 不使用
- **使用**：检查、创建、扩展或修复 Avatar 的换装行为。
- **不使用**：与换装无关的编辑；只读请求不升级为写入或播放控制；未经授权不动作者组件或用户物理配置。
- 用户只问外观、默认穿搭或原因时，已有充分证据就直接解释。当前实例状态不明时，先做必要的只读取证。仅询问原因不更改未确认的默认穿搭、不启用替代套装、不保存场景。

## 观察、验收与提问时机
- **多角度自查**：绕模型看前、后、左右及遮挡处近景（重点看新衣与原衣叠穿、袜口/大腿、鞋/脚交界）；复用有效视图，只补没看清的部位，不把普通取景交给用户。分辨原装开口、花边与穿模时结合邻近视角和作者说明，不凭露肤就缩身体。
- 取景、验收和提问时机见[公共约定](references/common-avatar-rules.md#观察验收与提问时机)。
- 需要用户手调位置时用 `vrcforge_select_scene_object` 选中目标并写明部位，交回后读回变换和绑定。

## 素材说明与按需研究
- 查阅作者说明或处理贴图时见[素材说明与按需研究](references/common-avatar-rules.md#素材说明与按需研究)。

## 现状取证与目标绑定
- 先用 `vrcforge_list_execution_targets`（`scope: avatar`）按头像 `globalObjectId` 选出唯一记录，后续调用保持同一 `projectPath`、场景和头像；接受 `executionTarget` 的工具直接传完整记录。
- 对照作者 FBX／原版 Prefab 和实际换装对象时，用 `vrcforge_get_asset_info` 按确切资产路径或 GUID 读取对象页（`includeObjects=true`）；需要核对 Prefab 的 Renderer 路径时用 `includeRendererMaterials=true`，按 `nextRequest` 补读相关页。页面只覆盖所列对象或 Renderer，用 `vrcforge_get_gameobject` 核对当前场景对象和显隐。证据不足时保留未知项。
- 问“有哪些衣服、默认哪套、怎么切换”时，将 `vrcforge_scan_avatar_controls` 与参数、Descriptor、FX 和动画绑定一起加载；不用 `vrcforge_scan_wardrobe` 候选条目替代完整菜单（同一参数/值的多个菜单入口分别保留）。
- 逐套核对对象开关时按 clip 身份、绑定身份和分页记录，区分写入 1、写入 0 与未绑定；局部改曲线时用 `vrcforge_scan_animation_bindings` 的 `clipPaths` 与 `bindingSelectors`（先 `bindingView=index` 再 `details`），不扫全 FX 或面捕。
- 识别到 Bool/Float/BlendTree 时按实际结构处理，不隐式迁成 Int；Build 同步参数超限如实报告，但不单独阻断已获批准的本地编辑。

## 换装核心实操

### 1. 默认基线与恢复被遮身体
- 在任务记录、回复和交接中分别保留四项事实。
  1. **作者源资产**。记录 FBX／原版 Prefab 中有哪些相关原装对象。
  2. **当前换装对象与控制**。记录场景实例／换装 Prefab 实际保留哪些原装对象，参数、菜单、FX 和 clip 实际控制什么。临时多套开启的 `activeSelf` 只说明观察到的瞬时状态。
  3. **用户确认**。分别记录用户同意加入的内容和已明确选择的默认穿搭，附原话或现有确认记录。同意加入、工具自动批准和场景保存成功各自只说明相应事实。
  4. **执行与待办**。记录实际写入、诊断临时显隐、读回结果及未完成条件。已写入的替代套装如实列为写入，不能补写成用户已选默认。
- 交付外观确实依赖尚未明确的默认选择时，先完成可做的只读定位，再用现有提问机制确认这一项，随后执行依赖该选择的写入。用户已有明确选择和授权时沿用，不重复问。
- `create_wardrobe` 的 `wardrobeStage="skeleton"` 只证明 Int 参数默认 0、FX Equals 0 和菜单骨架，原装服装还未自动接入。参数 0、`Default` 名称、空 clip 或只有 timing curve 的 clip 都不能证明恢复原装；没有对象显隐绑定的 clip 也不能证明主动关闭了全部服装。
- **检查本体与控制**：首次确认基线或出现身体疑点时，按原模型可用方式观察本体；临时隐藏穿戴物仅作诊断，检查结束恢复观察前显隐，不保存成新默认或强制交付裸模。读出身体 Renderer 相关 Shrink/遮体键，并核对换衣动画、默认/退出状态以及 **Modular Avatar Shape Changer / Delete** 控制（MA 官方不建议 Shape Changer 与其他动画同写同一 BlendShape，多组件有优先级，Delete 分静态与可动画模式，不能把“自动恢复”当成万能保证）。
- **精准读写**：读写限定在受影响绑定和状态内，不把全部 BlendShape 清零，也不把含 Shrink 的键机械设为 100；返工时只复查受影响部位与控制。

### 2. Prefab 解包与安装入口
- **先单独实例化**：用 `vrcforge_preview_add_outfit` / `vrcforge_add_outfit` 放置新衣时传 `manageWardrobe=false`、`setupOutfit=false`、`unpackPrefab=false`（已放入的逐套核对，已解包或普通对象跳过）。
- **先预览再解包**：若场景对象是 Prefab instance，先调只读 `vrcforge_preview_unpack_prefab`（`mode=completely`）核对 `globalObjectId`、`prefabGuid`、`dependencyHash` 与 `scenePath`；一致后再经正式审批和 checkpoint 调 `vrcforge_unpack_prefab`（不给写工具传 `preview=true`），重绑定新身份并持久读回后再 Setup Outfit 或配置衣柜。不解包素材包文件或源 prefab 资产。
- **拓扑入口**：只有批准采用 Int 选择器时才用 `create_wardrobe` + `add_wardrobe_outfit`（`add_wardrobe_outfit` 保留旧 clip，需补齐默认与受影响状态的互斥曲线并 fresh scan 后才可用 `manageWardrobe=true`）；批准 Bool/Float 等其他拓扑直接走 `ensure_expression_parameter`、`ensure_animator_state`、`manage_fx_animator`、`write_animation_curve`、`ensure_expression_menu_control` 原子路线。

### 3. 原模叠穿、形态同步与体型适配
- **原模叠穿**：逐套试穿时盘点原模内衣、袜子、袖口、系带等小件；小件多先查父级和现有绑定，同姿势下对照开/关决定保留遮盖或关闭穿模件，写后验证原装与新衣往返切换（详看 [原模服装叠穿与切换](references/workflow.md#原模服装叠穿与切换)）。
- **同名形态同步**：衣服与身体有同名胸型/体型 BlendShape 时，使用 **Modular Avatar Blendshape Sync**（身体为源、衣服为目标，不链式同步）；更新已有 MA 组件用 `vrcforge_preview_add_modular_avatar_component`（`action=update`，传精确 `componentIndex` 和 `expectedComponentGlobalObjectId`）与 `vrcforge_add_modular_avatar_component`。详情见 [身体与衣服形态同步](references/workflow.md#身体与衣服形态同步)。
- **体型适配与取舍**：默认保留用户身体体型。遇穿模或版型冲突需要在“保留这套并调整衣服/身体”和“删除这套衣服”之间取舍时，用人话说明各自改动后请用户选择（旧偏好只是背景，已有当前明确选择则直接执行；删套装只删该套实例与专属引用，不删源包）。用户最新明确允许调整胸部大小时，优先读取双方实际 Renderer/Shape 后用 `vrcforge_preview_blendshape_apply` → `vrcforge_apply_blendshapes` 调整并独立读回，区分全局体型更新与单套适配（单套须在默认及其他受影响状态恢复基线）。

### 4. 层级整理与作者物理组件
- **衣服分区标识**：用户要求便于维护的分区时，在第一套衣服前放无业务组件的空同级分隔对象（如 `── 衣服 / Outfits ──`），不重设父级破坏骨骼/动画/MA 路径。
- **作者 PhysBone / Marshmallow**：先读作者说明和现有组件，保留已有组件不重复添加；需要初始化/预设选择时先正常执行并读回，再做最小微调（初始化可能覆盖 PhysBone 字段），详查 [PhysBone 集成参考](references/physbone-preset-integration.md)。

### 5. 运行观察、面捕边界与收尾
- Play/Gesture Manager 观察需另行明确批准与有限 `duration`/`frame` 预算；pending 只回读原 `jobId` 不重启，结束恢复原 Play 状态并读回。
- 普通面捕的编辑态配置读回与 Play 运行验收分开报告，互不阻塞或替代。
- 每次写入经现有 preview、审批和 checkpoint，写后独立读回；只保存本次目标场景与精确资产；清理与回滚各自需要单独批准。

细节与新建流程见 [操作参考](references/workflow.md) 和 [工作流契约](workflows/wardrobe-authoring.json)。
