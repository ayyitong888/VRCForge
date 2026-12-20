"""Read native PowerShell syntax as data. Never evaluate the inspected text."""

from __future__ import annotations

import json
from typing import Callable
from dataclasses import dataclass
from pathlib import Path

from backend.desktop.powershell_parser import ParserWorker


# Keep executable and inspected text in separate channels. The parser returns
# command arguments (including nested commands) for the existing path policy.
_PARSE = r"""
[Console]::InputEncoding = [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$ErrorActionPreference = 'Stop'
function ReadSyntax($source, $resolvePaths) {
$errors = $null
$ast = [Management.Automation.Language.Parser]::ParseInput($source, [ref]$null, [ref]$errors)
$constants = @{}
if ($resolvePaths) {
    # Resolve only plain, unconditional assignments. Never execute the supplied script.
    $writes = @($ast.FindAll({param($a)
        $a -is [Management.Automation.Language.AssignmentStatementAst] -or
        $a -is [Management.Automation.Language.UnaryExpressionAst] -or
        $a -is [Management.Automation.Language.ForEachStatementAst]
    }, $true))
    # A variable-provider command can change a value without an assignment AST.
    $indirectWrite = $ast.Find({param($node)
        $node -is [Management.Automation.Language.CommandAst] -and
        (!$node.GetCommandName() -or $node.GetCommandName() -match '(^|\\)((Set|New|Clear|Remove)-Variable|sv|set|clv|rv)$' -or
         $node.Extent.Text -match '(?i)variable:|-(Out|Pipeline|Error|Warning|Information)Variable\b')
    }, $true)
    foreach ($stmt in $ast.EndBlock.Statements) {
        if ($indirectWrite -or $stmt -isnot [Management.Automation.Language.AssignmentStatementAst] -or
            $stmt.Operator -ne 'Equals' -or
            $stmt.Left -isnot [Management.Automation.Language.VariableExpressionAst] -or
            !$stmt.Left.VariablePath.IsUnqualified) { continue }
        $value = $stmt.Right.Expression
        if ($value -isnot [Management.Automation.Language.StringConstantExpressionAst] -or
            $value.StringConstantType -ne 'SingleQuoted' -or $value.Value.Contains('$') -or
            $stmt.Right.Redirections.Count) { continue }
        $name = $stmt.Left.VariablePath.UserPath
        $otherWrite = $writes | Where-Object {
            $target = if ($_.Left) { $_.Left } elseif ($_.Variable) { $_.Variable } else { $_.Child }
            $_ -ne $stmt -and $target.Find({param($node)
                $node -is [Management.Automation.Language.VariableExpressionAst] -and
                $node.VariablePath.UserPath.Split(':')[-1] -eq $name
            }, $true)
        }
        if (!$otherWrite) { $constants[$name] = $stmt }
    }
}
function ReadElement($e) {
    if ($e -is [Management.Automation.Language.VariableExpressionAst] -and !$e.Splatted) {
        $binding = $constants[$e.VariablePath.UserPath]
        if ($binding -and $binding.Extent.EndOffset -le $e.Extent.StartOffset) {
            return $binding.Right.Expression.Value
        }
    }
    if ($e -is [Management.Automation.Language.StringConstantExpressionAst] -and
        !($e.StringConstantType -eq 'SingleQuoted' -and $e.Value.Contains('$'))) { $e.Value }
    else { $e.Extent.Text }
}
$commands = @(foreach ($c in $ast.FindAll({param($a)
    $a -is [Management.Automation.Language.CommandAst] -or
    $a -is [Management.Automation.Language.FileRedirectionAst] -or
    ($a -is [Management.Automation.Language.InvokeMemberExpressionAst] -and $a.Static)
}, $true)) {
    if ($c -is [Management.Automation.Language.FileRedirectionAst]) {
        ,@("", ">", (ReadElement $c.Location))
        continue
    }
    if ($c -is [Management.Automation.Language.InvokeMemberExpressionAst]) {
        $owner = $c.Expression.TypeName.FullName
        if ($owner -notmatch '^(?:System\.)?IO\.(File|Directory)$') { continue }
        $operation = $c.Member.Value
        $arguments = @(foreach ($e in $c.Arguments) { ReadElement $e })
        if (!$arguments.Count) { continue }
        if ($operation -in 'WriteAllText', 'WriteAllBytes', 'WriteAllLines', 'AppendAllText', 'AppendAllLines',
                          'Create', 'CreateDirectory', 'OpenWrite', 'SetAttributes', 'SetLastWriteTime') {
            ,@('set-content', $arguments[0])
        } elseif ($operation -eq 'Delete') { ,@('remove-item', $arguments[0]) }
        elseif ($operation -eq 'Move' -and $arguments.Count -ge 2) { ,@('move-item', $arguments[0], $arguments[1]) }
        elseif ($operation -eq 'Copy' -and $arguments.Count -ge 2) { ,@('copy-item', $arguments[0], $arguments[1]) }
        continue
    }
    $words = @(foreach ($e in $c.CommandElements) { ReadElement $e })
    ,$words
})
$readPipeline = !$ast.BeginBlock -and !$ast.ProcessBlock -and !$ast.DynamicParamBlock -and
    !$ast.CleanBlock -and !$ast.ParamBlock -and !$ast.EndBlock.Traps.Count -and
    $ast.EndBlock.Statements.Count -ge 1
if ($readPipeline) {
    $elementCount = 0
    foreach ($stmt in $ast.EndBlock.Statements) {
        if ($stmt -isnot [Management.Automation.Language.PipelineAst]) { $readPipeline = $false; break }
        $elementCount += $stmt.PipelineElements.Count
        foreach ($item in $stmt.PipelineElements) {
            if ($item -isnot [Management.Automation.Language.CommandAst] -or $item.Redirections.Count -or
                $item.InvocationOperator -ne [Management.Automation.Language.TokenKind]::Unknown -or
                $item.Extent.Text.IndexOfAny([char[]]@('{', '}')) -ge 0 -or
                ($item.CommandElements | Where-Object {
                    $_ -isnot [Management.Automation.Language.ConstantExpressionAst] -and
                    ($_ -isnot [Management.Automation.Language.CommandParameterAst] -or
                      ($_.Argument -and $_.Argument -isnot [Management.Automation.Language.ConstantExpressionAst]))
                })) { $readPipeline = $false; break }
        }
        if (!$readPipeline) { break }
    }
    if ($readPipeline -and $elementCount -ne $commands.Count) { $readPipeline = $false }
}
@{error = ($errors | Select-Object -First 1 -ExpandProperty Message)
  commands = $commands
  readPipeline = $readPipeline} | ConvertTo-Json -Depth 5 -Compress
}
while ($null -ne ($line = [Console]::In.ReadLine())) {
    $text = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($line.Substring(1)))
    [Console]::Out.WriteLine((ReadSyntax $text ($line[0] -eq '1')))
    [Console]::Out.Flush()
}
"""


@dataclass
class PowerShellSyntax:
    commands: list[list[str]]
    error: str
    read_pipeline: bool = False


def parse_powershell(executable: str, command: str, cwd: Path, *, resolve_paths: bool,
                     worker: ParserWorker, cancelled: Callable[[], bool]) -> PowerShellSyntax:
    if not cwd.is_dir():
        raise NotADirectoryError(str(cwd))
    document = json.loads(worker.request(executable, _PARSE, command, resolve_paths, cancelled))
    return PowerShellSyntax(document["commands"], document["error"] or "", bool(document["readPipeline"]))
