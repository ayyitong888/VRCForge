"""Public avatar reference notes. Only the requesting agent chooses a topic."""

_TOPICS = {
    "body_shapes": (
        "素体和衣物的体型变体",
        "同一件衣物和素体可能各有独立的胸型或体型键。作者提供的默认动画、预制体和配套变体能说明"
        "哪些键可以叠加。多个非零权重或相似名称本身不能证明冲突。",
    ),
    "body_coverage": (
        "衣物覆盖与缩体",
        "缩体键可以让衣物下方的素体收进衣内。左右肢体和上下段的覆盖可能不同，饰品的蒙皮也会影响"
        "覆盖统计。clothingRendererPaths 用于指定参与测量的衣物。构建时删掉的面在切换衣服后不会重新出现。",
    ),
    "shape_changer": (
        "Modular Avatar Shape Changer",
        "Edit 模式的静态权重不能单独体现 Shape Changer 的 Set 或 Delete 效果。停用衣服或父物体"
        "可能同时停用该驱动，因而隐藏衣物前后的素体未必处于相同状态。",
    ),
    "mesh_removal": (
        "AAO 构建期删面",
        "RemoveMeshByBlendShape 和 RemoveMeshInBox 可以在构建时移除三角面。"
        "编辑器中能看到的原始网格不能证明构建结果仍有这些面。组件的作用范围和构建后网格是不同的证据。",
    ),
    "fx_animation": (
        "FX 与动画覆盖",
        "FX Clip 和 MA Merge Animator 的动画曲线可能覆盖静态权重或显隐。Write Defaults 会影响"
        "切出状态时未写入的属性，合并行为还受 matchAvatarWriteDefaults 影响。"
        "WD Off 下的显式复位、WD On 下的层级默认值和实际往返读回分别提供不同证据。",
    ),
    "expression_drivers": (
        "眨眼、视向、口型与面捕",
        "眨眼、视向、口型和面捕可能共享同一网格的键。Avatar Descriptor 的绑定、面捕驱动和"
        "其他动画曲线可能同时影响最终值。一次静态读数无法说明运行时由谁写入。",
    ),
    "occlusion": (
        "遮挡和局部观察",
        "外层轮廓和露出的手指无法证明被遮挡的肢体完整。驱动保持激活时，boneRegion 填实际骨骼层级路径，用于测量"
        "求值后的局部网格，focusRegion 填实际骨骼路径，用于拍摄可见接缝。两者能回答的问题不同。",
    ),
    "outfit_scope": (
        "多套衣服的作用范围",
        "checkpoint 可以回退到先前状态，不能限制修改对其他套装的影响。素体默认值通常作用于多套衣服。"
        "衣物节点上的 Shape Changer 或套装专属 FX Clip 可以限定局部变化，切换后是否复位取决于实际绑定。",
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
