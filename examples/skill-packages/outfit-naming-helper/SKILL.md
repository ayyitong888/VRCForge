---
name: outfit-naming-helper
title: Outfit Naming Helper
description: Rename a specific outfit object or parameter with its references intact. Excludes broad cleanup, asset-file renames and changes without an identified target.
permission-mode: approval_required
risk-level: high
recommended-tools:
  - vrcforge_list_avatars
  - vrcforge_scan_animation_bindings
  - vrcforge_scan_inbound_reference_closure
  - vrcforge_scan_parameters
  - vrcforge_scan_avatar_controls
  - vrcforge_preview_atomic_reference_rename
  - vrcforge_atomic_reference_rename
support-files:
  - references/guide.md
test-command: python -m pytest tests/test_example_skill_packages.py -q
---

# Outfit Naming Helper

## Names, paths and dependencies

- A hierarchy name participates in animation paths. A menu label, an Animator parameter and a scene object may share text while referring to independent things.
- For a suggested label, a short Outfit_ prefix and PascalCase tokens preserve recognizable letters and numbers. Keep a suggested name within 32 characters. A user-specified name takes precedence.
- Repeated child names and shared clips make a text replacement ambiguous. An exact parent, controller and binding identify the affected references.
- Modular Avatar can rename parameters during the build. An authoring name and the resulting runtime name may differ by design.
- An atomic reference rename keeps the selected object or parameter and its supported references together. A plain object rename can leave broken consumers.

## Acceptance criteria

- Identify the project, avatar, target kind, old identity and proposed new name. Explain collisions and unresolved references for this scope.
- A scene path and a parameter with the same spelling stay independent unless both are explicitly included.
- The affected bindings and consumers correspond to the chosen target. The applied operation matches the reviewed target and name.
- The saved object path or parameter and its intended references agree, including affected clips or menu controls. Unrelated names and shared assets are preserved.
- State any consumers outside the supported migration and the resulting uncertainty. A successful rename receipt alone cannot prove runtime appearance.

## Further reading

- [Object and parameter references](references/guide.md) describes which names participate in a reference and where a rename can be ambiguous.
