# VRChat 动画与体型补偿：操作说明

通用原则与边界以 [SKILL.md](../SKILL.md) 为准。

<a id="existing-clip-targeted-read"></a>

## 1. 目标绑定与局部精读
- 绑定用户指定的 Avatar 与实际 FX controller，只深入足以判定目标的路径，不把全项目或无关 controller 扫描当成前提。
- 已有换衣动画只需改少量曲线时，先从衣柜状态定位现有 clip，再用 `vrcforge_scan_animation_bindings` 的 `clipPaths` 和 `bindingSelectors` 精读目标属性（先 `bindingView=index` 确认绑定身份，再按需读 `details` 页）；key 列表未完整返回时按 `nextKeyRequest` 续读，clip/binding 页跟随 `paging.nextRequest`，不要改 offset 猜页或枚举完整 FX、面捕。调用前以当前目录和已加载 block 的 `selectedTools` 为准。
- 涉及作者资产安装或做法存疑时，先读本地 README 与现有配置；不足或异常时再查作者说明、官方文档和社区线索，对照本地版本核实。

## 2. 体型补偿与真实结构
- 仅在现场证据支持时区分原服装、内衣、袜子、兽尾、胸型和高跟；未证明的补偿一律不写。
- 按衣服真实需求与用户授权，在该衣服现有换装 clip 中同步写入精确绑定的身体 BlendShape（仅限相关部位，不清空全部形态键，也不把局部胸型换成全身 Shrink）；各套服装适配保持独立，仅在证据确认切换恢复缺失时补充默认/退出恢复，同时核查 Modular Avatar 同步是否与动画重复驱动同一属性。

## 3. 精确原子与写入边界
- 需要 state 时先用 `vrcforge_preview_ensure_animator_state`，批准后调用 `vrcforge_ensure_animator_state`。只有目标行为和条件由证据确定且批准后，才用 `vrcforge_preview_manage_fx_animator` / `vrcforge_manage_fx_animator` 精确调整现有 controller。
- 既有 clip 保留真实 timeline 与未获批准曲线；仅当批准的新设计明确为静态值时，新建曲线才用 `time=0`。每个精确 binding 先 preview，批准后用 `vrcforge_write_animation_curve` 写入；目标状态、恢复行为或 OFF motion 不确定时先核实或询问。

## 4. 替换同一功能与删层批次

### 替换同一功能
- 仅在用户批准替换本功能时使用：列出旧/新驱动的 controller/层/MA 组件、目标 bindings、enable/default 参数和 neutral 状态。若须临时共存，写清验证方法、结束条件与待退役的精确项；新组件已挂载不等于替换完成，共存也不能单独证明运行冲突。
- 新链路验证后，按批准的 preview/checkpoint 精确停用或移除旧驱动及不再需要的 bindings，不改无关层、参数域或源资产（删除资产仍需单独批准）。回读实际绑定和启用状态，再核对 neutral、开/关及受影响的手势/表情。运行控制仍需批准、有限预算与原 Play 状态恢复；缺运行证据就保留未验证项。

### 同控制器批量删层
- 仅在实际 schema 明确支持这些 action 时合批：`edits` 支持状态/转换编辑及按唯一 `layerName` 的 `delete_layer`；多个删层使用一个有序批次，先删除同步依赖层再删目标层。剩余同步索引由工具校正，共享 state machine、motion、clip 等子资产保留；任一项缺失、重名或依赖不合法则整批失败，重新扫描修正计划，不拆并发写入。

## 5. 写后回读与验收边界
- 写后重新扫描受影响的 FX state/transition/motion 与 AnimationClip binding/key 值，读取目标对象/BlendShape 对照批准差异。
- `vrcforge_run_validation_report` 与 `vrcforge_build_test_readiness` 只提供验证/就绪证据，不替代实际 Unity/VRChat 运行时测试、视觉观察或 SDK/NDMF 构建；未做项目明确标为未验证。
- 每笔写入遵守当前权限策略，绑定精确目标、preview、checkpoint 和写后回读；回滚必须单独确认。

## 参考资料
- [VRC School：Write Defaults](https://vrc.school/docs/Unity-Animations/Write-Defaults/)
- [VRC School：Dissolve Toggles](https://vrc.school/docs/Avatars/Dissolve-Toggles/)
