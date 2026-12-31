# 菜单、参数与消费者

## 值与容量
[SDK Expressions Menu](https://creators.vrchat.com/avatars/expression-menu-and-controls/) 规定不同控件的值与复位行为。共享 Int 的多个 Toggle 可表示互斥选项，独立 Bool 适合叠加。子菜单关闭会影响它设置的参数。
默认同步开销通常为 Bool 1 位、Int 和 Float 各 8 位。实际开销按所用 SDK 和构建后参数表计算，区分本地参数与 256 位同步预算。Saved 控制跨使用保留，不能证明网络同步。

## 引用关系
[MA Menu Installer](https://modular-avatar.nadena.dev/docs/reference/menu-installer) 影响合并和分页，[MA Parameters](https://modular-avatar.nadena.dev/docs/reference/parameters) 影响重命名、范围和默认值。
移除控件时，参数可能仍被其他菜单、驱动、过渡、Blend Tree 或 Contact 消费。移除参数时，反向依赖中的每个消费者都需要明确去向。归属不明时保留共享资产。
