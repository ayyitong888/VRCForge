"""Read native PowerShell syntax as data. Never evaluate the inspected text."""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from agent_shell_process_supervisor import build_shell_environment


# Keep executable and inspected text in separate channels. The parser returns
# command arguments (including nested commands) for the existing path policy.
_PARSE = r"""
[Console]::InputEncoding = [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$source = [Console]::In.ReadToEnd()
$errors = $null
$ast = [Management.Automation.Language.Parser]::ParseInput($source, [ref]$null, [ref]$errors)
$commands = @(foreach ($c in $ast.FindAll({param($a)
    $a -is [Management.Automation.Language.CommandAst] -or
    $a -is [Management.Automation.Language.FileRedirectionAst]
}, $true)) {
    if ($c -is [Management.Automation.Language.FileRedirectionAst]) {
        ,@("", ">", $c.Location.Extent.Text)
        continue
    }
    $words = @(foreach ($e in $c.CommandElements) {
        if ($e -is [Management.Automation.Language.StringConstantExpressionAst]) { $e.Value }
        else { $e.Extent.Text }
    })
    ,$words
})
@{error = ($errors | Select-Object -First 1 -ExpandProperty Message)
  commands = $commands} | ConvertTo-Json -Depth 5 -Compress
"""


@dataclass
class PowerShellSyntax:
    commands: list[list[str]]
    error: str


def parse_powershell(executable: str, command: str, cwd: Path) -> PowerShellSyntax:
    completed = subprocess.run(
        [executable, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", _PARSE],
        input=command, capture_output=True, encoding="utf-8", timeout=10, check=True,
        cwd=cwd, env=build_shell_environment(dict(os.environ), {}),
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    document = json.loads(completed.stdout)
    return PowerShellSyntax(document["commands"], document["error"] or "")
