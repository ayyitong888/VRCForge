# VRChat 胸部动态骨骼检查：操作说明

本流程全程只读：不创建或恢复 checkpoint，不进入播放模式，不写任何 Unity 资产。通用红线以 [SKILL.md](../SKILL.md) 为准。

## 1. 目标绑定与现状盘点
- 固定 Avatar 和当前 Descriptor，仅用只读原子盘点现有 breast setup、左右骨骼、Body renderer、实际受权重骨骼和 prefab 引用。
- 需要核对作者预期配置时先查本地 README/安装说明；不足时退出本只读范围查作者说明或官方文档，缺资料仅标注未核实项。

## 2. 真实结构与引用闭包
- 扫描现有 PhysBone、collider、constraint source、Modular Avatar 组件、动画绑定、`MPB_*` 参数与实际引用闭包，保留所有层级和原始对象。

## 3. 编辑态与构建产物边界
- 明确区分编辑器 authoring setup、第三方 Modular Avatar / NDMF 构建阶段（可配合 `vrcforge_get_ndmf_errors` 查看最近保留报告）和最终生成物；当前 FX 没看到生成参数不等于最终构建产物不存在。

## 4. 证据缺口与退出后转交
- 左右骨骼、source 引用或最终 build-time FX 无法证明时返回具体证据缺口，不猜测、不修改。
- 审计退出后，只有在用户另行明确授权时，才可把已确认的 serialized 字段交给 Core 176 通用组件/属性工具；必须重新绑定、preview、approval、checkpoint 和持久读回，禁止作者任意方法、动态 C#、猜测物理值或把审计结果当作写入授权。

## 5. 输出报告与停止条件
- 输出只读检查证据、无法证明项和验证结果；静态组件/字段存在不替代实际运行摆动效果。不进入播放模式、不截图写文件、不改参数、不修复。
