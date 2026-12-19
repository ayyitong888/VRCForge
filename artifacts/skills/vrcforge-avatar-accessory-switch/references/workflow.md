# VRChat 饰品安装与开关：操作说明与适用条件

通用原则与验收时机以 [SKILL.md](../SKILL.md) 为准。

## 1. 目标绑定与现状盘点
- 扫描目标饰品完整子树、实际组件、target bone、source、weight、offset、世界坐标、局部骨链、PhysBone、collider 和引用闭包。
- 涉及作者资产安装或异常时，先查随包本地 README 与依赖；本地说明不足、方法拿不准或出现异常时，再查商品页、作者说明和官方文档，社区旧帖须对照本地版本核实。

## 2. 真实结构与挂载路线
- 按真实结构区分 Modular Avatar Bone Proxy、Unity ParentConstraint、VRChat VRCParentConstraint、已有 MA constraint 或实际受权重骨骼；不能仅因为某条路线常见就替换现有绑定。

## 3. 精确原子与 Prefab 解包
- 只有明确请求 Bone Proxy 时使用对应 MA component 原子；只有明确请求修改现有 VRChat constraint source 时使用 `vrcforge_preview_constraint_sources` / `vrcforge_set_constraint_sources`；Unity constraint 转换必须另行明确授权；缺少 MA constraint 写原子时返回 `capabilityGap=true`。
- 若写入目标是场景中的 Prefab instance，先调用只读 `vrcforge_preview_unpack_prefab`（`mode=completely`）核对 GlobalObjectId、源 prefab GUID、依赖 hash 和 scene path；匹配后再经审批和 checkpoint 调用 `vrcforge_unpack_prefab`（`mode=completely`，不给写工具传 `preview=true`），重新绑定并持久读回新对象身份。源 prefab 资产、作者 Modular Avatar 组件、骨架、动画和约束引用保留；普通材质属性写入遵循材质工具自己的身份和保存契约。

## 4. 执行边界与开关设计
- 新建时按用户确认的参数类型/同步方式、菜单路径与动画时序制作开关；不得默认强制独立 Bool、固定 `换装 / 配饰` 路径或 `time=0`。
- 维护现有饰品时按 Write Defaults、恢复路径及动画证据保留有效参数、菜单路径、FX/动画时序和 OFF 空 Motion；若证实其中有错误，只在用户批准的精确差异范围内修复。初始场景基线及未涉及对象保持不变。

## 5. 验收读回与停止条件
- 回读 `绑定/骨骼 → 用户确认的选择器 → FX → 动画 → 菜单`；不把饰品未经用户设计并入其他选择器，也不改其他服装、发型和饰品。静态读回与对象启用不替代实际视觉检查或运行态表现。
- 面捕相关的安装/serialized 配置读回与 Play 运行验收分开；执行模式下，逐步审批、自动审批、完全权限均可直接进行任务所需的有限本地 Play/Gesture Manager 观察，包括进入和退出 Play、换装往返与面捕冲突检查，无需单独提问。结束或失败后恢复原 Play 状态，资产写入仍遵循原审批规则。
- 每笔写入遵守当前权限策略，绑定精确目标、preview、checkpoint 和写后回读；回滚必须单独确认。
