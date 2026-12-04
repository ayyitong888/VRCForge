---
name: vrcforge-avatar-expression-menu
title: VRChat 菜单制作
description: Inspect or author only the user-requested VRChat expression-menu path, submenu, page or control while preserving unrelated avatar structure and respecting VRChat's eight-control limit.
permission-mode: approval_required
risk-level: high
entrypoint-tool: vrcforge_list_avatars
allowed-tools:
  - vrcforge_list_directory
  - vrcforge_find_files
  - vrcforge_read_text_file
  - vrcforge_list_avatars
  - vrcforge_read_avatar_descriptor
  - vrcforge_get_asset_info
  - vrcforge_scan_avatar_controls
  - vrcforge_scan_parameters
  - vrcforge_scan_fx_animator
  - vrcforge_scan_inbound_reference_closure
  - vrcforge_preview_manage_expression_menu
  - vrcforge_manage_expression_menu
  - vrcforge_preview_ensure_expression_menu_control
  - vrcforge_ensure_expression_menu_control
  - vrcforge_preview_ensure_expression_parameter
  - vrcforge_ensure_expression_parameter
  - vrcforge_preview_manage_expression_parameters
  - vrcforge_manage_expression_parameters
  - vrcforge_preview_manage_fx_animator
  - vrcforge_manage_fx_animator
  - vrcforge_run_validation_report
  - vrcforge_build_test_readiness
support-files:
  - workflows/expression-menu.json
  - references/workflow.md
---

# VRChat 菜单制作

## 目标与红线
1. **按用户指定范围改**：只改目标菜单分类、子菜单、翻页或控件，保留范围外的根菜单顺序、名称、图标、alias 与参数。
2. **不预设固定结构**：以当前 Avatar 证据与用户要求为准，不预设固定分类顺序，也不无请求地重排或暴露隐藏参数。每页最多 8 项（含翻页占位）。
3. **观察边界**：序列化读取或扫描通过只证明配置存在，不替代实际运行态切换与外观验收。

## 什么时候使用 / 不使用
- **使用**：单独检查、创建或调整 expression menu 分类、子菜单、翻页或控件。
- **不使用**：完整制作衣柜时不另装本 Skill；不擅自重建根菜单、批量重排或顺手创建动画。

## 按需研究与能力边界
- 先看素材本地 README 与现有配置；方法拿不准、本地说明不足或操作异常时，再查官方文档或社区解法（社区旧帖仅作线索，动手前对照本地版本核实）。内部 Agent 受工具范围限制时可通过 `vrcforge_exit_skill` 临时退出研究再按需重读。
- 涉及贴图/图标资产替换时，不凭文件名猜用途；付费资产保持本地。

## 核心实操
1. **局部定位**：只读时优先从 Descriptor 取根菜单引用，用 `vrcforge_get_asset_info`（`includeText=true`）沿指定分支局部读取；不强制展开整棵菜单树（仅在无法定位目标或用户明确要求全树审计时再调用 `vrcforge_scan_avatar_controls`）。
2. **参数设计由 Agent 负责**：控件确实需要新增或变更参数时，由 Agent 根据工程证据与用户意图拟定精确参数名、类型与行为并放入 preview 批准，不要求用户预先手写 Unity 参数字段；再调用 `vrcforge_preview_ensure_expression_parameter` / `vrcforge_ensure_expression_parameter`。
3. **双向关联清理**：删除菜单或参数时按 [双向关联清理](references/workflow.md#linked-removal) 一起处理——删菜单清理不再使用的 Expression Parameters 与 Animator 参数，删参数同步处理引用它的菜单控件及驱动；保留仍服务其他功能的共享引用，不留下悬空引用或顺手删除共享动画。
4. **写后回读与审批**：写后精确回读目标菜单控件和关联参数。每笔写入经过当前权限策略、精确 preview 与 checkpoint，回滚需单独确认。

详细步骤见 [操作说明](references/workflow.md) 和 [工作流契约](workflows/expression-menu.json)。
