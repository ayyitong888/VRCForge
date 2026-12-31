# 证据解释

## 来源与成品
[NDMF](https://ndmf.nadena.dev/) 让插件在构建副本上处理头像。场景中的原始组件说明编辑意图，构建日志和生成对象描述处理结果。构建失败时仍在场的旧预览不能代表本次成品。
[MA Parameters](https://modular-avatar.nadena.dev/docs/reference/parameters) 可重命名或局部化参数。相同标签可能指向不同的运行名称，编译前后要区分来源。

## 常见误读
- 菜单控件存在与 FX 实际消费该值是两项事实。Animator 也可能由其他层、驱动或手势写回。
- Renderer 禁用、父节点不可见和材质透明都能导致看不见，定位时对应不同字段。
- 完整路径和实例身份能区分同名物体。查找结果截断或索引缺页时，未命中无法用于排除。
- [SDK Playable Layers](https://creators.vrchat.com/avatars/playable-layers/) 描述各动画层职责。层权重和遮罩会影响运行中的可见结果。
