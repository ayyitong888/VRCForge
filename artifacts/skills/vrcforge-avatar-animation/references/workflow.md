# FX 与动画绑定

## 相对路径与层

[MA Merge Animator](https://modular-avatar.nadena.dev/docs/reference/merge-animator)默认相对组件位置解释路径，可配置为 Avatar 根或其他基准。它向目标层追加控制器。既有原生 FX 的路径从实际 Animator 根解析。相同片段在两个根下可能作用于不同对象。

[SDK3 可播放层](https://creators.vrchat.com/avatars/playable-layers/)中，后求值的有效动画可能覆盖前一层。排查复合效果要区分控制参数、条件、层权重、Mask、Motion、子状态机和 Blend Tree 子片段。局部绑定可用 clipPaths 与 bindingSelectors 定位。未取全的页不能支持“没有其他驱动”。

## 时间线与恢复

- 显隐通常是离散变化。片段末尾保留原值、循环、Exit Time 或转场混合都能造成回跳。端点与整个有效时间范围的值能区分这些原因。
- 单个静态键适合确实恒定的属性，不应抹平已有节奏。材质对象引用、浮点曲线和颜色分量的绑定类型不同。
- [Write Defaults](https://vrcfury.com/components/fix-write-defaults/)影响未被当前状态写入的属性。空 OFF motion 是否有效取决于恢复来源。不能因存在空状态就统一补动画或切换整个控制器的设置。
- 衣物补偿作用于受影响 Renderer，切走恢复目标状态。与表情、唇形或 MA Shape Changer 竞争同一键时，Inspector 里的静态权重只说明初始值。
- 源片段更新与运行中的 NDMF 副本可能不同。可比较同一状态下实际采样值、可见几何和保存结果，区分源资产错误、构建未刷新与运行覆盖。
