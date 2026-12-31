"""Run the Core parameter classifier against actual menu-role combinations."""

from test_wardrobe_scanner_runtime import ROOT, _method, _run_probe


def test_bit_packing_uses_bindings_and_sync_instead_of_parameter_names(tmp_path):
    source = (ROOT / "Assets/VRCForge/Editor/Avatar/ParameterBitPackingTool.cs").read_text(encoding="utf8")
    methods = "\n".join(_method(source, signature) for signature in (
        "private static ParameterState CaptureParameterState(",
        "private static IReadOnlyDictionary<string, HashSet<string>> CaptureMenuUsage(",
        "private static bool IsPackageCompressibleMenuType(",
        "private sealed class ParameterState", "private sealed class ParameterRow",
        "private sealed class ExcludedParameter",
    ))
    code = r'''
using System;
using System.Collections.Generic;
using System.Linq;
using System.Reflection;
class VRCExpressionParameters {
    public enum ValueType { Bool, Int, Float }
    public class Parameter {
        public string name; public ValueType valueType; public bool networkSynced, saved; public float defaultValue;
    }
    public Parameter[] parameters;
    public int CalcTotalCost() => 0;
}
class VRCExpressionsMenu {
    public class Control {
        public enum ControlType { Toggle, RadialPuppet, TwoAxisPuppet, FourAxisPuppet, Button, SubMenu }
        public ControlType type; public VRCExpressionsMenu subMenu;
        public class Parameter { public string name; }
        public Parameter parameter; public Parameter[] subParameters;
    }
    public List<Control> controls = new List<Control>();
}
class Probe {
    static string Sha256Framed(params object[] parts) => "";
    static string Sha256Utf8(string value) => "";
    static string FloatText(float value) => "";
    static string Frame(object value) => "";
    static void Require(bool ok, string reason) { if (!ok) throw new Exception(reason); }
    static ParameterState Classify(string name, bool sync, bool puppet, bool button, bool number = false) {
        var parameters = new VRCExpressionParameters {parameters = new[] {
            new VRCExpressionParameters.Parameter {name="Hat", networkSynced=true},
            new VRCExpressionParameters.Parameter {name=name,networkSynced=sync,
                valueType=number ? VRCExpressionParameters.ValueType.Int : VRCExpressionParameters.ValueType.Bool}
        }};
        var menu = new VRCExpressionsMenu();
        foreach (var p in parameters.parameters)
            menu.controls.Add(new VRCExpressionsMenu.Control {parameter=new VRCExpressionsMenu.Control.Parameter {name=p.name}});
        var binding = new VRCExpressionsMenu.Control.Parameter {name=name};
        if (puppet) menu.controls.Add(new VRCExpressionsMenu.Control {
            type=VRCExpressionsMenu.Control.ControlType.RadialPuppet, subParameters=new[]{binding}});
        if (button) menu.controls.Add(new VRCExpressionsMenu.Control {
            type=VRCExpressionsMenu.Control.ControlType.Button, parameter=binding});
        return CaptureParameterState(parameters, CaptureMenuUsage(menu));
    }
    public static void Main() {
        foreach(var name in new[] {"ShowCape", "FT_ShowCape", "FT/ShowCape", "FaceTracking/ShowCape", "EyeTracking/ShowCape"}) {
            var state=Classify(name,true,false,false);
            Require(state.SafeCandidateNames.Contains(name) && state.SafeCandidateNames.Contains("Hat") &&
                !state.HasUnsafeCompressibleCandidate, "a name change blocked a toggle");
        }
        Require(!Classify("FT_ShowCape",false,false,false).HasUnsafeCompressibleCandidate, "isolated local parameter");
        Require(Classify("Axis",true,true,false).HasUnsafeCompressibleCandidate, "mixed puppet exposed to compressor");
        Require(Classify("Number",true,false,false,true).HasUnsafeCompressibleCandidate, "synced numeric toggle exposed");
        var isolated=Classify("Mixed",true,false,true);
        Require(!isolated.HasUnsafeCompressibleCandidate && isolated.SafeCandidateNames.SequenceEqual(new[]{"Hat"}),
            "button binding protects its parameter without blocking the unrelated toggle");
    }
'''
    _run_probe(tmp_path, code + methods + "}")
