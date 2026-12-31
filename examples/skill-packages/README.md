# Skill package examples

Each agentic package declares its entrypoints and project permissions in `manifest.json`. Its `SKILL.md` describes when it applies, the underlying mechanisms, acceptance criteria and references. Recommended tools aid discovery. The host enforces read-only access and supervised writes.

- `read-only-avatar-audit` explains inventory evidence.
- `validation-report-extension` and `optimizer-report-helper` interpret findings without editing the project.
- `material-preset-pack` includes semantic preset data for selected materials.
- `outfit-naming-helper` covers object and parameter references.
- The transplant and face-tracking examples distinguish configuration from runtime evidence.
- `vrcforge-docs` and `vrcforge-first-run-guide` cover product information and connections.

The package service or desktop Skill Manager can export a source tree. Community packages may declare an optional `derivedFrom` object with `packageId`, `baseVersion` and `mergedVersion` for provenance. This metadata conveys no signer identity or right to replace an official package.

## Skill SDK quick start

The CLI also supports a single-tool starter project.

```powershell
python tools/vrcforge_cli.py skill init .\my-avatar-report `
  --id community.example.my-avatar-report `
  --tool vrcforge_run_validation_report `
  --permission read_project `
  --permission unity_run_validation `
  --permission unity_scan_scene
```

The generator writes `manifest.json`, `SKILL.md`, one workflow JSON, a README,
and a pytest smoke fixture. That workflow file is optional for agentic knowledge packages. The generator refuses a non-empty output directory unless
`--force` is explicit. Forced generation replaces the tree so unrelated files
cannot leak into a later package. After exporting the source through the
desktop Skill Manager or `SkillPackageService`, validate the package lock and
every declared file digest locally:

```powershell
python tools/vrcforge_cli.py --json skill lock-validate .\my-avatar-report.vsk
```

These two commands are local SDK operations. They do not connect to the
VRCForge runtime or apply Unity changes.
