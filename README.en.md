<div align="center">

![VRCForge — AI Agent + MCP for VRChat Avatar Editing](docs/assets/vrcforge-atelier-banner.png)

[![Stable](https://img.shields.io/github/v/release/ayyitong888/VRCForge?label=stable&style=flat-square)](https://github.com/ayyitong888/VRCForge/releases/latest)
[![License GPL-3.0-only](https://img.shields.io/badge/license-GPL--3.0--only-64748b?style=flat-square)](LICENSE)
![Platform Windows x64](https://img.shields.io/badge/platform-Windows%20x64-0ea5e9?style=flat-square)
[![GitHub Stars](https://img.shields.io/github/stars/ayyitong888/VRCForge?style=social)](https://github.com/ayyitong888/VRCForge/stargazers)

[简体中文](README.md) · **English** · [日本語](README.ja.md)

**[Website](https://ayyitong888.github.io/VRCForge/en/)**

</div>

# VRCForge · An AI agent for editing VRChat avatars in Unity

Ask the AI to “add a toggle for this outfit” and it can create the menu control, set up the parameter and wire up the animation that shows or hides the outfit.<br>
The agent reads back the changes, and you can ask it to try the toggle in Unity and show you screenshots.<br>
If you don’t like the result, use Unity Undo for reversible scene edits or restore changed assets from a checkpoint created before the edit.

[Download](#which-version-should-i-download) · [First run](#first-run) · [For external agents](#for-external-agents)

## What does the agent do with a request?

> Add this jacket to my wardrobe and keep my default outfit. Last time I switched back, both outfits stayed on. Switch there and back and show me what happens.

You don’t need to know which menu item drives which animation. Here’s how the agent can tackle this request.

1. **Inspect the wardrobe.** Read the menu, parameters and FX animations to see which pieces each option controls. Choose **Plan** for a read-only inspection and a proposed approach.
2. **Make the edit.** In execution mode, the agent follows your permission settings to add the wardrobe option and edit the animations so one outfit appears while the other disappears. It waits for your approval when required.
3. **Try both directions.** With Gesture Manager installed, the agent can enter Play Mode, switch from the default outfit to the jacket and switch back. Ask for screenshots to check whether both outfits appear at once.
4. **Follow up on a failed check.** If the jacket stays visible, the agent can trace the parameter to the animation state and the curve that controls visibility, adjust it and test again. Ask it to list any steps it couldn’t run so you know what remains unchecked.

## What else can you ask it to do?

| Your request | How the agent can help |
| --- | --- |
| “My face changes as soon as I enter Play Mode.” | Compare blend shape values in Edit and Play modes. Find animations or Modular Avatar components that drive the same shape. |
| “Give my glasses a toggle and make them fade out.” | Edit the expression menu and parameters, configure FX states and transitions, and animate opacity if the material supports transparency. |
| “Use these new textures on several outfits.” | Preview the materials and texture slots, assign existing project textures in a batch and read back each assignment. |
| “Check my avatar before upload. Don’t change anything.” | Report the VRChat SDK performance rank, parameter usage, missing scripts and broken references. Trace parameters to menus and animations. |
| “Turn on the lights when I walk into the room.” **(2.0 preview)** | Edit the scene and UdonSharp script, attach the behaviour and test local interactions in ClientSim. Check multiplayer sync separately on multiple clients. |

## How the built-in agent handles longer tasks

- **Divide the work.** In **Orchestrator** mode, the main agent can delegate parameter and animation checks to subagents, then review their screenshots and reports to decide what to do next. Add a constraint like “leave the original menu alone” midway through, or stop the task.
- **Keep a goal across turns.** Use `/goal` to set an ongoing goal. Background runs wait for you when they need an answer or approval. You can pause and resume the goal.
- **Reuse what works.** Review project memories, enable wardrobe or animation skills in **Skills**, or import and export workflows as `.vsk` packages. [Skills guide](USER_MANUAL.md#skill-packages-and-path-to-skill)
- **Use other tools.** In a foreground chat, the agent can look up plugin documentation in the built-in browser and interact with your desktop according to your permissions. Add and enable services under **Settings → MCP → Client** to give it access to their tools and resources.

**The built-in agent is still in testing** while we work on making it faster. You can also [connect your own MCP client](#choose-where-to-chat) to VRCForge.

## Which version should I download?

Choose **stable** for everyday avatar edits. Choose the **preview** to edit regular Unity scenes or set up spawn points, seats and interaction scripts in a VRChat world. The v2.0.0-next.2 preview is available now. The stable version of 2.0.0 has not been formally released.

**On Windows x64, download one installer and the Unity plugin from the same row.** Both plugins have the same filename. Update the app and plugin together.

| Version | Desktop app (pick one) | Unity plugin (required) |
| --- | --- | --- |
| [Stable v1.12.2](https://github.com/ayyitong888/VRCForge/releases/tag/v1.12.2) · [Release notes](docs/RELEASE_NOTES_1.12.2.md) | [Offline installer](https://github.com/ayyitong888/VRCForge/releases/download/v1.12.2/VRCForge_Offline_Installer_x64.exe) · [Web installer](https://github.com/ayyitong888/VRCForge/releases/download/v1.12.2/VRCForge_Web_Installer_x64.exe) | [VRCForge.unitypackage](https://github.com/ayyitong888/VRCForge/releases/download/v1.12.2/VRCForge.unitypackage) |
| [Preview v2.0.0-next.2](https://github.com/ayyitong888/VRCForge/releases/tag/v2.0.0-next.2) · [Release notes](docs/RELEASE_NOTES_2.0.0-next.2.md) | [Offline installer](https://github.com/ayyitong888/VRCForge/releases/download/v2.0.0-next.2/VRCForge_Offline_Installer_x64.exe) · [Web installer](https://github.com/ayyitong888/VRCForge/releases/download/v2.0.0-next.2/VRCForge_Web_Installer_x64.exe) | [VRCForge.unitypackage](https://github.com/ayyitong888/VRCForge/releases/download/v2.0.0-next.2/VRCForge.unitypackage) |

The preview works with regular Unity 2022.3 and 6.0 projects without the VRChat SDK. For avatars and worlds, use [VRChat’s required Unity version](https://creators.vrchat.com/sdk/upgrade/current-unity-version/) and install the corresponding SDK in your project.

## First run

1. **Back up your project and install the desktop app.** Run the downloaded `.exe` and follow the prompts.
2. **Import the plugin into Unity.** Open your project, choose `Assets → Import Package → Custom Package…`, open `VRCForge.unitypackage` and select **Import All**. Wait for Unity to finish compiling. Repeat this step for each project you want to connect.
3. **Select the same project in VRCForge.** If it’s missing, click **New Project** and select the folder containing `Assets`, `Packages` and `ProjectSettings`. Keep both apps open, check that Unity is connected and select the avatar you want to edit.

### Choose where to chat

- **Already use an AI client that supports MCP?** Go to **Settings → MCP → Server**, turn on **Connect external Agents**, select your client and click **Install MCP config**. Reload the client. You don’t need to enter another model key in VRCForge. [Connection guide](USER_MANUAL.md#external-agent-connectors)
- **Prefer to chat in VRCForge?** Go to **Settings → Models**, sign in or enter an API key as required by your provider, select a model and test the connection.

Try asking this first:

> Which sliders control the shape of this avatar’s mouth? List their names and current values without changing anything.

Unity calls these sliders blend shapes. Once you find the right one, tell the AI how to adjust it. Check the expression in Unity to see whether you like the result, even if the value matches.

## How do I undo an edit?

- **For scene edits Unity can fully undo**, such as adjusting a blend shape or hiding an object, use **Edit → Undo**. These edits don’t create a separate backup on disk.
- **For other writes**, such as saving a scene, VRCForge creates a checkpoint first by default. Restoring a checkpoint requires separate confirmation. If you’ve turned off **Settings → Storage → Automatic checkpoints**, create one manually before editing if you want to restore it later. [Undo and checkpoints](docs/RELEASE_NOTES_1.12.1.md)

### What survived a Unity crash?

The D3D11 error below forces the Unity Editor to close, so unsaved changes can be lost. In this test, we used VRCForge’s archive reader to rebuild the project in an empty folder using only a full checkpoint from before the crash and its data files. In Play Mode, we could switch between all four outfits, and the approved face shape, body proportions and both leg fixes were intact.

![Unity Error dialog reporting a D3D11 device reset or removal and warning that the editor will shut down](docs/assets/unity-error-d3d11.png)

## For external agents

Use VRCForge’s MCP tools to inspect the scene, read blend shape values and edit the avatar at the user’s request. Route writes through the desktop app so it can check the target project, apply the current permissions and handle backups for the operation. If blocked, read the tool’s status and reason before retrying. If confirmation is required, explain the proposed change to the user and wait for approval before following the tool’s instructions. If the project is wrong, select the correct one. Stop if the user declines. Don’t bypass the app by editing project files directly.

## Guides and development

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
