# VRChat 菜单制作：操作说明

通用原则与边界以 [SKILL.md](../SKILL.md) 为准。

## 1. 目标绑定与局部盘点
- 绑定用户指定 Avatar，读取 Descriptor 当前绑定的 Menu 与 Parameters。
- 用户未提供 asset path 时不阻塞：先从 Descriptor 获得根菜单引用，用 `vrcforge_get_asset_info` 按精确 asset path/GUID 读取 UTF-8 持久化文本（`includeText=true`），只跟进命中用户目标的 submenu 分支。只有明确要求全树审计或局部仍无法定位时，才调用 `vrcforge_scan_avatar_controls`（schema 仅接受 `projectPath` / `avatarPath`）作为只读发现，仍只操作匹配请求的分支。
- 涉及作者资产安装或做法存疑时，先读本地 README 与现有配置；不足或异常时再查官方文档和社区线索，对照本地版本核实。

## 2. 真实结构与页面规则
- 菜单结构、顺序、语言、空格、大小写、图标、alias 和参数域均以当前 Avatar 证据与用户明确范围为准；不存在适用于所有 Avatar 的固定根菜单顺序。
- 每页最多 8 项，分页项占位也计入 8 项上限；控件类型须与参数类型匹配。

## 3. 参数设计与精确写入
- 控件确实需要新增或变更参数时，由 Agent 依据工程证据与用户意图拟定参数名、类型、默认值、Saved/Synced 及关联 Animator 行为，列入完整 preview 供用户批准，不要求用户预先手写技术字段。批准后再调用 `vrcforge_preview_ensure_expression_parameter` / `vrcforge_ensure_expression_parameter`（已有参数正确时不重复创建），确保与 Animator 参数类型一致。空参数 SubMenu 可作导航，不能仅凭序列化 `value` 推断为衣物选择器。
- 页面或多项操作用 `vrcforge_preview_manage_expression_menu` / `vrcforge_manage_expression_menu`；单控件用 `vrcforge_preview_ensure_expression_menu_control` / `vrcforge_ensure_expression_menu_control`。
- 将现有控件归入新分类时：先建子菜单，读取源控件完整序列化字段确认工具可保留其行为与显示后，按顺序/类型/值/参数/图标/子菜单引用逐项建立并读回，再移除源页面旧入口（保留引用的子菜单和参数）；若有必须保留但工具无法表达的字段，暂停该控件迁移并说明具体字段。

## 4. 写后精确回读
- 优先以 `vrcforge_get_asset_info` 对精确菜单/参数资产执行 `includeText=true`，确认文本完整（`sourceComplete=true`）后核对目标控件名称、类型、参数、值、图标、submenu 引用，以及 Expression Parameters 的类型/默认/Saved/Synced；二进制或不可读资产时可用 `vrcforge_scan_avatar_controls`、`vrcforge_scan_parameters` 只读核验匹配请求项（scanner 不暴露图标时图标标为未验证）。
- 验证报告与 build readiness 不替代实际构建、视觉或运行态验证。

<a id="linked-removal"></a>

## 5. 删除菜单与参数的双向关联清理
- 删除功能菜单控件时，列出它使用的参数及实际引用（相关菜单控件含子参数、Expression Parameters、Animator 参数、状态/转换/BlendTree/Parameter Driver 及现场 MA 配置），只沿这些引用检查。删除子菜单入口时确认其分支是否仍从其他入口可达。
- 删菜单后对不再被保留功能使用的关联参数，分别用 `vrcforge_preview_manage_expression_parameters` / `vrcforge_manage_expression_parameters` 和 `vrcforge_preview_manage_fx_animator` / `vrcforge_manage_fx_animator` 清理 Expression 与 Animator 两处声明；反过来删参数时用菜单管理工具处理引用它的控件并清理驱动，不能留下失效开关或悬空引用。共享参数仍有保留用途时不连带删其他功能。
- FX 层与状态按实际用途决定是否清理；删层不等于删 `AnimationClip`，共享 clip 与子资产保留。写后回读受影响菜单、两类参数声明与相关驱动；只有改动了 FX/动画行为时，才对受影响的开关和恢复路径做运行核验。
- 每笔写入遵守当前权限策略，绑定精确目标、preview、checkpoint 和写后回读；回滚必须单独确认。

## 参考资料
- [VRChat 官方：Expressions Menu and Controls](https://creators.vrchat.com/avatars/expression-menu-and-controls/)
