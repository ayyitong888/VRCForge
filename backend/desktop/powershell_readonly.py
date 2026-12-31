"""PowerShell AST inspection script and read-only command classification."""

from __future__ import annotations

import re

from agent_command_safety import strip_quotes

# Keep executable and inspected text in separate channels. The parser returns
# command arguments (including nested commands) for the existing path policy.
POWERSHELL_PARSE_SCRIPT = r"""
[Console]::InputEncoding = [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$ErrorActionPreference = 'Stop'
function ReadSyntax($source, $resolvePaths) {
$errors = $null
$ast = [Management.Automation.Language.Parser]::ParseInput($source, [ref]$null, [ref]$errors)
$reservedVars = @(
    'null','true','false','_','psitem','args','input','matches','ofs','pwd','home','host','error',
    'lastexitcode','executioncontext','myinvocation','pscommandpath','psscriptroot','psversiontable',
    'pshome','erroractionpreference','warningpreference','verbosepreference','debugpreference',
    'informationpreference','progresspreference','confirmpreference','whatifpreference'
)
$constants = @{}
$stopOnError = $null
$assignments = @($ast.EndBlock.Statements | Where-Object {
    $_ -is [Management.Automation.Language.AssignmentStatementAst]
})
if ($resolvePaths -or $assignments.Count) {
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
    if (!$indirectWrite) {
        foreach ($stmt in $assignments) {
            if ($stmt.Operator -ne 'Equals' -or
                $stmt.Left -isnot [Management.Automation.Language.VariableExpressionAst] -or
                !$stmt.Left.VariablePath.IsUnqualified -or
                $stmt.Right -isnot [Management.Automation.Language.CommandExpressionAst]) { continue }
            $name = $stmt.Left.VariablePath.UserPath
            $value = $stmt.Right.Expression
            if ($value -isnot [Management.Automation.Language.StringConstantExpressionAst] -or
                $stmt.Right.Redirections.Count) { continue }
            # A leading literal Stop changes error handling only. Never bind it as a path variable.
            if ($stmt -eq $ast.EndBlock.Statements[0] -and $name -ieq 'ErrorActionPreference' -and $value.Value -ieq 'Stop') {
                $stopOnError = $stmt
                continue
            }
            if ($reservedVars -contains $name.ToLowerInvariant() -or
                $value.StringConstantType -ne 'SingleQuoted' -or $value.Value.Contains('$')) { continue }
            $otherWrite = $writes | Where-Object {
                $target = if ($_.Left) { $_.Left } elseif ($_.Variable) { $_.Variable } else { $_.Child }
                $_ -ne $stmt -and $target -and $target.Find({param($node)
                    $node -is [Management.Automation.Language.VariableExpressionAst] -and
                    $node.VariablePath.UserPath.Split(':')[-1] -eq $name
                }, $true)
            }
            if (!$otherWrite) { $constants[$name] = $stmt }
        }
    }
}
function IsBoundConstantVar($e) {
    if ($e -isnot [Management.Automation.Language.VariableExpressionAst] -or $e.Splatted -or !$e.VariablePath.IsUnqualified) {
        return $false
    }
    $binding = $constants[$e.VariablePath.UserPath]
    return [bool]($binding -and $binding.Extent.EndOffset -le $e.Extent.StartOffset)
}
function IsLiteralAutoVar($e) {
    return [bool](
        $e -is [Management.Automation.Language.VariableExpressionAst] -and !$e.Splatted -and
        $e.VariablePath.IsUnqualified -and ($e.VariablePath.UserPath -in @('true','false','null'))
    )
}
function IsErrorNullRedirect($r) {
    return [bool](
        $r -is [Management.Automation.Language.FileRedirectionAst] -and
        $r.FromStream -eq [Management.Automation.Language.RedirectionStream]::Error -and
        !$r.Append -and
        $r.Location -is [Management.Automation.Language.VariableExpressionAst] -and
        !$r.Location.Splatted -and
        $r.Location.VariablePath.IsUnqualified -and
        $r.Location.VariablePath.UserPath -ieq 'null'
    )
}
function IsSafeScalar($e) {
    return [bool](
        $e -is [Management.Automation.Language.ConstantExpressionAst] -or
        (IsBoundConstantVar $e) -or (IsLiteralAutoVar $e)
    )
}
function IsSafeArgValue($e) {
    if (IsSafeScalar $e) { return $true }
    if ($e -is [Management.Automation.Language.ArrayLiteralAst] -and $e.Elements.Count -ge 1) {
        return !($e.Elements | Where-Object { !(IsSafeScalar $_) })
    }
    return $false
}
function ReadScalar($e) {
    if (IsBoundConstantVar $e) {
        return $constants[$e.VariablePath.UserPath].Right.Expression.Value
    }
    if ($e -is [Management.Automation.Language.StringConstantExpressionAst] -and
        !($e.StringConstantType -eq 'SingleQuoted' -and $e.Value.Contains('$'))) { return $e.Value }
    return $e.Extent.Text
}
function IsConstantAssignment($stmt) {
    foreach ($binding in $constants.Values) {
        if ([object]::ReferenceEquals($binding, $stmt)) { return $true }
    }
    return $false
}
$commands = New-Object System.Collections.Generic.List[object]
$expandedCommands = New-Object System.Collections.Generic.List[object]
foreach ($c in $ast.FindAll({param($a)
    $a -is [Management.Automation.Language.CommandAst] -or
    $a -is [Management.Automation.Language.FileRedirectionAst] -or
    ($a -is [Management.Automation.Language.InvokeMemberExpressionAst] -and $a.Static)
}, $true)) {
    if ($c -is [Management.Automation.Language.FileRedirectionAst]) {
        if (IsErrorNullRedirect $c) { continue }
        $row = [string[]]@("", ">", (ReadScalar $c.Location))
        $commands.Add($row)
        $expandedCommands.Add($row)
        continue
    }
    if ($c -is [Management.Automation.Language.InvokeMemberExpressionAst]) {
        $owner = $c.Expression.TypeName.FullName
        if ($owner -notmatch '^(?:System\.)?IO\.(File|Directory)$') { continue }
        $operation = $c.Member.Value
        $arguments = @(foreach ($e in $c.Arguments) { ReadScalar $e })
        if (!$arguments.Count) { continue }
        $row = $null
        if ($operation -in 'WriteAllText', 'WriteAllBytes', 'WriteAllLines', 'AppendAllText', 'AppendAllLines',
                          'Create', 'CreateDirectory', 'OpenWrite', 'SetAttributes', 'SetLastWriteTime') {
            $row = [string[]]@('set-content', $arguments[0])
        } elseif ($operation -eq 'Delete') { $row = [string[]]@('remove-item', $arguments[0]) }
        elseif ($operation -eq 'Move' -and $arguments.Count -ge 2) { $row = [string[]]@('move-item', $arguments[0], $arguments[1]) }
        elseif ($operation -eq 'Copy' -and $arguments.Count -ge 2) { $row = [string[]]@('copy-item', $arguments[0], $arguments[1]) }
        if ($null -ne $row) {
            $commands.Add($row)
            $expandedCommands.Add($row)
        }
        continue
    }
    $rawWords = [string[]]@(foreach ($e in $c.CommandElements) { [string](ReadScalar $e) })
    $words = New-Object System.Collections.Generic.List[string]
    for ($i = 0; $i -lt $c.CommandElements.Count; $i++) {
        $e = $c.CommandElements[$i]
        if ($i -gt 0 -and $e -is [Management.Automation.Language.ArrayLiteralAst]) {
            foreach ($el in $e.Elements) { $words.Add([string](ReadScalar $el)) }
            if ($i -eq 1 -or $rawWords[$i - 1] -in '-Path','-LiteralPath') {
                # Expose the whole target array to the path policy, not a comma-joined string.
                $rawWords[$i] = [string](ReadScalar $e.Elements[0])
                if ($i -eq 1) { $rawWords[$i] = '-Path:' + $rawWords[$i] }
                $rawWords += @(for ($j = 1; $j -lt $e.Elements.Count; $j++) { '-Path:' + (ReadScalar $e.Elements[$j]) })
            }
        } elseif ($i -gt 0 -and $e -is [Management.Automation.Language.CommandParameterAst]) {
            if ($null -eq $e.Argument) {
                $words.Add("-" + $e.ParameterName)
            } elseif ($e.Argument -is [Management.Automation.Language.ArrayLiteralAst]) {
                $words.Add("-" + $e.ParameterName)
                foreach ($el in $e.Argument.Elements) { $words.Add([string](ReadScalar $el)) }
            } else {
                $words.Add("-" + $e.ParameterName + ":" + [string](ReadScalar $e.Argument))
            }
        } else {
            $words.Add([string](ReadScalar $e))
        }
    }
    # Get-Item and Get-ChildItem bind the source path implicitly to a downstream
    # destructive cmdlet. Keep this distinct from piping file contents as data.
    if ($c.Parent -is [Management.Automation.Language.PipelineAst] -and
        $rawWords[0] -in 'Remove-Item','del','erase','rd','ri','rm','rmdir','Move-Item','move','mv','mi','Rename-Item','ren','rename','rni' -and
        $rawWords -notcontains '-Path' -and $rawWords -notcontains '-LiteralPath') {
        $first = $c.Parent.PipelineElements[0]
        if ($first -is [Management.Automation.Language.CommandAst] -and
            $first.GetCommandName() -in 'Get-Item','gi','Get-ChildItem','gci','dir','ls') {
            $source = $first.CommandElements | Select-Object -Skip 1 | Where-Object {
                $_ -isnot [Management.Automation.Language.CommandParameterAst]
            } | Select-Object -First 1
            if ($source) { $rawWords = @($rawWords[0], '-LiteralPath', (ReadScalar $source)) + @($rawWords | Select-Object -Skip 1) }
        }
    }
    $commands.Add($rawWords)
    $expandedCommands.Add($words.ToArray())
}
function LiteralCopyPaths($item) {
    # Only bind built-in Copy-Item after the AST has ruled out expressions.
    foreach ($el in $item.CommandElements) {
        if ($el -is [Management.Automation.Language.StringConstantExpressionAst]) { continue }
        if ($el -isnot [Management.Automation.Language.CommandParameterAst]) { return }
        if ($el.Extent.Text -ieq '-Confirm:$false') { continue }
        if ($el.ParameterName -notin @('Path','LiteralPath','Destination','Recurse','Force','Container',
                                      'PassThru','ErrorAction','Filter','Include','Exclude') -or
            ($null -ne $el.Argument -and $el.Argument -isnot [Management.Automation.Language.StringConstantExpressionAst])) {
            return
        }
    }
    try {
        $binding = [Management.Automation.Language.StaticParameterBinder]::BindCommand($item)
        if ($binding.BindingExceptions.Count) { return }
        $bound = $binding.BoundParameters
        $source = if ($bound.ContainsKey('LiteralPath')) { $bound['LiteralPath'] } else { $bound['Path'] }
        $dest = $bound['Destination']
        if ($source.Value -is [Management.Automation.Language.StringConstantExpressionAst] -and
            $dest.Value -is [Management.Automation.Language.StringConstantExpressionAst]) {
            return @($source.Value.Value, $dest.Value.Value)
        }
    } catch { return }
}
$copyPaths = @{}
$copyIssue = $null
$canBindCopy = !$assignments.Count -or ($assignments.Count -eq 1 -and $stopOnError)
$readPipeline = !$ast.UsingStatements.Count -and !$ast.BeginBlock -and !$ast.ProcessBlock -and !$ast.DynamicParamBlock -and
    !$ast.CleanBlock -and !$ast.ParamBlock -and $ast.EndBlock -and !$ast.EndBlock.Traps.Count -and
    $ast.EndBlock.Statements.Count -ge 1
if ($readPipeline) {
    $elementCount = 0
    foreach ($stmt in $ast.EndBlock.Statements) {
        if ($stmt -eq $stopOnError) { continue }
        if (IsConstantAssignment $stmt) { $copyIssue = $stmt; continue }
        if ($stmt -isnot [Management.Automation.Language.PipelineAst]) {
            $copyIssue = $stmt
            $readPipeline = $false; break
        }
        foreach ($item in $stmt.PipelineElements) {
            if ($item -isnot [Management.Automation.Language.CommandAst] -or
                $item.InvocationOperator -ne [Management.Automation.Language.TokenKind]::Unknown -or
                $item.Extent.Text.IndexOfAny([char[]]@('{', '}')) -ge 0 -or
                ($item.Redirections | Where-Object { !(IsErrorNullRedirect $_) }) -or
                $item.CommandElements.Count -lt 1 -or
                $item.CommandElements[0] -isnot [Management.Automation.Language.StringConstantExpressionAst]) {
                $copyIssue = $item
                $readPipeline = $false; break
            }
            for ($j = 1; $j -lt $item.CommandElements.Count; $j++) {
                $el = $item.CommandElements[$j]
                if (!(IsSafeArgValue $el) -and (
                    $el -isnot [Management.Automation.Language.CommandParameterAst] -or
                    ($null -ne $el.Argument -and !(IsSafeArgValue $el.Argument))
                )) {
                    $copyIssue = $el
                    $readPipeline = $false; break
                }
            }
            if (!$readPipeline) { break }
            if ($item.GetCommandName() -in @('Copy-Item','copy','cp','cpi')) {
                if ($canBindCopy -and !$stmt.Background -and $item -eq $stmt.PipelineElements[0]) {
                    $paths = @(LiteralCopyPaths $item)
                    if ($paths.Count -eq 2) { $copyPaths[[string]$elementCount] = $paths }
                }
                if (!$copyPaths.ContainsKey([string]$elementCount) -and !$copyIssue) { $copyIssue = $item }
            }
            $elementCount++
        }
        if (!$readPipeline) { break }
    }
    if ($elementCount -lt 1 -or $elementCount -ne $commands.Count -or ($stopOnError -and !$copyPaths.Count)) {
        $readPipeline = $false
    }
}
if ($copyIssue) {
    $copyIssue = "{0} at line {1}, column {2}" -f $copyIssue.GetType().Name, $copyIssue.Extent.StartLineNumber, $copyIssue.Extent.StartColumnNumber
}
@{error = ($errors | Select-Object -First 1 -ExpandProperty Message)
  commands = $commands.ToArray()
  expandedCommands = $expandedCommands.ToArray()
  copyPaths = $copyPaths
  copyIssue = $copyIssue
  readPipeline = $readPipeline} | ConvertTo-Json -Depth 5 -Compress
}
while ($null -ne ($line = [Console]::In.ReadLine())) {
    $text = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($line.Substring(1)))
    [Console]::Out.WriteLine((ReadSyntax $text ($line[0] -eq '1')))
    [Console]::Out.Flush()
}
"""

