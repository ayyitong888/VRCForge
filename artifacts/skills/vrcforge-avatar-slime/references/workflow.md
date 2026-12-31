# 材质变体与动画归属

同名材质可由多个 Renderer 和场景实例引用。独立工作材质的作用域取决于实际槽位以及运行时替换该槽的 Object Reference 曲线。原材质仍被正常端点使用时，两种外观可以独立维护。

[lilToon 基本设置](https://lilxyzw.github.io/lilToon/ja_JP/base/base.html) 决定绘制方式，单改颜色 alpha 不会使不透明模式自动支持透视。[主色](https://lilxyzw.github.io/lilToon/ja_JP/color/maincolor.html) 还受到贴图、叠色和遮罩影响。
[MA Merge Animator](https://modular-avatar.nadena.dev/docs/reference/merge-animator) 可让局部控制器参与最终 FX。动画路径基准必须与成品对象对应，尤其要区分相对路径与头像根路径。
材质引用曲线是离散切换。连续效果可在兼容的材质属性间插值，或由着色器提供混合参数，具体取决于该版本支持的功能。
