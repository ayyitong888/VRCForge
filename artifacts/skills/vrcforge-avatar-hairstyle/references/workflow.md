# 发型挂接和恢复

## 锚点与动态链
[MA Bone Proxy](https://modular-avatar.nadena.dev/docs/reference/bone-proxy) 可在构建时把刚性发件接至头骨。发根与发梢往往分属不同变换，合并重名骨骼可能合并本应独立的模拟。
[PhysBones](https://creators.vrchat.com/common-components/physbones/) 的实际根、排除节点和碰撞引用决定了哪些发束受影响。蒙皮的 bones 与权重可以解释为什么移动外层父节点时发片未跟随。

## 驱动与恢复
[VRCFury Toggle](https://vrcfury.com/components/toggle/) 的互斥标签适合同组主体，叠戴发件通常独立。MA Object Toggle 与原生 FX 同时写一个目标时，构建后的曲线才说明实际归属。
原生 FX 的恢复可能来自显式 OFF 曲线、默认值或其他层。空 Motion 不是缺陷的充分证据。对比目标状态与切回状态的真实对象集、发片和绑定值，能区分残留曲线和重复实例。
