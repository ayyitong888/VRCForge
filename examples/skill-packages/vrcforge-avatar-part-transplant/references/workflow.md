# 部件与骨架的对应关系

## 刚性与独立链
[MA Bone Proxy](https://modular-avatar.nadena.dev/docs/reference/bone-proxy) 的保持世界姿态适合已手调位置的对象，保留局部坐标则适合作者按挂点制作的偏移。头部与髋部是耳尾的常见挂点，实际取决于模型和用户要求。
[PhysBones](https://creators.vrchat.com/common-components/physbones/) 的排除项和末端配置决定有效链。外层缩放与链内重复缩放可能放大摆幅，盲目把局部摇摆骨合并到身体骨架会破坏独立运动。

## 加权网格
[MA Setup Outfit 和 Merge Armature](https://modular-avatar.nadena.dev/docs/distributing-prefabs/for-outfit-creators) 适用于为目标骨架制作的网格。[VRCFury Armature Link](https://vrcfury.com/components/armature-link/) 也能合并兼容部件。
SkinnedMeshRenderer 的 bones 与 bindposes 按索引对应。实际使用的非零权重索引、混合区和根骨决定变形，单独统计空槽无法判定是否缺失必要引用。
异体服装可能需要作者适配版、匹配的转换配置或在建模软件中重做权重。仅有对象移动成功或包围盒接近无法证明贴合。

## 观察
根部近景适合判断开缝，能带动挂点或关节的动作适合判断脱离。把碰撞造成的短暂偏移与绑定持续拉伸区分开，判断依据是相同对象在运动和恢复中的实际表现。
