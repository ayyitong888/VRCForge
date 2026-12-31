# 挂接与显隐

## 挂点
[MA Bone Proxy](https://modular-avatar.nadena.dev/docs/reference/bone-proxy) 在构建时重挂对象。世界位置保持与局部偏移的选择取决于作者的对齐方式。
刚性道具关心的是唯一有效挂点和坐标空间。蒙皮件还涉及 bones、bindposes 与实际非零权重，不能把一个带蒙皮的网格当作刚性子物体。

## 冲突
[MA Object Toggle](https://modular-avatar.nadena.dev/docs/reference/reaction/object-toggle) 有多个生效来源时受层级优先级影响。激活状态传播可能延后一帧，过渡帧不足以判定终态。
[VRCFury Toggle](https://vrcfury.com/components/toggle/) 的 Exclusive Tags 适合互斥组，独立挂件不宜共用该组。原生 FX 可用同一选择参数控制多条显隐曲线。
对控制器已有曲线的路径，AnimationClip 的对象路径、组件类型和属性三者共同决定目标。保留的旧控制器也可能在过渡时写回。
