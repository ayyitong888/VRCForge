---
name: vrcforge-first-run-guide
title: 连接引导与日常排障
description: Set up VRCForge on Windows, download Unity Hub or a matching Editor, create or connect a project with VCC or ALCOM, diagnose a connection or prepare a Unity user tool. For product explanations see vrcforge-docs. Ordinary avatar editing is outside this guide.
permission-mode: approval_required
risk-level: high
workflow-domain: diagnostics
required-resources: []
game-only-acceptance: []
recommended-tools:
  - vrcforge_know_yourself
  - vrcforge_doctor_report
  - vrcforge_project_lifecycle_status
  - vrcforge_open_unity_project
  - vrcforge_unity_status
  - vrcforge_core_upgrade_status
  - vrcforge_install_unity_core
  - vrcforge_get_compile_errors
  - vrcforge_package_search
  - vrcforge_package_install_plan
  - vrcforge_list_user_unity_tools
  - vrcforge_read_installed_skill
support-files:
  - references/zero-start.md
  - references/repair-guide.md
  - references/user-tool-author-guide.md
---

# 连接引导与日常排障

## Connection mechanisms and pitfalls

- Installation, project registration, Editor launch and the Unity Core handshake establish different facts. A file or a process alone cannot establish a connection.
- Setup can begin in projectless chat. Existing projects identify their Editor in ProjectSettings. A new VRChat project needs a supported global Unity Editor and the appropriate template.
- The international Unity Hub, Editor, VCC or ALCOM may be installed in custom locations. The project’s package manager and locked dependencies matter more than the newest version available.
- Unity Package Manager and VPM resolve different dependencies. Imports, compilation and domain reload can temporarily leave a valid installation unavailable.
- The App provider, an external MCP client’s model and the project connection are independent. A working external client already has its own model.

## Acceptance criteria

- For download-only work, identify the installer, source, saved file and verification result. An installation claim also needs evidence that the intended version is present.
- For a connection, the selected project and its responding Core agree. A new empty project can be connected without an Avatar or a Descriptor.
- For a repair, identify the failing layer and the new result for that issue. Distinguish a pending import, a compiler failure and a successful handshake.
- For a sidebar question, report only the actual notice and visible panel details. For a user tool, distinguish package import, installed files, compilation, catalog visibility and invocation.
- Name any remaining sign-in, license interaction or unresolved dependency and its precise effect on the user’s goal.

## Further reading

- [Starting without a project](references/zero-start.md) covers official downloads, Editor versions and project templates.
- [Connection and repair](references/repair-guide.md) explains project identity, the Core, VPM and provider errors.
- [Unity user tools](references/user-tool-author-guide.md) describes descriptors, package contents and runtime availability.
