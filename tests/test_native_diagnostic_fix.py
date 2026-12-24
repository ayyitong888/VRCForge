"""Native callbacks share the existing supervised transaction and honest report boundary."""
from backend.unity import checkpoint_io
from copy import copy
from pathlib import Path
import pytest
from test_component_property_checkpoint_runtime import run
from unity_editor_extension_tools import diagnostic_fix_request

ROOT = Path(__file__).resolve().parents[1]


def test_native_fix_plan_checkpoint_and_preview(monkeypatch, tmp_path):
    from backend.host import composition as server
    handler = server.AGENT_GATEWAY._write_handlers["vrcforge_apply_diagnostic_fix"]
    args = {"projectPath": str(tmp_path), "source": "sdk", "index": 2, "message": " exact original ", "avatarPath": "Avatar"}
    assert handler.requires_approved_execution_context and handler.pre_write_checkpoint_required
    assert handler.approved_execution_plan_builder(args) == [("vrc_apply_diagnostic_fix", diagnostic_fix_request(args))]
    calls = []
    monkeypatch.setattr(checkpoint_io, "prepare_unity_checkpoint_sync", lambda root: calls.append(root) or {"ok": True})
    assert handler.checkpoint_prepare_handler(tmp_path, {**args, "_checkpointTargetTool": handler.name}) == {"ok": True}
    assert calls == [tmp_path]
    assert diagnostic_fix_request(args, preview=True)["message"] == " exact original "
    assert diagnostic_fix_request(args, preview=True)["preview"] is True
    assert "vrcforge_preview_diagnostic_fix" in server.AGENT_GATEWAY._tools


@pytest.mark.parametrize("args", [dict(source="other", index=0, message="x"), dict(source="ndmf",index=True,message="x"), dict(source="sdk",index=0,message="x")])
def test_native_fix_does_not_guess_a_selection(args):
    with pytest.raises(ValueError):
        diagnostic_fix_request({"projectPath":"project", **args})


def test_actual_core_native_dispatch_preview_exception_and_readback(tmp_path):
    sources = [(ROOT / p).read_text(encoding="utf-8") for p in [
        "Assets/VRCForge/Core/MCP/VRCForgeToolResult.cs",
        "Assets/VRCForge/Core/MCP/VRCForgeCommandAttribute.cs",
        "Assets/VRCForge/Editor/NativeDiagnosticFixTool.cs",
    ]]
    sources.append(r'''namespace VRCForge.Core.MCP {
 public class VRCForgeInputAttribute:Attribute {public VRCForgeInputAttribute(string value){} public bool IsRequired{get;set;}}
}
namespace VRCForge.Editor {
 public static class CheckpointPrepareTool {public static void ValidateProject(JObject p){if((string)p["projectPath"]!="project")throw new Exception("wrong project");}}
 public static class NativeNdmfFixActions {public static int Calls;public static Action Resolve(JObject p){if((int)p["index"]!=0)throw new Exception("row changed");return ()=>{Calls++;if((string)p["message"]=="fail")throw new Exception("native partial failure");};}}
 public static class NativeSdkFixActions {public static Action Resolve(JObject p)=>()=>NativeNdmfFixActions.Calls++;}
 public static class VrchatSdkBuilderAlertsTool {public static int Reads;public static object HandleCommand(JObject p){Reads++;return VRCForgeToolResult.Completed("read",new JObject{{"available",true},{"alerts",new JArray()}});}}
 public static class AvatarServices {public static Func<JObject, Action> ResolveFix = NativeSdkFixActions.Resolve; public static Func<JObject, object> ReadAlerts = VrchatSdkBuilderAlertsTool.HandleCommand;}
}
class Probe {
 static void Check(bool value,string text){if(!value)throw new Exception(text);}
 static void Main(){
  var p=new JObject{{"projectPath","project"},{"source","ndmf"},{"index",0},{"message","native issue"},{"preview",true}};
  var r=(VRCForgeToolResult)VRCForge.Editor.NativeDiagnosticFixTool.HandleCommand(p);var data=(JObject)r.Payload;
  Check(r.IsSuccessful && !(bool)data["triggered"] && VRCForge.Editor.NativeNdmfFixActions.Calls==0,"preview never invokes");
  p["preview"]=false;r=(VRCForgeToolResult)VRCForge.Editor.NativeDiagnosticFixTool.HandleCommand(p);data=(JObject)r.Payload;
  Check(r.IsSuccessful && (bool)data["needsRecheck"] && (string)data["reportBoundary"]=="retained_build_report_not_refreshed" && (string)data["resultVerification"]=="pending","NDMF retained report is not fresh validation");
  p["message"]="fail";r=(VRCForgeToolResult)VRCForge.Editor.NativeDiagnosticFixTool.HandleCommand(p);data=(JObject)r.Payload;
  Check(!r.IsSuccessful && (bool)data["mutationStarted"] && (bool)data["checkpointRecoveryRequired"] && VRCForge.Editor.NativeNdmfFixActions.Calls==2,"failure preserves partial mutation facts");
  p["source"]="sdk";p["message"]="sdk issue";r=(VRCForgeToolResult)VRCForge.Editor.NativeDiagnosticFixTool.HandleCommand(p);data=(JObject)r.Payload;
  Check(r.IsSuccessful && VRCForge.Editor.VrchatSdkBuilderAlertsTool.Reads==1 && (bool)data["validationReadSucceeded"],"SDK reads once after native action");
  p["source"]="ndmf";p["index"]=1;r=(VRCForgeToolResult)VRCForge.Editor.NativeDiagnosticFixTool.HandleCommand(p);
  Check(!r.IsSuccessful && VRCForge.Editor.NativeNdmfFixActions.Calls==3,"stale row rejected without mutation");
  Console.WriteLine("PASS native dispatch");
 }
}''')
    lines="\n".join(sources).splitlines()
    program="\n".join(dict.fromkeys(line for line in lines if line.startswith("using ")))+"\n"+"\n".join(line for line in lines if not line.startswith("using "))
    assert "PASS native dispatch" in run(tmp_path,program)


from test_editor_menu_dispatch_lifecycle import dispatch_case, _execute

@pytest.mark.parametrize("lane", ["external", "internal"])
@pytest.mark.parametrize("failed", [False, True])
def test_native_fix_transaction_preserves_checkpoint_and_unverified_outcome(dispatch_case, lane, failed):
    from backend.host import composition as server
    gateway, service, args, receipts, calls, checkpoints = dispatch_case
    name = "vrcforge_apply_diagnostic_fix"
    gateway._write_handlers[name] = copy(server.AGENT_GATEWAY._write_handlers[name])
    receipts[name] = {"ok": not failed, "source": "ndmf", "index": 0, "message": "original",
        "triggered": True, "state": "invocation_exception" if failed else "invoked",
        "resultVerification": "pending", "needsRecheck": True, "mutationStarted": True,
        "mutationMayHaveStarted": True, "checkpointRecoveryRequired": failed}
    if failed:
        receipts[name]["error"] = "Native callback partially changed assets and raised."
    result = _execute(dispatch_case, lane, name, {"projectPath": args["projectPath"], "source": "ndmf", "index": 0, "message": "original"})
    assert result["status"] == ("partial" if failed else "pending")
    assert len(checkpoints) == 1 and calls == [name]
    if failed:
        assert service._ports.checkpoint.active_apply_recoveries()
        assert result["outcome"]["status"] == "partial"
    else:
        assert result["result"]["state"] == "invoked" and result["outcome"]["status"] == "pending"
        assert service._ports.checkpoint.active_apply_recoveries() == []
