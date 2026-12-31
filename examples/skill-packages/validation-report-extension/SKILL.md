---
name: validation-report-extension
title: Validation Report Extension
description: Explain existing validation findings, release blockers and platform differences. Use for a read-only review, outside the scope of repairs or publication.
permission-mode: read_only
risk-level: medium
entrypoint-tool: vrcforge_run_validation_report
recommended-tools:
  - vrcforge_run_validation_report
  - vrcforge_list_avatars
  - vrcforge_read_avatar_descriptor
  - vrcforge_get_compile_errors
  - vrcforge_get_ndmf_errors
  - vrcforge_read_vrchat_sdk_builder_alerts
support-files:
  - references/guide.md
test-command: python -m pytest tests/test_example_skill_packages.py -q
---

# Validation Report Extension

## What validation can establish

- A report refers to a particular avatar, build target and observed state. A warning from another target can provide context without proving a blocker here.
- Compiler errors, build-plugin errors and SDK findings describe different stages. A failed stage can leave later checks unobserved.
- One root cause may have several downstream messages. Related findings can be grouped while preserving the original identifiers and severity.
- An empty list and a missing report section are distinct results. A truncated report cannot establish the absence of issues.
- Configuration validation cannot prove appearance, animation behavior or delivery to a remote client.

## Acceptance criteria

- Preserve the source findings, affected objects, original severity and available identifiers. Separate added interpretation from the original report.
- Release blockers identify the affected target and cite the finding that prevents a build or submission.
- Cross-platform warnings distinguish observed differences from requirements that were not evaluated.
- Suggested next checks explain which remaining uncertainty each check could resolve. Unsupported sections explicitly say that evidence was unavailable.
- A report-only request leaves the project unchanged. Do not claim a repair, successful upload or runtime acceptance from the report.

## Further reading

- [Evidence and severity](references/guide.md) explains how to group repeated messages and retain their scope.
