---
name: vrcforge-docs
metadata:
  short-description: "VRCForge documentation, setup and verified repair"
title: VRCForge Docs
description: Explain VRCForge features, tools, settings and installed capabilities in the App or an external MCP client. For setup or a connection repair see the first-run guide. Ordinary avatar edits use the relevant domain knowledge.
permission-mode: approval_required
risk-level: medium
workflow-domain: diagnostics
required-resources: []
game-only-acceptance: []
recommended-tools:
  - vrcforge_know_yourself
  - vrcforge_list_installed_skills
  - vrcforge_read_installed_skill
  - vrcforge_doctor_report
  - vrcforge_health
  - vrcforge_unity_status
  - vrcforge_unity_tools
  - vrcforge_project_lifecycle_status
  - vrcforge_core_upgrade_status
  - vrcforge_package_manager_status
  - vrcforge_web_fetch
support-files:
  - references/guide.md
---

# VRCForge Docs

## Product concepts and common confusions

- The desktop App, its internal Agent, external MCP clients and the Unity Core expose different capabilities. A working external client can use its own model independently of the App provider.
- The installed version and the client’s visible tools determine what is available here. A release note about a newer feature cannot establish its local availability.
- A Skill supplies knowledge. Its suggested tools are discovery hints. Effective permissions, approvals and recovery are properties of the host and current session.
- A checkpoint describes a recoverable boundary. It does not establish the final appearance or confirm that a restore occurred.
- A running Editor, a successful Core response and the status shown in the sidebar are separate observations. A projectless chat can still offer installation and project setup.

## Acceptance criteria

- Answer the actual user question in their language. Identify the client, version or selected project when they affect the answer.
- For a capability claim, distinguish the installed tool or setting from a documented option. Cite the relevant product section and call out any version mismatch.
- For a local diagnosis, describe the failing layer and the observed status. Do not infer provider health, compilation or a verified display from an unrelated response.
- Distinguish a request for an explanation, a download and a working connection. A connection claim needs a response from the intended project.

## Further reading

- [Product sources and client boundaries](references/guide.md) links the manual, releases and troubleshooting material.
- The installed `vrcforge-first-run-guide` has separate references for an empty Windows PC, an existing project and Unity user tools.
