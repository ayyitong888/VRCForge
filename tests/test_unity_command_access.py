"""Require an explicit effect on every Core command, including future commands."""
import json
from pathlib import Path

from test_component_property_batch_runtime import toolchain
from test_component_property_checkpoint_runtime import run


def test_all_core_commands_declare_access_and_undeclared_commands_require_approval(tmp_path):
    assets = Path(__file__).resolve().parents[1] / "Assets/VRCForge"
    attribute = (assets / "Core/MCP/VRCForgeCommandAttribute.cs").read_text(encoding="utf-8-sig")
    program = r'''
using System;
using System.IO;
using System.Linq;
using Microsoft.CodeAnalysis.CSharp;
using Microsoft.CodeAnalysis.CSharp.Syntax;
using VRCForge.Core.MCP;

ATTRIBUTE

class Probe {
    static void Main() {
        if (new VRCForgeCommandAttribute("undeclared").Access != VRCForgeCommandAccess.RequiresApproval)
            throw new Exception("Undeclared Core commands must require write approval.");
        var options = new CSharpParseOptions(LanguageVersion.CSharp9, preprocessorSymbols:
            new[] { "UNITY_EDITOR", "UNITY_2022_3_OR_NEWER", "VRC_SDK_VRCSDK3" });
        var count = 0;
        var missing = new System.Collections.Generic.List<string>();
        foreach (var file in Directory.EnumerateFiles(ASSETS, "*.cs", SearchOption.AllDirectories)) {
            var root = CSharpSyntaxTree.ParseText(File.ReadAllText(file), options).GetRoot();
            foreach (var attr in root.DescendantNodes().OfType<AttributeSyntax>()) {
                var name = attr.Name.GetLastToken().ValueText;
                if (name != "VRCForgeCommand" && name != "VRCForgeCommandAttribute") continue;
                count++;
                if (attr.ArgumentList?.Arguments.Any(arg => arg.NameEquals?.Name.Identifier.ValueText == "Access") != true)
                    missing.Add(file + ": " + attr.ArgumentList?.Arguments.FirstOrDefault());
            }
        }
        if (count == 0 || missing.Count > 0)
            throw new Exception("Missing explicit Core command Access: " + string.Join(", ", missing));
        Console.WriteLine("All " + count + " Core commands declare access.");
    }
}
'''.replace("ATTRIBUTE", attribute.replace("using System;", "")).replace("ASSETS", json.dumps(str(assets)))
    _, compiler, _, _ = toolchain()
    roslyn = (compiler.parent / "Microsoft.CodeAnalysis.dll", compiler.parent / "Microsoft.CodeAnalysis.CSharp.dll")
    assert "Core commands declare access." in run(tmp_path, program, roslyn)
