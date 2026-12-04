# VRChat 发型切换：操作说明与适用条件

通用原则与边界以 [SKILL.md](../SKILL.md) 为准。

## 1. 目标绑定与现状盘点
- 固定目标 Avatar 并读取 Descriptor 实际绑定的 Parameters、FX、Menu；扫描现有头发、默认发型、选项总数、骨骼、PhysBone、动画和菜单。
- 涉及作者资产安装或做法存疑时，先读本地 README 与依赖；本地说明不足或出现异常时，再查商品页、官方文档和社区线索，对照本地版本核实。

## 2. 沿用已有结构 vs 新建默认建议
- **沿用已有结构**：已有 Avatar 按扫描证据保留原有参数类型、默认值、菜单位置/层级、动画时序、独立或互斥语义与恢复行为。不得因为数量变化自动迁移 Bool/Int；只有用户明确要求迁移时才走 `hair_int_migration` 路径（先盘点并 preview 全部旧消费者、菜单、FX、动画及回滚范围，再经批准执行）。
- **从零新建时的默认建议**：VRC School 的 [Multi-Toggles 指南](https://vrc.school/docs/Avatars/Multi-Toggles/) 将少于 8 个互斥选项时用多个 Bool、8 个及以上用单个 Int 列为节省 synced memory 的常见做法（8 个处两种方案等价）。这只是针对互斥切换的新建默认参考，不是平台强制规则，也不是“用户已确认的个人偏好”；用户只需要明确效果需求（如互斥/可叠加、菜单位置），具体参数方案由 Agent 结合兼容要求拟定并在 preview 展示。

## 3. 精确原子与骨骼物理保护
- 实际绑定是 Head Bone Proxy 时，才用对应 Modular Avatar component preview/write；保留发型局部骨链、PhysBone、collider 和 prefab 根，不把独立骨骼盲目合并进主骨架。

## 4. 执行边界与动画核对
- 按当前权限策略及批准的具体设计处理 parameter、FX transition/state 和动画曲线，不强制 `time=0`。
- 根据 Write Defaults、默认头发恢复路径及现有动画证据判断 OFF 空 Motion 是否正确：确认行为有效时保留；确认错误且批准修复差异时才修正。

## 5. 写后回读与停止条件
- 新建时按用户确认的目标放置菜单；修改时沿用现场确认的现有路径及分页。保留原根菜单、图标、拼写和其他发型；写后回读完整 `菜单 → 参数 → FX → 动画 → 发型对象` 链。
- 静态配置与扫描读回不替代多角度外观或运行态切换检查。每笔写入遵守当前权限策略，绑定精确目标、preview、checkpoint 和写后回读；回滚必须单独确认。
