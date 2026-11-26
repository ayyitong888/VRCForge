"""Exercise each Core failure envelope with production C# projections."""
from pathlib import Path
import re

import pytest

from test_component_property_checkpoint_runtime import run
from test_curve_fx_authoring_runtime_contract import method


ROOT = Path(__file__).resolve().parents[1]


def test_runtime_probe_covers_the_current_core_failure_factories():
    calls = set()
    for path in (ROOT / "Assets/VRCForge").rglob("*.cs"):
        calls.update(re.findall(r"\bVRCForgeToolResult\.(Failed\w*|RejectedBeforeMutation)\s*\(",
                                path.read_text(encoding="utf-8-sig")))
    assert calls == {"Failed", "FailedWithCode", "FailedWithException", "RejectedBeforeMutation"}


@pytest.mark.parametrize("development", [False, True], ids=["release", "development"])
def test_failure_egresses_report_cause_and_an_action(tmp_path, development):
    contract = (ROOT / "Assets/VRCForge/Core/MCP/VRCForgeToolResult.cs").read_text(encoding="utf-8")
    contract = contract.replace("using System;", "").replace("using Newtonsoft.Json.Linq;", "")
    server = (ROOT / "Assets/VRCForge/Editor/MCP/VRCForgeMcpCoreServer.cs").read_text(encoding="utf-8")
    methods = "\n".join(method(server, name) for name in (
        "private static JObject ToolResult(", "private static JObject ToolError(",
        "private static JObject Error(", "private static JObject AsyncWriteUnknownResponse(",
        "private static JObject AsyncWriteSubmissionResponse(",
        "private static JObject BuildUnhandledMessageResponse(",
    ))
    jobs = (ROOT / "Assets/VRCForge/Editor/EditorStateTools.cs").read_text(encoding="utf-8")
    methods += "\n" + "\n".join(method(jobs, name) for name in (
        "private static JObject PublicMcpWriteSnapshot(", "private static JObject PublicPayload(",
        "private static JToken PublicWriteResult(", "private static void AppendMcpWriteWarnings(",
    ))
    program = r'''
using System;using Newtonsoft.Json;using Newtonsoft.Json.Linq;using VRCForge.Core.MCP;
CONTRACT
class Probe {
 class VRCForgeMcpConnectionSession {}
 class Debug {public static void LogError(string message){}}
 static JObject Result(JToken id,JToken result,bool modern)=>new JObject {["result"]=result};
 METHODS
 static void Check(bool b,string m){if(!b)throw new Exception(m);}
 static void CheckGuidance(JToken j,string key){
  Check(j?["what"]?.Type==JTokenType.String && !string.IsNullOrWhiteSpace((string)j["what"]),key+" lacks what");
  Check(j["why"]?.Type==JTokenType.String && !string.IsNullOrWhiteSpace((string)j["why"]),key+" lacks why");
  var n=j["next"];var a=(string)n?["action"];
  Check(a=="call_tool" && !string.IsNullOrWhiteSpace((string)n["tool"]) && n["arguments"] is JObject
    || a=="follow_instruction" && !string.IsNullOrWhiteSpace((string)n["instruction"]),key+" lacks actionable next");
 }
 static void Main(){
  foreach(var r in new[]{VRCForgeToolResult.Failed("missing asset"),VRCForgeToolResult.FailedWithCode("source_missing","Source is missing."),
   VRCForgeToolResult.RejectedBeforeMutation("field_invalid","Invalid field.","core","preflight"),
   VRCForgeToolResult.FailedWithException("runtime_failed","Handler failed",new Exception("source detail"))})
   CheckGuidance(ToolResult(r,true)["structuredContent"],r.ErrorCode);
  var dispatch=ToolError("unknown_tool","Unknown tool.",true,true);
  CheckGuidance(dispatch["structuredContent"],"dispatch");CheckGuidance(JObject.Parse((string)dispatch["content"][0]["text"]),"text-only dispatch");
  var crash=BuildUnhandledMessageResponse(new JObject{["id"]="probe",["method"]="tools/call"},null,new Exception("Dispatch cause."))["result"];
  Check(JToken.DeepEquals(JObject.Parse((string)crash["content"][0]["text"]),crash["structuredContent"]),"text-only dispatch changed routing facts");
  CheckGuidance(Error(new JValue("id"),-32602,"Invalid argument.")["error"]["data"],"RPC validation");
  var unknown=AsyncWriteUnknownResponse("execution","job");CheckGuidance(unknown,"unknown execution");
  CheckGuidance(AsyncWriteSubmissionResponse(unknown),"cached unknown submission");
  var failedJob=new JObject{["status"]="failed",["error"]=new JObject{["code"]="job_timeout",["message"]="Job timed out."}};
  CheckGuidance(PublicPayload(failedJob),"poll failure");CheckGuidance(PublicMcpWriteSnapshot(failedJob),"write job failure");
  var old=new JObject{["status"]="done",["after"]=new JObject{["isError"]=true,
    ["structuredContent"]=new JObject{["success"]=false,["error"]="Previously recorded error"}}};
  CheckGuidance(PublicMcpWriteSnapshot(old)["result"]["structuredContent"],"saved pre-upgrade failure");
  CheckGuidance(PublicPayload(old)["after"]["structuredContent"],"pre-upgrade job poll");
  old["journal_warnings"]=new JArray("Previous write receipts could not be restored.");
  var withWarning=PublicMcpWriteSnapshot(old)["result"];
  CheckGuidance(withWarning["structuredContent"],"saved failure with journal warning");
  Check((string)withWarning["structuredContent"]["journalWarnings"][0]
    =="Previous write receipts could not be restored.","receipt lost the restoration warning");
  Check(JToken.DeepEquals(JObject.Parse((string)withWarning["content"][0]["text"]),
    withWarning["structuredContent"]),"text receipt lost its warning or failure facts");
  var poll=new JObject{["ok"]=false,["pending"]=false,["status"]="error",["reason"]="unitypackage_completed_readback_failed",
   ["readbackFailurePath"]="Assets/Original.png",["readbackFailureReason"]="Missing imported GUID",["commitState"]="unknown"};
  var envelope=ToolResult(VRCForgeToolResult.Completed("Read job state.",poll),true);
  var j=envelope["structuredContent"];CheckGuidance(j,"terminal poll");CheckGuidance(j["data"],"nested failure");
  Check((string)j["why"]=="Missing imported GUID" && (string)j["next"]["arguments"]["assetPath"]=="Assets/Original.png","specific readback evidence lost");
  var waiting=ToolResult(VRCForgeToolResult.Waiting("Pending",1,new{pending=true}),true)["structuredContent"];
  Check(waiting["what"]==null,"pending work became an error");
  var complete=new JObject{["ok"]=false,["error"]="same source failure",["what"]="what failed",["why"]="why it failed",
    ["next"]=new JObject{["action"]="call_tool",["tool"]="read",["arguments"]=new JObject()}};
  foreach(var key in new[]{"what","why","next","tool","arguments","instruction"}){
    var broken=(JObject)complete.DeepClone();
    if(key=="tool" || key=="arguments")((JObject)broken["next"]).Remove(key);
    else if(key=="instruction")broken["next"]=new JObject{["action"]="follow_instruction"};
    else broken.Remove(key);
#if DEBUG
    bool rejected=false;try{ToolResult(broken,true);}catch(InvalidOperationException){rejected=true;}
    Check(rejected,"development accepted missing "+key);
#else
    var recovered=ToolResult(broken,true)["structuredContent"];CheckGuidance(recovered,"release fallback");
    Check((string)recovered["next"]["tool"]=="vrcforge_list_tool_blocks"
      &&!string.IsNullOrWhiteSpace((string)recovered["next"]["arguments"]["query"]),"release lost error search");
#endif
  }
  Console.WriteLine("checked all Core failure envelopes");
 }
}
'''.replace("CONTRACT", contract).replace("METHODS", methods)
    assert "checked all Core failure envelopes" in run(tmp_path, ("#define DEBUG\n" if development else "") + program)
