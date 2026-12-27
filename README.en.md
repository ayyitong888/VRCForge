<div align="center">

![VRCForge — AI Agent + MCP for VRChat Avatar Editing](docs/assets/vrcforge-atelier-banner.png)

[![Stable](https://img.shields.io/github/v/release/ayyitong888/VRCForge?label=stable&style=flat-square)](https://github.com/ayyitong888/VRCForge/releases/latest)
[![License GPL-3.0-only](https://img.shields.io/badge/license-GPL--3.0--only-64748b?style=flat-square)](LICENSE)
![Platform Windows x64](https://img.shields.io/badge/platform-Windows%20x64-0ea5e9?style=flat-square)
[![GitHub Stars](https://img.shields.io/github/stars/ayyitong888/VRCForge?style=social)](https://github.com/ayyitong888/VRCForge/stargazers)

[简体中文](README.md) · **English** · [日本語](README.ja.md)

**[Website](https://ayyitong888.github.io/VRCForge/en/)**

</div>

# Edit a VRChat avatar with a simple request

If your avatar has a smile slider, just ask the AI to “turn up the smile a little.”<br>
After the edit, VRCForge reads the slider value back from Unity and checks it against the requested value.<br>
If you don’t like the result, choose **Edit → Undo** in the same Unity session to undo the adjustment.

## Which version should I download?

Choose **stable** for everyday avatar edits. Choose the **preview** to edit regular Unity scenes or set up spawn points, seats and interaction scripts in a VRChat world. The v2.0.0-next.1 preview is available now. The stable version of 2.0.0 has not been formally released.

**On Windows x64, download one installer and the Unity plugin from the same row.** Both plugins have the same filename. Update the app and plugin together.

| Version | Desktop app (pick one) | Unity plugin (required) |
| --- | --- | --- |
| [Stable v1.12.2](https://github.com/ayyitong888/VRCForge/releases/tag/v1.12.2) · [Release notes](docs/RELEASE_NOTES_1.12.2.md) | [Offline installer](https://github.com/ayyitong888/VRCForge/releases/download/v1.12.2/VRCForge_Offline_Installer_x64.exe) · [Web installer](https://github.com/ayyitong888/VRCForge/releases/download/v1.12.2/VRCForge_Web_Installer_x64.exe) | [VRCForge.unitypackage](https://github.com/ayyitong888/VRCForge/releases/download/v1.12.2/VRCForge.unitypackage) |
| [Preview v2.0.0-next.1](https://github.com/ayyitong888/VRCForge/releases/tag/v2.0.0-next.1) · [Release notes](docs/RELEASE_NOTES_2.0.0-next.1.md) | [Offline installer](https://github.com/ayyitong888/VRCForge/releases/download/v2.0.0-next.1/VRCForge_Offline_Installer_x64.exe) · [Web installer](https://github.com/ayyitong888/VRCForge/releases/download/v2.0.0-next.1/VRCForge_Web_Installer_x64.exe) | [VRCForge.unitypackage](https://github.com/ayyitong888/VRCForge/releases/download/v2.0.0-next.1/VRCForge.unitypackage) |

The preview works with regular Unity 2022.3 and 6.0 projects without the VRChat SDK. For avatars and worlds, use [VRChat’s required Unity version](https://creators.vrchat.com/sdk/upgrade/current-unity-version/) and install the corresponding SDK in your project.

## First run

1. **Back up your project and install the desktop app.** Run the downloaded `.exe` and follow the prompts.
2. **Import the plugin into Unity.** Open your project, choose `Assets → Import Package → Custom Package…`, open `VRCForge.unitypackage` and select **Import All**. Wait for Unity to finish compiling. Repeat this step for each project you want to connect.
3. **Select the same project in VRCForge.** If it’s missing, click **New Project** and select the folder containing `Assets`, `Packages` and `ProjectSettings`. Keep both apps open, check that Unity is connected and select the avatar you want to edit.

### Choose where to chat

- **Already use an AI client that supports MCP?** Go to **Settings → MCP → Server**, turn on **Connect external Agents**, select your client and click **Install MCP config**. Reload the client. You don’t need to enter another model key in VRCForge. [Connection guide](USER_MANUAL.md#external-agent-connectors)
- **Prefer to chat in VRCForge?** Go to **Settings → Models**, sign in or enter an API key as required by your provider, select a model and test the connection. **The built-in agent is still in testing** while we work on making it faster.

Try asking this first:

> Which sliders control the shape of this avatar’s mouth? List their names and current values without changing anything.

Unity calls these sliders blend shapes. Once you find the right one, tell the AI how to adjust it. Check the expression in Unity to see whether you like the result, even if the value matches.

## How do I undo an edit?

- **For scene edits Unity can fully undo**, such as adjusting a blend shape or hiding an object, use **Edit → Undo**. These edits don’t create a separate backup on disk.
- **For other writes**, such as saving a scene, VRCForge creates a checkpoint first by default. Restoring a checkpoint requires separate confirmation. If you’ve turned off **Settings → Storage → Automatic checkpoints**, create one manually before editing if you want to restore it later. [Undo and checkpoints](docs/RELEASE_NOTES_1.12.1.md)

## For external agents

Use VRCForge’s MCP tools to inspect the scene, read blend shape values and edit the avatar at the user’s request. Route writes through the desktop app so it can check the target project, apply the current permissions and handle backups for the operation. If blocked, read the tool’s status and reason before retrying. If confirmation is required, explain the proposed change to the user and wait for approval before following the tool’s instructions. If the project is wrong, select the correct one. Stop if the user declines. Don’t bypass the app by editing project files directly.

## Guides and development

Save recurring tasks as skills, or import and export `.vsk` skill packages. [Skills guide](USER_MANUAL.md#skill-packages-and-path-to-skill)

[User manual](USER_MANUAL.md) · [Compatibility](docs/COMPATIBILITY_MATRIX.md) · [Regression tests](docs/PRODUCT_REGRESSION_CONTRACT.md) · [Performance](docs/OPTIMIZATION_STRATEGY.md) · [Unity packaging](packaging/README.md)

To start the backend from source, use these commands in the repository root.

```powershell
python -m pip install -r requirements.txt
python dashboard_server.py
```

[Contributing](CONTRIBUTING.md) · [Code of conduct](CODE_OF_CONDUCT.md)

## Privacy and license

When you use a cloud model, your messages and relevant project data may be sent to the provider. Keep secrets and private assets out of chats and public reports.

[Privacy](USER_MANUAL.md#privacy-boundary) · [GPL-3.0-only](LICENSE) · [Dependencies](DEPENDENCIES.md) · [NOTICE](NOTICE) · [Security](SECURITY.md)
