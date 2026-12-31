---
name: material-preset-pack
title: Material Preset Pack
description: Apply a selected toon material preset to identified avatar slots. Skip this guide for a read-only inventory, texture repaint or unrelated shader conversion.
permission-mode: approval_required
risk-level: high
recommended-tools:
  - vrcforge_list_avatars
  - vrcforge_scan_materials
  - vrcforge_inspect_material_properties
  - vrcforge_plan_shader_tuning
  - vrcforge_preview_shader_apply
  - vrcforge_apply_shader_tuning
support-files:
  - presets/material-presets.json
  - references/guide.md
test-command: python -m pytest tests/test_example_skill_packages.py -q
---

# Material Preset Pack

## Material behavior and common mistakes

- A preset describes an artistic intention. Its semantic fields need a matching property, type and range on the active shader.
- An avatar can use a single material asset in several slots, including slots on another outfit. A copied material with an explicit slot assignment can keep a local change independent.
- Material variants and animated properties may override an apparent default. A value shown on a source asset does not establish the final rendered value.
- Smoothness and roughness move in opposite directions. Specular strength also depends on the shader and lighting.
- A conservative preset name carries no guarantee about a target platform's shader support or performance rating.

## Acceptance criteria

- Identify the selected preset, avatar, current inventory, material identities and affected slots. Preserve unrelated assets and user choices.
- Each proposed change maps to a supported property. List any unsupported field and how it affects the requested result.
- Distinguish a proposed change from an applied one. For an edit, the saved targets must show the selected values and no unintended changes to shared users.
- A visual claim needs comparable views under relevant lighting. State which platform, lighting and animated states remain untested.

## Further reading

- [Bundled values](presets/material-presets.json) identifies each preset and its semantic values.
- [Shader properties and shared slots](references/guide.md) explains how to interpret mappings and visual differences.
