# 预设和生成物

[Marshmallow PB 安装说明](https://wataame89.github.io/documents-wataameya/en/marshmallowPB/howtouse/install/)区分匹配预设与未适配模型。作者 Prefab 可能已经带有设置组件。通用扫描没有列出熟悉的名字，不能证明组件缺失。

[预设资料](https://wataame89.github.io/documents-marshmallowPB/en/addition/)中的路径相对目标 Avatar，左右位置可由镜像关系推导。部分参数在体型端点之间插值。预设初始化或切换可能覆盖手调的 PhysBone 与碰撞体，诊断偏移时需要区分加载前的值和实际生成值。

- 作者组件、序列化的左右骨引用、构建后物理链、运行摆动分别回答不同问题。编辑态没有生成参数并不足以判定丢失。
- 服装和身体的非零权重骨、根变换、碰撞体及忽略链会共同影响结果。重复的预设或同一骨上的两套模拟可能造成抖动。
- [MA Blendshape Sync](https://modular-avatar.nadena.dev/docs/reference/blendshape-sync)适合同一源向多个服装同步匹配键，不支持串接传递。运行期动画同步的可见范围与编辑态预览有差别。
- [VRChat PhysBones](https://creators.vrchat.com/common-components/physbones/)说明端点、碰撞和动画交互。实际碰撞或恢复效果需要对应动作的观测。
