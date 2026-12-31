# 头部装配与接缝证据

## 构建与骨骼
[MA Merge Armature](https://modular-avatar.nadena.dev/docs/reference/merge-armature) 与 [VRCFury Armature Link](https://vrcfury.com/components/armature-link/) 可匹配兼容骨架。重名不保证静息姿势、缩放和 bindpose 相容。网格使用的骨骼取决于非零权重索引，未使用的空槽不等于实际缺骨。
[MA Replace Object](https://modular-avatar.nadena.dev/docs/reference/replace-object) 适合承接单个旧对象的引用，双方子对象会保留。引用闭合还涉及约束、碰撞体、Probe Anchor、Contact 和附属动态链。
局部控制器的路径基准见 [MA Merge Animator](https://modular-avatar.nadena.dev/docs/reference/merge-animator)。[Full Controller](https://vrcfury.com/components/full-controller/) 可以合并已有控制器和菜单，仍需区分局部参数与身体共用参数。

## 口型和眼睛
口型模式决定证据范围。Viseme Blend Shape 对应实际活动网格与形态映射，Jaw Flap Blend Shape 对应单个下颌形态，Jaw Flap Bone 对应下颌骨与姿势。Viseme Parameter Only 依赖动画消费参数。Default 未解析时无法断言映射已生效。
眼球骨骼、眼睑方式、眨眼曲线与视点偏移彼此独立。关闭眼动或面捕来隐藏冲突不能证明原功能兼容。

## 缝隙与色差
后颈下沿的斜下近景可直接呈现底面。转头、低头或其他能改变颈部受力的动作可暴露静态画面看不到的权重问题，机位与动作按实际盲区选择。
能看穿背景提示几何缺口，随姿势变化的裂缝提示骨骼与权重问题。轮廓闭合而色阶断开可能来自法线、Probe Anchor、材质或贴图。项圈遮盖不等于修复接缝。
局部调色需区分脸部主贴图、眼口、泪膜、遮罩和表情层。保留身体与来源贴图，避免一处调整改动共享槽的其他使用者。
