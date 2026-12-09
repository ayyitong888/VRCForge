"""Generic avatar mechanisms and the checks they motivate."""

MECHANISMS = {
    "body_morph_exclusive_group": (
        ("breast", "breasts", "bust", "body morph", "body shape", "互斥键", "胸型", "体型", "胸部", "胸", "バスト", "おっぱい", "胸サイズ", "体型差分"),
        ("fx_blendshape_driver", "occluded_body_verification"),
        "读取素体和启用衣物各自的胸型权重与作者默认动画。对应变体应对齐，按该动画判断哪些键可叠加、哪些互斥；仅凭键同时非零或名称相似不能判异常。",
    ),
    "blendshape_shrink": (
        ("shrink", "squeeze", "hide", "anti clipping", "缩体", "防穿模", "塌缩", "貫通防止", "干渉防止", "縮小"),
        ("multi_wardrobe_isolation", "ma_shape_changer", "aao_mesh_removal"),
        "露出的手臂和腿不能缩没或删面，衣物遮住的部分保留作者缩体。用 clothingRendererPaths 传已核实的衣物，排除饰品，按当前启用衣物在上臂、前臂、大腿、小腿各段各侧的蒙皮权重判断覆盖。构建期永久删面只有每套实际都盖住该段才能保留。",
    ),
    "ma_shape_changer": (
        ("shape changer", "shapechanger", "modular avatar shape changer", "形态变换器", "形态键修改器", "シェイプチェンジャー"),
        ("occluded_body_verification", "blendshape_shrink"),
        "普通 Edit 模式静态权重读不到 MA Shape Changer 的 Set/Delete 效果。用 SetActive(false) 关闭衣服或父物体会解除该驱动，保留激活状态再检查遮挡下的本体。",
    ),
    "aao_mesh_removal": (
        ("aao", "remove mesh by blend shape", "remove mesh by blendshape", "remove mesh in box", "构建期删面", "メッシュ削除"),
        ("occluded_body_verification", "blendshape_shrink"),
        "AAO 的 RemoveMeshByBlendShape 或 RemoveMeshInBox 可在构建期删面。静态网格或权重需要结合组件扫描解释。",
    ),
    "fx_blendshape_driver": (
        ("fx", "fx animator", "animation bindings", "merge animator", "motion time", "motiontime", "动画驱动", "动画曲线", "アニメーション駆動"),
        ("body_morph_exclusive_group", "multi_wardrobe_isolation"),
        "修改 FX 状态或动画前先读头像 FX、目标层及相关 MA Merge Animator 的 Write Defaults 和 matchAvatarWriteDefaults。沿用已确认的原模式，禁止引入混用。WD Off 核对切走后缩体和显隐的显式复位；WD On 核对素体层级默认权重、显隐及切换后读回。FX/MA 曲线可能覆盖静态权重。",
    ),
    "eye_look_and_viseme_protected": (
        ("blink", "eye look", "eyelook", "viseme", "lip sync", "face tracking", "facetracking", "face tuning", "vrcft",
         "眨眼", "视向", "口型", "面捕", "まばたき", "視線", "リップシンク", "フェイストラッキング"),
        ("fx_blendshape_driver",),
        "眨眼、视向、口型和面捕键由表达系统驱动。保留原驱动，检查静态修改或第二条曲线是否与其冲突。",
    ),
    "occluded_body_verification": (
        ("sleeve", "cuff", "apron", "occluded", "clipping", "missing limb", "arm is missing", "arm still",
         "遮挡", "缺肉", "没了", "露底", "穿皮", "不对劲", "仍有问题", "袖", "围裙", "前掛け", "見えない", "めり込み"),
        ("ma_shape_changer", "aao_mesh_removal"),
        "外层衣服轮廓、露出的手指和全身远景无法证明遮挡部位完整。保持驱动激活，在实际求值的网格上用 boneRegion 测被遮挡处，用 focusRegion 拍可见接缝。",
    ),
    "multi_wardrobe_isolation": (
        ("wardrobe", "outfits", "outfit switch", "衣柜", "换装", "多套", "着せ替え", "衣装切り替え"),
        ("ma_shape_changer", "fx_blendshape_driver"),
        "checkpoint 管时间线回退。用户明确要求的局部调整用衣物节点的 MA Shape Changer 做空间隔离；无 MA 时用该套专属 FX Clip，保留素体静态默认权重并往返读回。核心通过后，已有控制调不掉的轻微局部版型穿出只提示；禁止为消点克隆或改原衣网格。",
    ),
}

VERIFY_CHECK_TEMPLATES = {
    "post_write_readback": "[{region}] 写后独立读回：确认该网格的实际形态键与写入一致",
    "sibling_and_driver_check": "核对 [{region}] 同网格键与 FX/MA 驱动：按作者默认动画确认互斥或叠加，读回实际效果",
    "region_closeup_capture": "[{region}] 局部近景复核：确认暴露肢段完整及足部鞋面、参考平面；报告轻微版型穿出和无法判定项",
    "wardrobe_roundtrip_readback": "多衣柜往返隔离核对：切回 Original 与邻套再切回并读回或观察，确认素体无残留全局 Shrink",
}

REGION_ALIASES = {
    "chest": ("chest", "breast", "breasts", "bust", "cleavage", "bra", "胸部", "胸", "乳房", "バスト", "おっぱい"),
    "forearm": ("forearm", "lower arm", "sleeve", "cuff", "前臂", "小臂", "袖", "前腕"),
    "arm": ("arm", "arms", "upper arm", "手臂", "胳膊", "上腕", "腕"),
    "hand": ("hand", "hands", "finger", "fingers", "手部", "手指", "手首"),
    "waist": ("waist", "abdomen", "belly", "腰", "腹部", "ウエスト"),
    "hips": ("hip", "hips", "pelvis", "butt", "臀", "胯", "骨盤", "ヒップ"),
    "thigh": ("thigh", "thighs", "大腿", "太もも"),
    "leg": ("leg", "legs", "calf", "shin", "膝", "小腿", "腿", "脚部", "ふくらはぎ"),
    "foot": ("foot", "feet", "heel", "toe", "脚踝", "脚跟", "脚趾", "足首", "かかと"),
    "back": ("back", "spine", "背部", "脊椎", "背中"),
    "neck": ("neck", "collar", "颈", "领口", "襟"),
    "face": ("face", "head", "blink", "viseme", "eyelook", "眼", "口型", "面捕", "脸", "まばたき", "顔"),
}