# Built-in PowerShell 5.1 (-NoProfile) aliases for allowlisted read-only cmdlets.
# Only consulted when execution is guaranteed to go through PowerShell, never native .exe.
POWERSHELL_READ_ONLY_ALIASES = {
    "gci": "get-childitem",
    "gc": "get-content",
    "cat": "get-content",
    "gi": "get-item",
    "gl": "get-location",
    "pwd": "get-location",
    "gcm": "get-command",
    "rvpa": "resolve-path",
    "sls": "select-string",
    "select": "select-object",
    "measure": "measure-object",
    "sort": "sort-object",
    "fl": "format-list",
    "ft": "format-table",
    "group": "group-object",
    "where": "where-object",
    "?": "where-object",
}

_BASE_READ_ONLY_COMMANDS = frozenset({
    "get-childitem", "dir", "ls", "get-content", "type", "findstr", "get-item",
    "test-path", "resolve-path", "get-command", "get-filehash", "get-location",
    "select-object", "select-string", "measure-object", "sort-object",
    "format-list", "format-table", "out-string",
})

_POWERSHELL_EXTRA_READ_ONLY_COMMANDS = frozenset({"convertfrom-json", "group-object"})

_PS_VARIABLE_SWITCH_RE = re.compile(
    r"^-(?:(?:out|pipeline|error|warning|information)variable|ov|pv|ev|wv|iv)(?::.*)?$"
)
_PROPERTY_IDENT_RE = re.compile(r"^[a-z_][a-z0-9_]*$")
_LIST_COMPARISON_OPS = frozenset({"-in", "-cin", "-iin", "-notin", "-cnotin", "-inotin"})
_WHERE_COMPARISON_OPS = frozenset({
    "-eq", "-ceq", "-ieq", "-ne", "-cne", "-ine",
    "-gt", "-cgt", "-igt", "-ge", "-cge", "-ige",
    "-lt", "-clt", "-ilt", "-le", "-cle", "-ile",
    "-like", "-clike", "-ilike", "-notlike", "-cnotlike", "-inotlike",
    "-match", "-cmatch", "-imatch", "-notmatch", "-cnotmatch", "-inotmatch",
    "-contains", "-ccontains", "-icontains", "-notcontains", "-cnotcontains", "-inotcontains",
}) | _LIST_COMPARISON_OPS


