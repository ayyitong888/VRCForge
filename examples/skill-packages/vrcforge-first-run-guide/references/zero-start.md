# 从空白 Windows 环境到 Unity 工程

## 已有版本与新项目

完整的 [VRCForge 发行包](https://github.com/ayyitong888/VRCForge/releases) 包含应用依赖。单独复制的可执行文件不能证明安装完整。无工程的聊天仍可查看主机软件与工程模板。
已有 Unity 工程由 Assets、Packages 和 ProjectSettings 等目录标识。ProjectSettings/ProjectVersion.txt 中的 m_EditorVersion 和可用的修订号决定匹配的 Editor。迁移到另一版本是独立选择。
新建 VRChat 工程的版本依据是 [VRChat 支持的 Unity 版本](https://creators.vrchat.com/sdk/upgrade/current-unity-version/)。Avatars 与 Worlds 模板包含的 SDK 不同，普通 Unity 工程不依赖 VCC。

## 软件来源

- [国际版 Unity Hub](https://docs.unity.com/en-us/hub/install-hub-win-mac) 支持 Windows。中文界面不代表地区发行版，团结 Hub 和 Tuanjie Editor 与全球版不能混用。应用可能注册为 MSIX，也可能位于自选目录。
- [全球 Editor 归档](https://unity.com/releases/editor/archive) 提供特定版本和修订号。[Unity CLI](https://docs.unity.com/en-us/unity-cli/reference/editor-project-commands) 与 [Hub 3 CLI](https://docs.unity.com/en-us/hub/use-hub-cli) 的参数不同，实际安装版本的帮助说明最可靠。
- [VCC](https://vcc.docs.vrchat.com/guides/getting-started/) 与 [ALCOM](https://vrc-get.anatawa12.com/alcom/) 均可管理 VRChat 工程。已安装的管理器和已有工程的选择可沿用，指定自定义 Editor 位置时要对应真实的 Unity.exe。
- 文本网页、安装包、安装进程和已安装软件是不同交付物。下载结果的最终来源、文件类型和发布者可帮助排除重定向页面。下载器需要主机文件能力，文档读取工具只返回文本。

## 工程与连接

创建项目需要实际可用的模板和明确的目标位置。应用工程登记记录指向工程根目录，外部客户端也可传递明确的工程路径。临时聊天与选中工程的聊天可能使用不同上下文。
首次启动可能涉及登录、许可证、依赖解析、导入和编译。启动请求只能证明已发出。连接依据是目标工程的 Core 应答，导入和编译异常见 [连接诊断](repair-guide.md)。
