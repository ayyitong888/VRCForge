# VRChat Avatar 检查与验收：操作说明

本流程全程只读：不创建或恢复 checkpoint，不进入播放模式，不写任何 Unity 资产。通用红线以 [SKILL.md](../SKILL.md) 为准。

## 1. 目标绑定与现状盘点
- 固定唯一 `projectPath`、Unity Core 身份和用户明确选择的 Avatar；使用 `vrcforge_list_avatars` 和 `vrcforge_read_avatar_descriptor` 记录场景与当前绑定资产。
- 需要核对作者约定或陌生报错原因时，先读本地 README 与安装说明；本地不足时可退出本只读范围查官方文档或社区线索，缺资料仅标注未核实项。

## 2. 真实结构与资产局部读取
- 只读扫描层级、原始身体/服装/头发/饰品、实际加权骨骼、Modular Avatar 相关对象、衣柜状态与引用闭包；保留系统对象和原始命名。
- 定位 Unity 资产用 `vrcforge_find_assets`；找到单个 `.shader`、preset、`.mat` 或 `.anim` 后，用 `vrcforge_get_asset_info` 的 `includeText=true` 读 UTF-8 源、用 `textSearch.literal` 定位窄范围或按分页续读，不批量读无关大文件。
- 确认某个材质序列化后的 scalar、enum 或 Stencil 值时，用 `vrcforge_inspect_material_properties` 指定精确 `.mat`（按 `search` 与 `offset`/`limit` 续页）；文本源或序列化值不等于 GPU/运行时渲染状态，权重归零或对象启用也不等于外观完整。

## 3. 控制与闭环核对
- 扫描 expression menu、parameters、FX animator、animation bindings 和已有衣柜，核对 `菜单 → 参数 → FX → clip → 实际对象` 闭环，区分已读回的绑定与未读取的分页/采样范围。

## 4. 编译、NDMF 与 SDK 诊断（只读）
- 检查 `vrcforge_get_compile_errors`、`vrcforge_run_validation_report` 与 `vrcforge_build_test_readiness`，区分已读回证据、推断项与 SDK 私有面板无法证明的内容。
- NDMF 用 `vrcforge_get_ndmf_errors` 读取最后保留的构建报告；SDK Builder 用 `vrcforge_read_vrchat_sdk_builder_alerts` 读取当前面板缓存。保留原始提示、关联对象/路径、`autoFix.available` 和 `autoFix.action`；未给出的影响范围保持未知。
- 审计阶段可用 `vrcforge_preview_diagnostic_fix` 解析一条已读取的原生 action，但**不执行修复**；若用户后续另行明确授权修复，须退出本只读审计后再经批准与 checkpoint 走写入流程。旧报告仍是旧报告，`needsRecheck` 必须如实保留。

## 5. 输出报告与停止条件
- 输出目标身份、现有系统、缺口、异常和验收建议；不把只读盘点请求升级为修改、Play 切换或上传。
