---
name: vrcforge-avatar-wardrobe
title: VRChat 衣柜制作
description: Inspect or author avatar clothing behavior using actual project evidence and the user-approved design. Select only relevant tools; do not infer effects from names or impose a parameter, topology, activation pattern or menu layout.
permission-mode: approval_required
risk-level: high
entrypoint-tool: vrcforge_list_avatars
recommended-tools:
  - vrcforge_list_directory
  - vrcforge_find_files
  - vrcforge_read_text_file
  - vrcforge_list_avatars
  - vrcforge_list_execution_targets
  - vrcforge_read_avatar_descriptor
  - vrcforge_scene_save
  - vrcforge_get_gameobject
  - vrcforge_get_property
  - vrcforge_preview_execute_transaction
  - vrcforge_execute_transaction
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
  - vrcforge_scan_blendshape_drivers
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

## 范围与证据

用于检查、创建、扩展或修复 Avatar 换装。只问现状或原因时，用已有证据或补必要的只读检查，不改默认穿搭、不进 Play、不保存。只按本次授权写入，未经授权不动作者组件或用户物理配置。

- 用 `vrcforge_list_execution_targets`（`scope: avatar`）按头像 `globalObjectId` 选出唯一记录，保持同一工程、场景和头像，支持 `executionTarget` 时传完整记录。身份有歧义先确认。
- 分清作者 FBX／原版 Prefab、试调前基线、当前实例、已保存资产和运行值。查当前显隐用 `vrcforge_get_gameobject`。临时 `activeSelf`、同意加入、自动批准或已保存都不能证明用户选了哪套默认。记录用户原话、已写入内容、临时诊断、读回、已验收与待办。证据不足留未知。
- 用 `vrcforge_scan_blendshape_drivers` 沿实际组件和属性核对来源。编辑态和 Play 用相同路径与键筛选，分别检查作者来源、实例、FX 条件与曲线、共享绑定和构建后实际网格与权重。对象消失、换网格、缺页或无法追溯时说明覆盖缺口。
- 交付外观确实依赖尚未明确的默认选择时，先完成可做的只读定位，再仅问这一项。沿用已确认的选择和授权。默认保留全局体型，需要在衣服版型与身形间取舍时用外观语言问用户，旧偏好不能替代当前选择。
- 推荐工具仅用于发现。按当前目录精确名调用，一次取齐需要的定义。独立且已确定的多套动作可同轮声明，Unity 写入由宿主串行执行。依赖新身份、读回或用户决定的动作等结果再提。受限时写前一次说明受限步骤和选择，不自动退出 Skill 或扩大权限。
- 每次写入经现有 preview、审批和 checkpoint，写后独立读回。只保存本次目标场景和精确资产。清理与回滚各自另行审批，回滚失败保留现场并报告。删套装仅按授权处理实例和专属引用，保留源包。
- 同一保存范围内且已决定的兼容修改优先用 `vrcforge_execute_transaction`，一次加载定义和所需写工具。按步骤绑定批准目标。先读组件 GlobalObjectId 和实际序列化字段，`properties` 的 `edits[].values` 键沿用字段原名。未选的候选、暂不保存的修改和依赖新判断的步骤分开。

## 识别与安装

