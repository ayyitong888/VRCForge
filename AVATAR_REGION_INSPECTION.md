# 按骨骼部位检查 Avatar 的只读接口草案

本提案未注册工具或更改 Core 协议。下方请求和响应均为合成示例。

## 目标和边界

一次检查回答四个问题。哪些可见网格覆盖指定部位，材质是否实际采用透明混合，哪些同名键存在差值，哪个驱动可能或正在写入。所有记录必须来自同一场景、Avatar 和采样时刻。禁止修改权重、显隐、材质、导入设置、动画状态或 Play Mode，不新建资产。存在差值只说明当前状态不同，不能据此自动写成相同数值。

### 为什么 Core 203 还不够

| 已有入口 | 可以复用 | 仍缺的证据 |
| --- | --- | --- |
| [多网格权重](backend/host/register_workflows.py#L64) | 精确路径和大小写敏感的键名，包含零权重的全量扫描 | 扫非零键会漏掉需要对齐的零值，静态值不包含 FX、MA 的实际控制 |
| [位移影响](Assets/VRCForge/Editor/BlendshapeImpactInspector.cs#L72) | 按键、渲染器分页的移动顶点与主导骨区 | 只枚举带形态键的蒙皮网格，无法枚举没有形态键的底层衣物或静态鞋件。主导骨也会漏掉关节另一侧的次级权重 |
| [材质槽](Assets/VRCForge/Editor/ShaderMaterialScanner.cs) 和材质属性读取 | 实际槽位、着色器、贴图、队列、已声明属性 | 需要知道哪些子网格三角形落在该部位，队列或贴图 alpha 单独都不能证明真半透明 |
| [驱动扫描](Assets/VRCForge/Editor/BlendshapeDriverScanner.cs#L100) | FX Clip、MA 组件、Play 姿势和活动绑定、未读项 | 需要把作者配置、构建转换和当前帧求值区分开。不同调用分页时状态可能发生变化 |

只拼四个后端结果会把遗漏的渲染器误报为不存在，或把可能的驱动报成当前生效。首先要扩展 Core 的只读取样和返回契约。复用现有 [区域骨骼与三角面读取](Assets/VRCForge/Editor/Generic/SkinnedMeshRegionInspection.cs)，在同一次 Editor 主线程采样中先建立渲染器、子网格、骨骼和槽位的对应关系，再按需关联键、材质和驱动。当前已注册的变形读取以显式 `boneRegion`、`referencePlane`、`blendshapeNames`/`exclusiveBlendshapeNames` 和 `orderedLayerRendererPaths` 组合通用几何原语；平面回执只报告选中区域及每个外层 Renderer 的精确有符号距离。胸部轮廓只是另有参考网格的专用输出，不能作为其它部位的隐式门槛。后端只做请求校验和紧凑投影。

## 提议的查询

`vrcforge_inspect_avatar_region`，只读。用于局部贴合、穿模、同名键错位及残留衣层排查。不要用于应用权重、隐藏部件、确认视觉验收或判定两个同名键必须同步。例如，用户要求修改袜口形态时，查询本身不能执行该写入。

```json
{
  "avatarPath": "Scene/Avatar",
  "region": "Foot",
  "side": "left",
  "blendshapeNames": ["HeelFit", "CuffFit"],
  "offset": 0,
  "limit": 16
}
```

- `avatarPath` 必须唯一解析到当前已加载场景中的 Avatar。骨区为 `Foot`、`LowerLeg` 或 `Pelvis`，分别对应足与趾、小腿、髋部。左右可选 `left`、`right`、`both`，缺省双侧。骨盆只接受双侧。无法解析目标时返回定位错误，缺骨骼映射时报告覆盖范围未知。
- `blendshapeNames` 限制额外追踪的键，不得过滤掉部位内其余渲染器。默认列出存在同名差值及有位移证据的候选键。分页按整个同名键分组，沿用影响扫描默认 16、上限 32。首页返回局部渲染器索引，后续页沿用同一采样范围。状态已变时标明页不可合并，需要重新查询。
- 用完整路径、组件索引和子网格标识层，不能按短名合并。收集层级活跃、Renderer 启用且未强制关闭的几何。按真实三角面及顶点骨权重归属骨区，包含辅助骨与跨关节三角形，去除退化面及未被引用的顶点。静态件使用绑定父骨和空间相交证据。不能确认的候选列在 `unresolved`，不能因无形态键、未列入衣柜或名字不含服装词而省略。

## 紧凑响应示例

```json
{
  "ok": true, "readOnly": true, "mutationStarted": false,
  "avatarPath": "Scene/Avatar", "mode": "Play", "frame": 218,
  "region": "Foot", "side": "left",
  "layers": [
    {"id": "a", "path": "Scene/Avatar/Body", "index": 0, "slots": [{"submesh": 0, "shader": "Opaque", "queue": 2000, "blend": "opaque"}]},
    {"id": "b", "path": "Scene/Avatar/Look/Legwear", "index": 0, "slots": [{"submesh": 1, "shader": "Sheer", "queue": 3000, "blend": "alphaBlend", "src": "SrcAlpha", "dst": "OneMinusSrcAlpha", "alphaInput": "texture"}]},
    {"id": "c", "path": "Scene/Avatar/BaseLayer", "index": 0, "slots": [{"submesh": 0, "shader": "Cloth", "queue": 2450, "blend": "cutout"}]}
  ],
  "keys": [
    {"name": "HeelFit", "weights": {"a": 100, "b": 0, "c": null}, "missing": ["c"], "spread": 100,
     "impact": [{"layer": "a", "movedVertices": 124, "bones": ["LeftFoot", "LeftToes"]}],
     "drivers": [{"layer": "a", "source": "FX", "clip": "Assets/Look.anim", "property": "blendShape.HeelFit", "state": "observedActive"}]},
    {"name": "CuffFit", "weights": {"a": 25, "b": null, "c": null}, "missing": ["b","c"], "spread": null,
     "impact": [{"layer": "a", "movedVertices": 46, "bones": ["LeftLowerLeg", "LeftFoot"], "boundary": "ankle"}],
     "drivers": [{"layer": "a", "source": "MA", "componentPath": "Scene/Avatar/Look", "state": "configured"}]}
  ],
  "coverage": {"geometry": "complete", "materials": "complete", "drivers": "partial"},
  "unresolved": [{"layer": "a", "reason": "build_time_driver_not_observed"}],
  "hasMore": false, "nextOffset": null
}
```

- 材质返回按槽位实际混合因子、裁剪开关、有效队列及 alpha 来源判定的 `opaque`、`cutout`、`alphaBlend` 或 `unknown`。混合配置不证明每个像素都透明。未知着色器保留实际字段并报未知。真半透明层仍能看到下方身体，缩体可能造成轮廓塌陷。
- 每个键以精确名称横向对齐。`0` 是读到的权重，`missing` 表示已证实没有该键，未完成读取另列 `unresolved`。差值为至少两个已知权重的最大值减最小值。保留实际移动的骨段与边界，以此选取量测区。不能以未受影响的大腿横截面代替袜口量测。
- 记录 FX 层、状态、Clip、目标相对路径及属性，MA 记录组件和目标。只有同帧观察到的绑定才可标 `observedActive`，有配置但没有运行证据标 `configured`。叠加混合、过渡或多源竞争时列出所有候选并报告无法唯一归因。Edit 模式不宣称当前 Play 写入源。

## 实现范围和离线验收

1. 在 Core Editor 侧抽取现有采样函数并增加一次只读聚合，复用工具注册、协议身份及结果分页。使用临时可释放数据，不改导入器或场景。后端在 Unity 域接收结构化结果，由 `backend/host/register_workflows.py` 注册，内外工具目录均归入现有只读网格组。
2. 隔离 EditMode 构造两层同名权重 100 与 0、一个无该键的残留层、一个无形态键的静态件以及一个已关闭的层。核对零值、缺键、差值和全部活动层。使用不透明含 alpha 贴图、裁剪和真正透明混合三种材质，检查自定义未知着色器不误报。
3. 对只移动踝部的键，检查命中小腿与足部交界，排除大腿。覆盖不可读网格、左右侧、缺骨、部分页、同名不同路径、查询间状态变化及截断。
4. 隔离 Play 验证 FX 过渡、MA 构建前后与同一属性多来源。只读查询前后场景、资产、当前参数和导入设置保持原状。实际视觉效果仍需人工确认。
