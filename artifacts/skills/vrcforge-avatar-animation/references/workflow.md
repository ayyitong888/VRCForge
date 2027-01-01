# FX 与动画绑定

## 相对路径与层

[MA Merge Animator](https://modular-avatar.nadena.dev/docs/reference/merge-animator)默认相对组件位置解释路径，可配置为 Avatar 根或其他基准。它向目标层追加控制器。既有原生 FX 的路径从实际 Animator 根解析。相同片段在两个根下可能作用于不同对象。

[SDK3 可播放层](https://creators.vrchat.com/avatars/playable-layers/)中，后求值的有效动画可能覆盖前一层。排查复合效果要区分控制参数、条件、层权重、Mask、Motion、子状态机和 Blend Tree 子片段。局部绑定可用 clipPaths 与 bindingSelectors 定位。未取全的页不能支持“没有其他驱动”。

## 时间线与恢复

- [Unity 动画窗口](https://docs.unity3d.com/2022.3/Documentation/Manual/animeditor-AnimatingAGameObject.html)的 Add Property 与录制新属性有区别。片长为零时没有分离的末键，其他片长要看实际结束时间。显隐通常是离散变化，片尾原值、循环、Exit Time 或转场混合都可能造成回跳。
- 用 `vrcforge_scan_animation_bindings` 的 `bindingView=index` 定位目标片段、相对路径、组件和属性，再用 `bindingView=details` 读取整条曲线。按 `paging.nextRequest` 续读绑定和片段，单条键未取全时将该行的 `nextKeyRequest` 合并进原请求，保留目标和筛选条件。
- 对照每个键的时间、值和首尾差异。浮点曲线结合切线、权重和环绕模式判断插值，引用曲线看各键指向的对象。两次运行采样只说明各自时刻的状态，无法确定中间持续了几帧或由哪枚键引起。
- 单个静态键适合确实恒定的属性，不应抹平已有节奏。材质对象引用、浮点曲线和颜色分量的绑定类型不同。
- [Write Defaults](https://vrcfury.com/components/fix-write-defaults/)影响未被当前状态写入的属性。空 OFF motion 是否有效取决于恢复来源。不能因存在空状态就统一补动画或切换整个控制器的设置。
- 衣物补偿作用于受影响 Renderer，切走恢复目标状态。与表情、唇形或 MA Shape Changer 竞争同一键时，Inspector 里的静态权重只说明初始值。
- 源片段更新与运行中的 NDMF 副本可能不同。可比较同一状态下实际采样值、可见几何和保存结果，区分源资产错误、构建未刷新与运行覆盖。
