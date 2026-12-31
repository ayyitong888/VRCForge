"""Symptom-first reference notes, independent of installed Skills and project facts."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Reference:
    symptom: str
    observation: str
    mechanism: str
    check: str
    example: str

    @property
    def levels(self):
        return self.observation, self.mechanism, self.check, self.example

    @property
    def text(self):
        return self.symptom + "。" + "".join(self.levels)


TOPICS = {
    "body_shapes": Reference(
        "素体体型合适，衣物却鼓起、塌陷或穿模",
        "对照素体和衣物各自的 BlendShape 名称、权重、变形帧与实际轮廓。",
        "同名键在两个网格上的形变方向和幅度可能不同，多个非零值不能证明互斥。",
        "用作者预制体、默认动画和配套体型变体核实组合，再看求值后的网格。",
        "例如胸型对不上时，比较同一姿势下作者默认组合与当前组合的局部位移。",
    ),
    "body_coverage": Reference(
        "长袖不穿模，换短袖却缺了一截手臂",
        "对照左右两侧、上下肢各段的衣物覆盖、缩体键和素体表面。",
        "缩体会把素体收进衣内，饰品的蒙皮可能被算进覆盖，删掉的面也不会随换装重新长出。",
        "用 clothingRendererPaths 限定已核实的衣物，比较切换前后实际求值的顶点与构建后拓扑。",
        "例如腕饰覆盖手腕不能证明整条前臂有衣料遮挡。",
    ),
    "shape_changer": Reference(
        "隐藏衣服后素体恢复，穿上却又局部消失",
        "查看 Modular Avatar Shape Changer 的目标 Renderer、形态键、模式和父级激活状态。",
        "Set 会赋值，Delete 会隐藏受影响的面。停用所在物体或父级会解除影响，可动画的 Delete 不一定减少面数。",
        "保持驱动激活，核对阈值、同键动画和实际求值结果。静态权重不能单独说明最终效果。",
        "例如检查衣下素体时，仅在取景中隐藏衣物 Renderer，保留驱动所在物体。",
    ),
    "mesh_removal": Reference(
        "编辑器里网格完整，构建后却出现固定破洞",
        "核对 Avatar Optimizer 的 Remove Mesh By BlendShape 或 Remove Mesh By Box 作用在哪个网格。",
        "AAO 可在构建时按形态键位移阈值或盒选范围移除多边形，原始网格不能证明这些面仍在。",
        "比较源网格和构建后同一区域的三角面、顶点引用与组件选区。",
        "例如权重已复位但洞仍在时，确认构建结果是否还包含该处三角面。",
    ),
    "fx_animation": Reference(
        "手动调好的显隐或权重一播放就变，切回后也不复位",
        "沿 Avatar FX 和 MA Merge Animator 查目标层、状态、Clip 的绑定路径与属性。",
        "动画曲线可能覆盖静态值。Write Defaults 影响未写入的属性，matchAvatarWriteDefaults 还取决于原控制器的设置是否一致。",
        "对照合并后的状态、默认值、显式复位曲线与切换往返的实际读回。",
        "例如离开状态时，区分下一段动画写入 0、没有绑定和另一层继续写入。",
    ),
    "expression_drivers": Reference(
        "眨眼卡住、视向异常，或说话时口型和面捕互相干扰",
        "查看 Avatar Descriptor 的 Eye Look、眼睑、LipSync 与 Viseme 绑定，以及面捕映射和 FX 曲线。",
        "多个驱动可能写到同一 Renderer 上的同一形态键，一次静态读数无法确认写入者。",
        "按实际绑定对比各输入单独生效、叠加与停止后的读回。",
        "例如闭眼时嘴型也变化，核对眼睑和口型是否实际指向同一个键。",
    ),
    "occlusion": Reference(
        "全身图看似正常，袖口或接缝近看却有缺口",
        "核对遮挡处的局部网格和可见接缝，保留当时的姿势与驱动状态。",
        "外层轮廓不能证明内层完整。面仍在但从特定角度消失时，lilToon 的 Cull Mode、透明遮罩与 Cutoff 也会影响可见性。",
        "用实际骨骼层级路径在 boneRegion 限定求值测量，在 focusRegion 限定取景，对照几何和材质。",
        "例如先核实前臂三角面是否存在，再对照袖口内外侧的近景。",
    ),
    "outfit_scope": Reference(
        "只改了一套衣服，换到另一套也跟着变",
        "检查两套是否共享素体默认值、参数、控制器曲线或同一对象的开关。",
        "共享属性的改变可能影响多套衣物，checkpoint 只提供回退，不能限定作用范围。",
        "核对套装节点上的 MA 反应组件、VRCFury Toggle 动作和互斥组、FX 绑定及切换后的实际结果。",
        "例如从 A 切 B 再回 A，比较同一目标的显隐与权重是否分别恢复。",
    ),
    "static_outfit_animation": Reference(
        "静态换装动画在 1.000s 附近突然回跳到原来的显隐状态",
        "先看 1.000s 的显隐键，再核对完整时间轴、实际片长和作者是否有意过渡。",
        "2019 年的案例中，Animation 窗口用 Add Property 给已有一秒片段添加属性，在 0:00 和 1:00 都写入原值。只改首键，末键仍可能还原显隐。",
        "非零片长的末键取片段终点，零片长只写首键。第 0 帧直接录制新曲线不会自动补这枚末键。不能凭时间推断来源，不自动删键。",
        "例如对比首帧、末键前一帧和末键的同一属性值，分清有意切换和意外回跳。",
    ),
}


def read_avatar_reference(topic):
    """A directory lookup never returns the private contents of another topic."""
    if topic == "index":
        return {"topics": [{"id": key, "title": note.symptom} for key, note in TOPICS.items()]}
    if not isinstance(topic, str) or topic not in TOPICS:
        raise ValueError("Unknown avatar reference. Request reference='index' for topic IDs.")
    note = TOPICS[topic]
    return {"id": topic, "title": note.symptom, "text": note.text}
