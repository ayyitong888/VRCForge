# 衣柜的实际驱动

## 目标与控制关系

同名 Avatar 可以共存。工程、场景和 Avatar 的 globalObjectId 能区分当前实例与同名来源。菜单路径、参数和值、控制器层、状态转换、Motion 和最终对象共同说明一个入口的用途。同一个值可以由多个菜单入口共享。

扫描到的候选只说明可能有关。孤立的 Any State、页面缺失、循环子菜单、同步层、Exit 和未解析的 Blend Tree 都会留下未知分支。保留有歧义的目标，不把局部未命中当作不存在。分页结果要能对应同一版本的控制器和片段。

## 非破坏式与原生方案

- [MA 服装适配](https://modular-avatar.nadena.dev/docs/distributing-prefabs/for-outfit-creators)区分已配置预设和仅有兼容骨架的服装。已有 Merge Armature、Blendshape Sync 或 PhysBone 时，重复生成可能让同一网格跟随两次。
- [MA 反应组件](https://modular-avatar.nadena.dev/docs/reference/reaction)受父级激活和 Menu Item 影响。多个 Object Toggle 同时控制一个对象时，层级顺序靠后的活动组件优先。切换有帧延迟，过渡帧与稳定状态需区分。
- [VRCFury Toggle](https://vrcfury.com/components/toggle/) 的 Exclusive Tags 适合互斥组。允许全部关闭和必须保留一套的默认语义不同。单件开关还可能受整套父级控制。
- 原生 FX 中，“写入 1”“写入 0”和“未绑定”含义不同。clipPaths 和 bindingSelectors 可聚焦相关曲线。Write Defaults、其他层与恢复动画决定未绑定时的实际值。局部修复保留正确时间线、共享参数和已有拓扑。
- Prefab 实例覆盖通常足够。只有结构操作确实受限时才考虑对相应实例解包。身份或层级改变会影响骨骼、组件相对路径、动画绑定和入站引用，源 Prefab 仍是独立资产。

## Write Defaults 与退出状态

Avatar FX 的受影响状态、[MA Merge Animator](https://modular-avatar.nadena.dev/docs/reference/merge-animator) 的源控制器、目标层和 matchAvatarWriteDefaults 共同决定合并后的模式。延续已核实的模式，避免给现有层引入混用。

- WD Off 下未写入的值可能延续。受影响属性要有明确的赋值与恢复来源，由负责的状态或层写回。
- WD On 下未绑定的属性可能回到层级默认值。要对照实际层级默认值和切换后读回的属性，区分预期恢复与其他层的覆盖。

## 体型与遮挡

Komado 的部分 Avatar 共用同一系列素体。同系列衣服有时可按作者的兼容说明和缩放资料调整 Scale，再按需要微调形态键或局部配件。不同系列或其他作者的衣服各看自身适配说明，不能沿用固定倍率。

默认穿搭和体型基线以试调前有效状态为准，不能把上一套留下的 Shrink 值当作通用基线。用户指定全局体型变化时才改变全局值。已有合身键可做可恢复试调，衣服专属曲线或 Shape Changer 能隔离单套差异。身体与服装同名键不一定同向，同一键同时被动画和 Shape Changer 驱动会互相覆盖。

肩腋、袖口、腰臀、腿根、袜口与鞋面可能只在侧面或动作中暴露问题。上臂、前臂、大腿和小腿的遮挡要看启用衣物、对应区域的蒙皮权重与实际覆盖面。饰品经过或存在权重都不足以证明覆盖。完全遮住的部位可以保留作者缩体，露肤区要看得见完整表面。

胸部贴合涉及素体、启用衣物和多个形态键。作者默认动画提供候选绑定，多个键能否共存取决于求值后的实际几何与可见结果。永久删面只有在所有可达穿搭（包括原装）均遮住相应表面时才有技术依据。

局部近景和斜角可以区分真实穿插与遮挡。临时隐藏 Renderer 所见只解释遮挡关系，最终外观以恢复后的衣物组合为准。脸、表情、口型和面捕驱动通常与换装无关，即使共用网格也需保留。

NDMF 生成的层与源动画可能不同。生成物需要与最新配置对应。切换前后同位置对照可分辨原装内搭外露、布料穿插、悬空和身体缩塌。校验结果只覆盖实际状态和部位。

## 集中观测、编辑态预览与遮挡诊断

- Gesture Manager 已绑定目标 Avatar 时，`vrcforge_start_runtime_observation` 可在一次 Play 中观察多个状态。独立设置用 `stateBatch.states`，累积切换可用 `stateBatch` 配合顶层 `parameterSteps` 指定各次变化的时间、参数名和值。`vrcforge_get_runtime_observation` 返回采样结果。触发时的过渡画面不能证明稳定效果，临时参数是否恢复以读回为准。
- 编辑态试穿可用 `vrcforge_toggle_scene_object` 的 `items` 批量切换对象。`editModePreview=true` 标记需在保存前恢复的预览，`saveAssets=false` 不保存改动。预览仍会改变场景中的对象激活状态，无法单独证明真实菜单和动画的切换结果。
- 只想看清被衣物挡住的素体时，`vrcforge_capture_multi_screenshot` 的 `hideRendererPaths` 可在拍摄期间临时隐藏指定 Renderer，保留 GameObject 和 MA Shape Changer 的作用。停用整件衣物会改变驱动条件。无遮挡诊断图与恢复显示后的穿搭效果应分别判断。
