from pathlib import Path

from jsonschema import Draft202012Validator

from backend.common.values import McpResult
from backend.unity import scene
from test_curve_fx_authoring_runtime_contract import method
from test_fx_authoritative_state_preview import compile_probe
from unity_tool_schema_projection import canonical_unity_read_tool_input_schema


def test_component_help_requires_a_public_opt_in(monkeypatch, tmp_path):
    schema = canonical_unity_read_tool_input_schema("vrcforge_get_gameobject")
    args = {"projectPath": str(tmp_path), "gameObjectPath": "任意"}
    calls = []

    def read(settings, command, request, **options):
        calls.append(request)
        return McpResult(exit_code=0, stdout="", stderr="", payload={"data": {"name": "任意"}})

    monkeypatch.setattr(scene, "load_dashboard_settings", lambda _: object(), raising=False)
    monkeypatch.setattr(scene, "invoke_unity_mcp", read)
    for extra in ({}, {"includeComponentHelp": False}, {"includeComponentHelp": True}):
        Draft202012Validator(schema).validate({**args, **extra})
        scene.get_gameobject_sync({**args, **extra})
    assert calls[0] == calls[1] and "includeComponentHelp" not in calls[0]
    assert calls[2] == {**calls[0], "includeComponentHelp": True}


def test_help_uses_instance_url_without_disclosing_local_paths(tmp_path):
    source = (Path(__file__).parents[1] / "Assets/VRCForge/Editor/Generic/UnityGameObjectCrud.cs").read_text("utf8")
    program = r'''
using System;
using Newtonsoft.Json.Linq;
class HelpURLAttribute : Attribute {}
class Component { public string url; }
[HelpURL] class Authored : Component {}
static class Help {
    public static string GetHelpURLForObject(Component c) => c.url ?? throw new Exception("private path");
}
class Probe {
    static void Check(Component c, string url, string kind, bool visible) {
        c.url = url;
        var result = ComponentHelp(c);
        if ((string)result["kind"] != kind || (string)result["url"] != (visible ? url : null)
            || result.ToString().Contains("private")) throw new Exception(result.ToString());
        Console.WriteLine("PASS " + kind);
    }
    static void Main() {
        var authored = new Authored();
        Check(authored, "https://example.org/ScriptReference/MonoBehaviour.html", "author", true);
        Check(authored, "http://example.org/help#item", "author", true);
        Check(new Component(), "https://docs-redirects.unity.com/script-Unknown?version=2022.3", "unity", true);
        Check(new Component(), "https://docs-redirects.unity.com/ScriptReference/MonoBehaviour.html", "generic", true);
        Check(authored, "file:///C:/private/test.html", "none", false);
        Check(authored, "https://docs-redirects.unity.com/C:/private/test.html?version=2022.3", "none", false);
        Check(authored, "https://docs-redirects.unity.com/C%3A%2Fprivate/test.html", "none", false);
        Check(authored, "https://docs-redirects.unity.com//private/test.html", "none", false);
        Check(authored, "javascript:private", "none", false);
        Check(authored, "", "none", false);
        Check(authored, null, "unavailable", false);
    }
''' + method(source, "private static JObject ComponentHelp") + "}"
    compile_probe(tmp_path, program, 11)