def _is_simple_where_object(args: list[str]) -> bool:
    """Allow only `Where-Object [-Property] <ident> <op> [[-Value] <const...>]`."""
    if not args or any("{" in arg or "}" in arg for arg in args):
        return False
    index = 0
    if args[index] == "-property":
        index += 1
        if index >= len(args):
            return False
        prop = args[index]
        index += 1
    elif args[index].startswith("-property:"):
        prop = args[index].split(":", 1)[1]
        index += 1
    else:
        prop = args[index]
        index += 1
    if not _PROPERTY_IDENT_RE.fullmatch(prop):
        return False
    if index >= len(args) or args[index] not in _WHERE_COMPARISON_OPS:
        return False
    op = args[index]
    index += 1
    if index >= len(args):
        return False
    if args[index] == "-value":
        index += 1
        values = args[index:]
    elif args[index].startswith("-value:"):
        values = [args[index].split(":", 1)[1], *args[index + 1:]]
    else:
        values = args[index:]
    if not values:
        return False
    if any(value.startswith("-") and op not in _LIST_COMPARISON_OPS and not re.fullmatch(r"-\d+(?:\.\d+)?", value)
           for value in values):
        return False
    return len(values) == 1 if op not in _LIST_COMPARISON_OPS else True


def args_are_read_only(
    words: list[str],
    environment: dict[str, str],
    *,
    powershell_execution: bool = False,
    read_pipeline: bool = False,
) -> bool:
    if not words:
        return False
    command_name, *args = [strip_quotes(word).lower() for word in words]
    if powershell_execution:
        command_name = POWERSHELL_READ_ONLY_ALIASES.get(command_name, command_name)
        if any(_PS_VARIABLE_SWITCH_RE.fullmatch(arg) for arg in args):
            return False
    if command_name in _BASE_READ_ONLY_COMMANDS:
        return True
    if powershell_execution and command_name in _POWERSHELL_EXTRA_READ_ONLY_COMMANDS:
        return not any("{" in arg or "}" in arg for arg in args)
    if powershell_execution and read_pipeline and command_name == "where-object":
        return _is_simple_where_object(args)
    if command_name in {"set-location", "cd", "chdir", "sl"}:
        locations: list[str] = []
        expect_path = False
        for arg in args:
            if arg in {"-path", "-literalpath"}:
                if expect_path:
                    return False
                expect_path = True
            elif arg == "-passthru":
                if expect_path:
                    return False
            elif arg.startswith(("-path:", "-literalpath:")):
                if expect_path:
                    return False
                locations.append(arg.split(":", 1)[1])
            elif arg.startswith("-"):
                return False
            else:
                expect_path = False
                locations.append(arg)
        if expect_path or len(locations) != 1 or not locations[0]:
            return False
        target = locations[0]
        if ":" in target:
            drive = target.split(":", 1)[0]
            if len(drive) != 1 or not drive.isalpha():
                return False
        return True
    if command_name in {"rg", "rg.exe"}:
        if any(key.upper() == "RIPGREP_CONFIG_PATH" for key in environment):
            return False
        for arg in args:
            if arg == "--":
                break
            if (arg in {"--pre", "--pre-glob", "--output", "--search-zip", "--hostname-bin"}
                    or arg.startswith(("--pre=", "--pre-glob=", "--output=", "--search-zip=", "--hostname-bin="))
                    or (arg.startswith("-") and not arg.startswith("--") and "z" in arg[1:])):
                return False
        return True
    if command_name in {"python", "node", "npm", "uv", "git", "git.exe"} and args in (["--version"], ["-v"]):
        return True
    if command_name in {"node", "node.exe"} and len(args) == 2 and args[0] in {"--check", "-c"}:
        return not args[1].startswith("-") and not any(key.upper() == "NODE_OPTIONS" for key in environment)
    if command_name in {"bash", "bash.exe"} and len(args) == 2 and args[0] == "-n":
        return not args[1].startswith("-") and not any(key.upper() in {"BASH_ENV", "ENV"} for key in environment)
    if command_name == "where" and len(args) == 1:
        return bool(re.fullmatch(r"[a-zA-Z0-9_.-]+", args[0] or ""))
    return False
