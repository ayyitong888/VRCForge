"""Public avatar reference notes. Only the requesting agent chooses a topic."""

_TOPICS = {
    "body_shapes": (
        "读取体型键事实",
        "读取当前网格上的键名、权重、帧和求值结果。是否可以组合只由作者数据和实际回执证明，名称相似或多个非零值不构成结论。",
    ),
    "body_coverage": (
        "读取覆盖与拓扑事实",
        "覆盖结论只使用指定 Renderer、三角面、骨骼和求值顶点。clothingRendererPaths 只是测量范围；构建后被移除的面必须以构建后网格回执确认。",
    ),
    "shape_changer": (
        "读取组件驱动事实",
        "静态权重不能代替运行时组件求值。记录组件的存在、作用对象、激活状态和实际读回；停用节点会改变被测状态，不能把它当作同一场景的对照。",
    ),
    "mesh_removal": (
        "读取网格拓扑事实",
        "原始网格和构建后网格是两份不同证据。三角面、顶点引用和缺失位置须从目标网格实际读回，不能由组件名字或编辑器预览推断。",
    ),
    "fx_animation": (
        "读取动画属性事实",
        "动画曲线、Write Defaults 和 matchAvatarWriteDefaults 都是需要分开读取的属性。静态权重、层状态和往返读回各自只能证明对应事实。",
    ),
    "expression_drivers": (
        "读取驱动绑定事实",
        "绑定、曲线和运行时驱动可能共同写入同一属性。分别记录绑定目标、当前值和实际回执；一次静态读数不能说明运行时唯一写入者。",
    ),
    "occlusion": (
        "读取局部几何事实",
        "可见轮廓不能代替局部网格读回。boneRegion 用实际骨骼层级路径限定测量，focusRegion 用实际路径限定观察；二者分别回答几何和取景事实。",
    ),
    "outfit_scope": (
        "读取对象作用范围",
        "checkpoint 记录可回退状态，不会自动缩小对象作用范围。用实际 Renderer、组件、曲线和切换后的读回确定影响对象；不要从套装名称推断隔离。",
    ),
}


def read_avatar_reference(topic):
    """The index contains titles only. Text lookup uses an exact ID, never a scene or a user phrase."""
    if topic == "index":
        return {"topics": [{"id": key, "title": title} for key, (title, _) in _TOPICS.items()]}
    if not isinstance(topic, str) or topic not in _TOPICS:
        raise ValueError("Unknown avatar reference. Request reference='index' for topic IDs.")
    title, text = _TOPICS[topic]
    return {"id": topic, "title": title, "text": text}
