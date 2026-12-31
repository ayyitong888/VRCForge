---
name: optimizer-report-helper
title: Optimizer Report Helper
description: Explain an avatar optimization plan and PC versus Quest trade-offs. Use for a read-only decision report, outside the scope of applying changes or uploading.
permission-mode: read_only
risk-level: medium
entrypoint-tool: vrcforge_optimization_plan
recommended-tools:
  - vrcforge_optimization_plan
  - vrcforge_list_avatars
  - vrcforge_read_avatar_descriptor
  - vrcforge_scan_materials
  - vrcforge_scan_parameters
  - vrcforge_run_validation_report
support-files:
  - references/guide.md
test-command: python -m pytest tests/test_example_skill_packages.py -q
---

# Optimizer Report Helper

## Interpreting the plan

- The selected avatar and target platform determine which limits and costs matter. Results from another scene or a different build target cannot establish this avatar’s rank.
- Source counts can include disabled alternatives. Build plugins may remove unused data, merge renderers or generate additional components.
- Texture memory, draw calls, triangles and dynamic bones measure different costs. A large count does not by itself identify the performance bottleneck.
- Sharing a material can reduce state changes without reducing triangle count. Mesh merging can alter culling, blend shapes and animation paths.
- A potential saving is an estimate until a matching build or measurement demonstrates it.

## Acceptance criteria

- Summarize the exact avatar, platform, observed counts, reported rank and blockers. Preserve units and any distinction between predicted and measured values.
- Identify the highest-impact findings and explain the evidence for their priority. Show dependencies and features at risk.
- Distinguish PC and Quest results. State which comparisons are unavailable when only one target was measured.
- Explain the recommended order of changes in terms of dependencies and impact. Separate approval-required follow-ups from completed work.
- A report leaves the project untouched. It cannot certify a new rank or visual result for an unapplied plan.

## Further reading

- [Reading performance evidence](references/guide.md) covers common trade-offs, platform scope and the meaning of a plan.