1. 先看[作者说明与取证](references/common-avatar-rules.md#素材说明与按需研究)。用 `vrcforge_scan_avatar_controls` 配合参数、Descriptor、FX 和动画绑定查完整菜单，不用 `vrcforge_scan_wardrobe` 候选条目替代完整菜单。同一参数和值的多个菜单入口分别保留。追到 Controller、层、状态和 clip，核对显隐、材质、Shader、粒子和恢复值。按 clip 和绑定身份分页区分写入 1、写入 0 与未绑定。局部用 `vrcforge_scan_animation_bindings` 的 `clipPaths`、`bindingSelectors`，先 index 再 details。
2. 保留现有参数类型、菜单、拓扑和过渡。沿用已确认的整套互斥方案。要求单件开关时同时考虑所属套装与部件，跨套混搭按部位检查互斥、遮体和穿模。仅确认范围内无保留衣柜且要从零新建时读[新建流程](references/workflow.md#从零新建与个人偏好)，读取失败不代表没有衣柜。
3. 逐套核对现有实例。新衣先预览再放置，传 `manageWardrobe=false`、`setupOutfit=false`、`unpackPrefab=false`。只对场景 Prefab 实例用 `vrcforge_preview_unpack_prefab`（`mode=completely`），核对路径、globalObjectId、prefabGuid、dependencyHash、scenePath 后才经审批及 checkpoint 调 `vrcforge_unpack_prefab`，不给写工具传 preview=true。重绑新身份并持久读回。不解包源资产或素材包文件。
4. 已装好的沿用。需要 Setup Outfit 时先预览、获批执行并核对绑定，验证随身体运动后再做动画和菜单。整理层级前检查骨骼、动画、MA 和入站引用，分区用无业务组件的同级分隔对象。保留作者现有组件，按[PhysBone 参考](references/physbone-preset-integration.md)先初始化并读回再微调，初始化可能覆盖 PhysBone 字段。

## 驱动与身体

- 只有批准的 Int 选择器使用 create_wardrobe 和 add_wardrobe_outfit。skeleton、参数 0、Default、空或只有计时的 clip 均不能证明恢复原装。保留旧 clip，补齐已批准的默认与受影响状态曲线，重新扫描后才可用 manageWardrobe=true。Bool/Float/BlendTree 按原结构处理，不隐式迁成 Int。按需用原子参数、状态、FX、曲线和菜单工具。Build 同步参数超限如实报告，但不单独阻断已获批准的本地编辑。
- 核对原 FX、目标层、源状态和 MA Merge Animator 的 matchAvatarWriteDefaults，不混用 WD。Off 要明确驱动和恢复相关属性，On 核实默认值并在换装后读回。保留脸、表情、口型和面捕键及驱动。
- 在可恢复编辑态预览中排除服装遮挡和缩体驱动，确认身体完整并记录用户体型基线。区分身体恢复、遮体、合身与体型选择。用 scope=all 和实际 rendererPaths 查 Shrink、MA Shape Changer、动画和退出状态。逐套按完整路径记录胸型、缩体与身材键，保留零值。上一套残留和原装缩体不能当通用基线。局部调整用该套 MA Shape Changer 或专属 FX Clip 隔离，保持静态默认权重，切走恢复目的套装状态。
- 核对原模内衣等叠层、父级、绑定、各层调节键与透明度。真半透明处不能靠缩体或删面修复。不擅自关物体、禁 Renderer 或写显隐曲线掩盖穿模，隐藏可见部件须用户明确同意具体部件。用衣物已有控制做可恢复试调，一次验证一个假设。在该套 TODO 记录原值、尝试、条件、截图、回执、checkpoint 及剩余切换，引用真实 actionRef 和效果。无新证据不重复。无效或不确定先获批恢复 checkpoint 或精确原值，读回后再试。

## 逐套验收

- 先拍编辑态默认，再同姿势同机位对照试穿和 Play。异常查实际绑定、MA、VRCFury、Blend Tree、其他层与生成动画。改 NDMF 源动画后重进 Play 读新控制器。全身图只判断整套切换。逐处对照当前套装、部位和改后状态，说明实际所见。疑似穿模或看不清时按 focusRegion 补近景与角度，未确认不报通过。详见[观察与提问](references/common-avatar-rules.md#观察验收与提问时机)。
- 挡住身体时按 boneRegion 查变形，保留 MA Shape Changer 及父级启用，需去遮挡时用 hideRendererPaths 临时隐藏衣物 Renderer，检查恢复结果。逐侧核对上臂、前臂、大腿和小腿的实际表面，露出部分不得缺失或缩塌。同段启用衣物有蒙皮权重且实际遮住才保留对应作者缩体，饰品不算。永久删面须证实含原装的所有可达套装均遮住受影响表面。胸部从作者默认动画找键，按几何与试穿核对素体和启用衣物的权重及共存。检查手脚、鞋袜、穿地和悬空。露肤先查穿模，再确认设计开口。核心通过且已有控制用尽的轻微局部版型问题须记录，不克隆或改原衣网格。
- 执行模式下，逐步审批、自动审批、完全权限均可做任务所需的有限本地 Play/Gesture Manager 观察。确认唯一绑定后，同版多状态优先在一次 Play 内用 `vrcforge_start_runtime_observation`。独立切换传 `stateBatch.states`，省略相机自动拍全身、上身和下身，按需带 regions 和 rendererProbes。累积切换用 parameterSteps。pending 只读原 jobId，按 taskReceipts 取齐各子任务，逐次核对显隐、Renderer 键值及参数恢复。整轮结束恢复原 Play 状态并读回。无 Gesture Manager 时可用 items 与 editModePreview=true 临时预览，用 restoreItems 或 Undo 恢复，不能代替运行验收。
- 每次切换留首帧，至少隔 1.1 秒复看（stateBatch 可重复同值）。核对目标层实际动画、服装与姿势过渡结束、画面停稳。diagnostic_only 仅记录闪现，confirm_settled_target_first 仍需实证。单凭参数、计时或 inTransition=false 不判通过或修衣。分别报告显隐、形态写入和外观复验，面捕编辑读回与运行验收分列。
- 模型先看同版本正常着装的合格实拍。临时隐藏、过渡帧和诊断图只用于排查。仍有已知问题时先说明或询问取舍。外观检查通过后用 `visual_checkpoint` 送审，绑定实际目标、待办和选中帧的 `jobId:fileIndex`，确认卡片带图，等用户验收。

具体参数、局部量测与往返见[操作参考](references/workflow.md)和[工作流契约](workflows/wardrobe-authoring.json)。
