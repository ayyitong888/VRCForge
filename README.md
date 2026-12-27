<div align="center">

![VRCForge — AI Agent + MCP for VRChat Avatar Editing](docs/assets/vrcforge-atelier-banner.png)

[![稳定版](https://img.shields.io/github/v/release/ayyitong888/VRCForge?label=稳定版&style=flat-square)](https://github.com/ayyitong888/VRCForge/releases/latest)
[![许可证 GPL-3.0-only](https://img.shields.io/badge/许可证-GPL--3.0--only-64748b?style=flat-square)](LICENSE)
![平台 Windows x64](https://img.shields.io/badge/平台-Windows%20x64-0ea5e9?style=flat-square)
[![GitHub Stars](https://img.shields.io/github/stars/ayyitong888/VRCForge?style=social)](https://github.com/ayyitong888/VRCForge/stargazers)

**简体中文** · [English](README.en.md) · [日本語](README.ja.md)

**[官网](https://ayyitong888.github.io/VRCForge/)**

</div>

# 用一句话改 VRChat 模型

对 AI 说一句「让这个角色笑得再明显一点」，它就能帮你调模型自带的笑容滑块。<br>
改完后，VRCForge 会从 Unity 读回滑块数值，检查是否调到了目标值。<br>
效果不满意，在关闭 Unity 前点 **Edit → Undo** 就能撤销这次调整。

## 下载哪个版本？

日常改模选 **正式版**。想编辑普通 Unity 场景，或给 VRChat World 设置出生点、座椅和交互脚本，选 **测试版**。v2.0.0-next.1 已开放下载，2.0.0 尚未正式发布。

**Windows x64 用户请在同一行下载一个安装包和一个 Unity 插件。** 两版的插件文件名相同，升级时也要一起换。

| 版本 | 桌面应用（二选一） | Unity 插件（必装） |
| --- | --- | --- |
| [正式版 v1.12.2](https://github.com/ayyitong888/VRCForge/releases/tag/v1.12.2) · [更新说明](docs/RELEASE_NOTES_1.12.2.md) | [离线安装包](https://github.com/ayyitong888/VRCForge/releases/download/v1.12.2/VRCForge_Offline_Installer_x64.exe) · [在线安装包](https://github.com/ayyitong888/VRCForge/releases/download/v1.12.2/VRCForge_Web_Installer_x64.exe) | [VRCForge.unitypackage](https://github.com/ayyitong888/VRCForge/releases/download/v1.12.2/VRCForge.unitypackage) |
| [测试版 v2.0.0-next.1](https://github.com/ayyitong888/VRCForge/releases/tag/v2.0.0-next.1) · [更新说明](docs/RELEASE_NOTES_2.0.0-next.1.md) | [离线安装包](https://github.com/ayyitong888/VRCForge/releases/download/v2.0.0-next.1/VRCForge_Offline_Installer_x64.exe) · [在线安装包](https://github.com/ayyitong888/VRCForge/releases/download/v2.0.0-next.1/VRCForge_Web_Installer_x64.exe) | [VRCForge.unitypackage](https://github.com/ayyitong888/VRCForge/releases/download/v2.0.0-next.1/VRCForge.unitypackage) |

测试版支持普通 Unity 2022.3 和 6.0 工程，无需安装 VRChat SDK。做 Avatar 或 World 时，请使用 [VRChat 指定的 Unity 版本](https://creators.vrchat.com/sdk/upgrade/current-unity-version/)，并在工程里安装对应的 SDK。

## 第一次使用

1. **先备份工程，再安装桌面应用。** 运行下载的 `.exe`，按提示安装 VRCForge。
2. **把插件导入 Unity。** 打开工程，选择 `Assets → Import Package → Custom Package…`，打开 `VRCForge.unitypackage`，选择 **Import All**，等 Unity 编译完成。每个要连接的工程都要导入一次。
3. **在 VRCForge 里选中同一个工程。** 列表里找不到时，点「新项目」，选择包含 `Assets`、`Packages` 和 `ProjectSettings` 的文件夹。保持 Unity 和 VRCForge 开着，确认已连接，再选要改的 Avatar。

### 选一种方式和 AI 对话

- **已有支持 MCP 的 AI 客户端**：打开「设置 → MCP → 服务端」，开启「连接外部 Agent」，选择客户端，点「安装 MCP 配置」，再重新加载客户端。无需在 VRCForge 里另填模型密钥。[连接说明](USER_MANUAL.md#external-agent-connectors)
- **直接在 VRCForge 里聊**：打开「设置 → 模型」，按服务商要求配置账号或 API Key，选择模型并测试连接。**内置 Agent 仍在测试中**，处理请求的速度还在优化。

第一次可以先问：

> 这个 Avatar 有哪些能调嘴型的滑块？列出名称和当前值，先别改。

这类调表情的滑块在 Unity 里叫 BlendShape。找到合适的滑块后，就可以告诉 AI 要怎么调。数值改对了，表情也未必合心意，记得回到 Unity 看一眼。

## 改完怎么退回？

- **调表情、显示或隐藏物体**等 Unity 能完整撤销的场景操作，直接用 **Edit → Undo**。这类操作不会单独存一份磁盘备份。
- **保存场景等其他写入**默认会先创建检查点。恢复已有检查点需要单独确认。如果关掉了「设置 → 存储 → 自动创建检查点」，想保留退路就先手动创建一个。[撤销与检查点说明](docs/RELEASE_NOTES_1.12.1.md)

## 给外部 Agent

用 VRCForge 的 MCP 工具查看场景、读取表情数值，按用户要求改模。写入必须经过 App，让它核对工程、检查权限，并在需要时创建检查点。被拦时，先看工具返回的执行状态和原因。工程选错了就重新选择，需要确认就说清楚要改什么，等用户同意后按提示继续。用户拒绝就停止，不要绕过 App 直接改文件。

## 更多用法与开发文档

常用步骤可以保存为技能，也可以导入或导出 `.vsk` 技能包。[技能使用说明](USER_MANUAL.md#skill-packages-and-path-to-skill)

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
