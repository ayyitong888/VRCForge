# 胸部物理与衣物跟随

## 链与碰撞
[VRChat PhysBones](https://creators.vrchat.com/common-components/physbones/) 的 Root Transform 未指定时使用组件所在变换。Ignore Transforms、Endpoint Position 与 Multi-Child Type 会改变有效链。
Collider 的引用、内外碰撞模式、半径和缩放共同影响边界。组件启用只能证明它有机会参与，无法证明目标链与它发生接触。

## 装配证据
[Marshmallow 作者安装说明](https://wataame89.github.io/documents-wataameya/en/marshmallowPB/howtouse/install/) 描述支持的预设和装配条件，具体以所装版本为准。
[MA Merge Armature](https://modular-avatar.nadena.dev/docs/reference/merge-armature) 可以让衣物变形使用身体骨骼。存在独立物理链时，非零权重对应的最终骨骼与约束源比层级近似更能说明跟随关系。
左右分别记录来源、根骨、约束目标和受影响 Renderer，能把衣装权重问题与身体自身的物理差异分开。
