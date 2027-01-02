<div align="center">

![VRCForge — AI Agent + MCP for VRChat Avatar Editing](docs/assets/vrcforge-atelier-banner.png)

[![稳定版](https://img.shields.io/github/v/release/ayyitong888/VRCForge?label=稳定版&style=flat-square)](https://github.com/ayyitong888/VRCForge/releases/latest)
[![许可证 GPL-3.0-only](https://img.shields.io/badge/许可证-GPL--3.0--only-64748b?style=flat-square)](LICENSE)
![平台 Windows x64](https://img.shields.io/badge/平台-Windows%20x64-0ea5e9?style=flat-square)
[![GitHub Stars](https://img.shields.io/github/stars/ayyitong888/VRCForge?style=social)](https://github.com/ayyitong888/VRCForge/stargazers)

**简体中文** · [English](README.en.md) · [日本語](README.ja.md)

**[官网](https://ayyitong888.github.io/VRCForge/)**

</div>

# VRCForge · 让 AI 在 Unity 里帮你改模

告诉 AI「给这套衣服加个开关」，它就能帮你做表情菜单、设参数、接上控制显隐的动画。<br>
改完后，Agent 会读回修改结果，你还可以让它在 Unity 里切换开关，截图给你看。<br>
改得不满意，可以用 Unity 撤销场景里的调整，也可以从修改前的检查点恢复已备份的资产。

[下载](#下载哪个版本) · [第一次使用](#第一次使用) · [给外部 Agent](#给外部-agent)

## 一句话交代目标，Agent 怎么做完？

> 给衣柜加上这套外套，保留原来的默认装。上次切回去时两套衣服叠在一起了，这次来回切一遍，给我看结果。

你不用先搞清楚哪个菜单控制哪段动画。以这个任务为例，Agent 可以这样做：

1. **先查现状。** 读取衣柜菜单、参数和 FX 动画，找到每个选项控制的衣服。要先看方案，可以用「计划模式」，只检查、不修改。
2. **再动手。** 在执行模式下，按你的权限设置添加衣柜选项，调整动画，让选中的衣服显示、另一套隐藏。需要确认时，先等你同意。
3. **来回试穿。** 如果工程装了 Gesture Manager，可以在播放模式下从默认装切到外套，再切回来。让 Agent 截图对比，检查有没有两套一起显示。
4. **有问题就接着查。** 如果切回来外套还在，Agent 可以顺着参数查到动画状态和具体控制显隐的曲线，调整后再试。没能运行的步骤也可以列出来，让你知道还差哪一步。

## 还有哪些事可以交给它？

| 你想做的事 | Agent 可以怎么帮你 |
| --- | --- |
| 「一进播放模式，捏好的脸就变了」 | 比较编辑和播放时的表情数值，检查哪些动画或 Modular Avatar 组件在控制同一个形态键。 |
| 「给眼镜做个开关，再做一段淡出动画」 | 编辑表情菜单和参数，配置 FX 状态与过渡。材质支持透明效果时，还能给透明度写动画曲线。 |
| 「把这几件衣服换成新贴图」 | 预览要改的材质和贴图槽，批量替换工程里已有的贴图，再逐项读回确认。 |
| 「上传前帮我体检，先别改」 | 查看 VRChat SDK 性能评级和参数占用，列出缺失脚本、失效引用，以及相关菜单和动画。 |
| 「帮我做一个进门就开灯的房间」**（2.0 测试版）** | 编辑场景和 UdonSharp 脚本，挂载交互行为，用 ClientSim 测试本地交互。多人同步要在多个客户端分别验证。 |

## 内置 Agent 怎么处理长任务？

- **分工。** 在「编排模式」下，主 Agent 可以把查参数、查动画等工作分给子 Agent，收回截图和报告后再决定下一步。中途可以补一句「别动原来的菜单」，也可以停止任务。
- **持续跟进。** 用 `/goal` 设定跨多轮对话的目标。后台任务需要你回答或批准时会停下来等你，你也可以暂停或恢复目标。
- **复用经验。** 你可以审核项目记忆，在「能力库」启用衣柜、动画等技能，或用 `.vsk` 技能包导入、导出常用流程。[技能使用说明](USER_MANUAL.md#skill-packages-and-path-to-skill)
- **调用其他工具。** 前台对话能用内置浏览器查插件文档，也能按权限操作桌面。要让内置 Agent 使用其他服务的工具和资料，在「设置 → MCP → 客户端」添加并启用服务。

**内置 Agent 仍在测试中**，处理请求的速度还在优化。已有支持 MCP 的 AI 客户端，也可以直接[连接 VRCForge](#选一种方式和-ai-对话)。

## 下载哪个版本？

日常改模选 **正式版**。想编辑普通 Unity 场景，或给 VRChat World 设置出生点、座椅和交互脚本，选 **测试版**。v2.0.0-next.3 已开放下载，2.0.0 尚未正式发布。

**Windows x64 用户请在同一行下载一个安装包和一个 Unity 插件。** 两版的插件文件名相同，升级时也要一起换。

| 版本 | 桌面应用（二选一） | Unity 插件（必装） |
| --- | --- | --- |
| [正式版 v1.12.2](https://github.com/ayyitong888/VRCForge/releases/tag/v1.12.2) · [更新说明](docs/RELEASE_NOTES_1.12.2.md) | [离线安装包](https://github.com/ayyitong888/VRCForge/releases/download/v1.12.2/VRCForge_Offline_Installer_x64.exe) · [在线安装包](https://github.com/ayyitong888/VRCForge/releases/download/v1.12.2/VRCForge_Web_Installer_x64.exe) | [VRCForge.unitypackage](https://github.com/ayyitong888/VRCForge/releases/download/v1.12.2/VRCForge.unitypackage) |
| [测试版 v2.0.0-next.3](https://github.com/ayyitong888/VRCForge/releases/tag/v2.0.0-next.3) · [更新说明](docs/RELEASE_NOTES_2.0.0-next.3.md) | [离线安装包](https://github.com/ayyitong888/VRCForge/releases/download/v2.0.0-next.3/VRCForge_Offline_Installer_x64.exe) · [在线安装包](https://github.com/ayyitong888/VRCForge/releases/download/v2.0.0-next.3/VRCForge_Web_Installer_x64.exe) | [VRCForge.unitypackage](https://github.com/ayyitong888/VRCForge/releases/download/v2.0.0-next.3/VRCForge.unitypackage) |

测试版支持普通 Unity 2022.3 和 6.0 工程，无需安装 VRChat SDK。做 Avatar 或 World 时，请使用 [VRChat 指定的 Unity 版本](https://creators.vrchat.com/sdk/upgrade/current-unity-version/)，并在工程里安装对应的 SDK。

## 第一次使用

1. **先备份工程，再安装桌面应用。** 运行下载的 `.exe`，按提示安装 VRCForge。
2. **把插件导入 Unity。** 打开工程，选择 `Assets → Import Package → Custom Package…`，打开 `VRCForge.unitypackage`，选择 **Import All**，等 Unity 编译完成。每个要连接的工程都要导入一次。
3. **在 VRCForge 里选中同一个工程。** 列表里找不到时，点「新项目」，选择包含 `Assets`、`Packages` 和 `ProjectSettings` 的文件夹。保持 Unity 和 VRCForge 开着，确认已连接，再选要改的 Avatar。

### 选一种方式和 AI 对话

- **已有支持 MCP 的 AI 客户端**：打开「设置 → MCP → 服务端」，开启「连接外部 Agent」，选择客户端，点「安装 MCP 配置」，再重新加载客户端。无需在 VRCForge 里另填模型密钥。[连接说明](USER_MANUAL.md#external-agent-connectors)
- **直接在 VRCForge 里聊**：打开「设置 → 模型」，按服务商要求配置账号或 API Key，选择模型并测试连接。

第一次可以先问：

> 这个 Avatar 有哪些能调嘴型的滑块？列出名称和当前值，先别改。

这类调表情的滑块在 Unity 里叫 BlendShape。找到合适的滑块后，就可以告诉 AI 要怎么调。数值改对了，表情也未必合心意，记得回到 Unity 看一眼。

## 改完怎么退回？

- **调表情、显示或隐藏物体**等 Unity 能完整撤销的场景操作，直接用 **Edit → Undo**。这类操作不会单独存一份磁盘备份。
- **保存场景等其他写入**默认会先创建检查点。恢复已有检查点需要单独确认。如果关掉了「设置 → 存储 → 自动创建检查点」，想保留退路就先手动创建一个。[撤销与检查点说明](docs/RELEASE_NOTES_1.12.1.md)

### Unity 崩溃后，改好的模型还在吗？

下图中的 D3D11 错误会让 Unity 编辑器关闭，未保存的改动可能丢失。这次实测中，我们用 VRCForge 的归档读取器，仅凭崩溃前的完整检查点和配套数据，在空目录里重建了工程。进入播放模式后，四套衣服都能正常切换，验收通过的脸型、体型和两处腿部修复也都保留了。

![Unity Error 弹窗提示 D3D11 设备被重置或移除，编辑器将关闭](docs/assets/unity-error-d3d11.png)

## 给外部 Agent

用 VRCForge 的 MCP 工具查看场景、读取表情数值，按用户要求改模。写入必须经过 App，让它核对工程、检查权限，并在需要时创建检查点。被拦时，先看工具返回的执行状态和原因。工程选错了就重新选择，需要确认就说清楚要改什么，等用户同意后按提示继续。用户拒绝就停止，不要绕过 App 直接改文件。

## 更多用法与开发文档

[用户手册](USER_MANUAL.md) · [兼容性](docs/COMPATIBILITY_MATRIX.md) · [回归测试](docs/PRODUCT_REGRESSION_CONTRACT.md) · [性能优化](docs/OPTIMIZATION_STRATEGY.md) · [Unity 插件打包](packaging/README.md)

要从源码启动后端，在仓库根目录运行以下命令。

```powershell
python -m pip install -r requirements.txt
python dashboard_server.py
```

[贡献指南](CONTRIBUTING.md) · [行为准则](CODE_OF_CONDUCT.md)

## 隐私与许可证

使用云端模型时，你的消息和任务所需的工程内容可能会发给模型服务商。请勿在聊天或公开反馈中粘贴密钥或私有资产。

[隐私说明](USER_MANUAL.md#privacy-boundary) · [GPL-3.0-only](LICENSE) · [第三方依赖](DEPENDENCIES.md) · [NOTICE](NOTICE) · [安全问题反馈](SECURITY.md)
