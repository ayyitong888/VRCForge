---
name: read-only-avatar-audit
title: Read Only Avatar Audit
description: Summarize avatar identity, renderers, parameters and materials without editing Unity. Excludes repairs, package installation and optimization writes.
permission-mode: read_only
risk-level: low
entrypoint-tool: vrcforge_list_avatars
recommended-tools:
  - vrcforge_list_avatars
  - vrcforge_scan_avatar_items
  - vrcforge_read_avatar_descriptor
  - vrcforge_scan_materials
  - vrcforge_scan_parameters
  - vrcforge_optimization_plan
support-files:
  - references/guide.md
test-command: python -m pytest tests/test_skill_packages.py -q
---

# Read Only Avatar Audit

## Reading an avatar inventory

- A scene instance, an authoring Prefab and a build copy can share a name. Findings belong to the particular instance that was observed.
- A renderer may be disabled by its parent or by an animation. Renderer presence does not establish that it was visible.
- Multiple slots can reference the same material. Slot counts, unique materials and shaders answer different questions.
- Expression parameters may be local or synchronized. The number of entries alone cannot establish network budget use.
- Build plugins can merge components or add controls. A source scan does not establish the contents of the final upload.

## Acceptance criteria

- Name the project, scene and avatar when available. Distinguish unavailable identity from a verified empty scene.
- Summarize renderer counts, parameter pressure and shader inventory, with an evidence source and scope for each.
- Separate concrete findings from possible issues. Explain how a missing page, incomplete scan or unavailable build limits the conclusion.
- Give the most useful follow-up checks for the observed risks. Do not report repairs, optimization gains or runtime results without corresponding evidence.
- The audit leaves scene objects, assets, package state and project settings unchanged.

## Further reading

- [Inventory pitfalls](references/guide.md) covers shared material counts and the distinction between source and runtime state.
