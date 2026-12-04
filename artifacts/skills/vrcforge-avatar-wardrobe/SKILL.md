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
- **不使用**：与换装无关的编辑；仅提问或讨论方案不触发工具；只读请求不升级为写入或播放控制；未经授权不动作者组件或用户物理配置。

## 观察、验收与提问时机
- **多角度自查**：绕模型看前、后、左右及遮挡处近景（重点看新衣与原衣叠穿、袜口/大腿、鞋/脚交界）；复用有效视图，只补没看清的部位，不把普通取景交给用户。分辨原装开口、花边与穿模时结合邻近视角和作者说明，不凭露肤就缩身体。
- **默认集中验收**：按用户指定时机验收；未指定时，中间由 Agent 自行检查、判断和修正，完成目标后统一提交成果与视图给用户。
- **何时提前 `vrcforge_call_user`**：只在存在真实偏好冲突（如胸型需求与当前服装版型冲突）、授权缺口、不可逆取舍或实际阻断时提前提问；已获明确的选择持续有效。调用后该问题会阻塞等待回复；用户主动接管 Unity 时立即暂停相关写入，交回后读回并保留手改。需要用户手调位置时用 `vrcforge_select_scene_object` 选中目标并写明要调的部位。

## 素材说明与按需研究
- 先扫一眼素材自带的本地 README、安装说明、依赖与用途；有明确前置就照做，没特殊要求直接安装。
- 装完出异常、缺依赖、做法拿不准或本地说明不足时，再去查 BOOTH 商品页、官方文档、作者源码或社区解法（社区旧帖仅作线索，动手前对照本地版本核实）。内部 Agent 受工具范围限制时可通过 `vrcforge_exit_skill` 临时退出研究，再按需重读本 Skill。
- 涉及贴图替换时，先区分完整底图、局部补充、overlay、decal、alpha、mask，不凭文件名直接替换 MainTex；需要合成时先给路线，付费资产保持本地。

## 现状取证与目标绑定
- 先用 `vrcforge_list_execution_targets`（`scope: avatar`）按头像 `globalObjectId` 选出唯一记录，后续调用保持同一 `projectPath`、场景和头像；接受 `executionTarget` 的工具直接传完整记录。
- 问“有哪些衣服、默认哪套、怎么切换”时，将 `vrcforge_scan_avatar_controls` 与参数、Descriptor、FX 和动画绑定一起加载；不用 `vrcforge_scan_wardrobe` 候选条目替代完整菜单（同一参数/值的多个菜单入口分别保留）。
- 逐套核对对象开关时按 clip 身份、绑定身份和分页记录，区分写入 1、写入 0 与未绑定；局部改曲线时用 `vrcforge_scan_animation_bindings` 的 `clipPaths` 与 `bindingSelectors`（先 `bindingView=index` 再 `details`），不扫全 FX 或面捕。
- 识别到 Bool/Float/BlendTree 时按实际结构处理，不隐式迁成 Int；Build 同步参数超限如实报告，但不单独阻断已获批准的本地编辑。

## 换装核心实操

### 1. 默认基线与恢复被遮身体
- **确认默认穿搭**：先用用户说明与项目既有默认/退出状态确认“原装/默认穿搭”（不等同裸体或全关衣服，不凭临时多套开启的 `activeSelf` 推断，证据不足先问）。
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
