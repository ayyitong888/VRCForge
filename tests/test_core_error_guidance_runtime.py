"""Exercise each Core failure envelope with production C# projections."""
from pathlib import Path
import re

import pytest

from test_component_property_checkpoint_runtime import run
from test_curve_fx_authoring_runtime_contract import method


ROOT = Path(__file__).resolve().parents[1]


def test_core_failure_keeps_exception_and_mutation_facts_without_inventing_a_route(tmp_path):
    contract = (ROOT / "Assets/VRCForge/Core/MCP/VRCForgeToolResult.cs").read_text(encoding="utf-8")
    program = contract + r'''
class FactProbe {
  static void Main() {
    var failure = VRCForge.Core.MCP.VRCForgeToolResult.FailedWithException(
      "handler_failed", "Exact handler error", new InvalidOperationException("Exact exception"),
      new JObject {["mutationStarted"] = false, ["committed"] = false}).ToStructuredContent();
    var data = failure["data"];
    if ((string)failure["code"] != "handler_failed" || (string)failure["error"] != "Exact handler error"
        || (string)data["diagnostics"]["handlerException"]["innerChain"][0]["message"] != "Exact exception"
        || (bool)data["mutationStarted"] || (bool)data["committed"] || failure["next"] != null)
      throw new Exception("Original Core failure facts changed or an unrequested route was added.");
    Console.WriteLine("Core failure facts preserved");
  }
}
'''
    assert "Core failure facts preserved" in run(tmp_path, program)


def test_runtime_probe_covers_the_current_core_failure_factories():
    calls = set()
    for path in (ROOT / "Assets/VRCForge").rglob("*.cs"):
        calls.update(re.findall(r"\bVRCForgeToolResult\.(Failed\w*|RejectedBeforeMutation)\s*\(",
                                path.read_text(encoding="utf-8-sig")))
    assert calls == {"Failed", "FailedWithCode", "FailedWithException", "RejectedBeforeMutation"}


@pytest.mark.parametrize("development", [False, True], ids=["release", "development"])
def test_failure_egresses_preserve_authored_facts_and_routes(tmp_path, development):
    contract = (ROOT / "Assets/VRCForge/Core/MCP/VRCForgeToolResult.cs").read_text(encoding="utf-8")
    contract = contract.replace("using System;", "").replace("using Newtonsoft.Json.Linq;", "")
    server = "\n".join(path.read_text(encoding="utf-8-sig") for path in
                       sorted((ROOT / "Assets/VRCForge/Editor/MCP").glob("VRCForgeMcpCoreServer*.cs")))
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
 static void CheckFacts(JToken j,string key){
  Check(j is JObject,key+" lost original failure data");
  Check((string)j["next"]?["tool"]!="vrcforge_list_tool_blocks",key+" invented a catalogue route");
 }
 static void Main(){
  foreach(var r in new[]{VRCForgeToolResult.Failed("missing asset"),VRCForgeToolResult.FailedWithCode("source_missing","Source is missing."),
   VRCForgeToolResult.RejectedBeforeMutation("field_invalid","Invalid field.","core","preflight"),
   VRCForgeToolResult.FailedWithException("runtime_failed","Handler failed",new Exception("source detail"))})
   CheckFacts(ToolResult(r,true)["structuredContent"],r.ErrorCode);
  var dispatch=ToolError("unknown_tool","Unknown tool.",true,true);
  CheckFacts(dispatch["structuredContent"],"dispatch");CheckFacts(JObject.Parse((string)dispatch["content"][0]["text"]),"text-only dispatch");
  var crash=BuildUnhandledMessageResponse(new JObject{["id"]="probe",["method"]="tools/call"},null,new Exception("Dispatch cause."))["result"];
  Check(JToken.DeepEquals(JObject.Parse((string)crash["content"][0]["text"]),crash["structuredContent"]),"text-only dispatch changed routing facts");
  CheckFacts(Error(new JValue("id"),-32602,"Invalid argument.")["error"]["data"],"RPC validation");
  var unknown=AsyncWriteUnknownResponse("execution","job");CheckFacts(unknown,"unknown execution");
  CheckFacts(AsyncWriteSubmissionResponse(unknown),"cached unknown submission");
  var failedJob=new JObject{["status"]="failed",["error"]=new JObject{["code"]="job_timeout",["message"]="Job timed out."}};
  CheckFacts(PublicPayload(failedJob),"poll failure");CheckFacts(PublicMcpWriteSnapshot(failedJob),"write job failure");
  var old=new JObject{["status"]="done",["after"]=new JObject{["isError"]=true,
    ["structuredContent"]=new JObject{["success"]=false,["error"]="Previously recorded error"}}};
  CheckFacts(PublicMcpWriteSnapshot(old)["result"]["structuredContent"],"saved pre-upgrade failure");
  CheckFacts(PublicPayload(old)["after"]["structuredContent"],"pre-upgrade job poll");
  old["journal_warnings"]=new JArray("Previous write receipts could not be restored.");
  var withWarning=PublicMcpWriteSnapshot(old)["result"];
  CheckFacts(withWarning["structuredContent"],"saved failure with journal warning");
  Check((string)withWarning["structuredContent"]["journalWarnings"][0]
    =="Previous write receipts could not be restored.","receipt lost the restoration warning");
  Check(JToken.DeepEquals(JObject.Parse((string)withWarning["content"][0]["text"]),
    withWarning["structuredContent"]),"text receipt lost its warning or failure facts");
  var poll=new JObject{["ok"]=false,["pending"]=false,["status"]="error",["reason"]="unitypackage_completed_readback_failed",
   ["readbackFailurePath"]="Assets/Original.png",["readbackFailureReason"]="Missing imported GUID",["commitState"]="unknown"};
  var envelope=ToolResult(VRCForgeToolResult.Completed("Read job state.",poll),true);
  var j=envelope["structuredContent"];CheckFacts(j,"terminal poll");CheckFacts(j["data"],"nested failure");
  Check((string)j["data"]["readbackFailureReason"]=="Missing imported GUID"
    && (string)j["data"]["readbackFailurePath"]=="Assets/Original.png" && j["next"]==null,"specific readback evidence changed");
  var waiting=ToolResult(VRCForgeToolResult.Waiting("Pending",1,new{pending=true}),true)["structuredContent"];
  Check(waiting["what"]==null,"pending work became an error");
  var complete=new JObject{["ok"]=false,["error"]="same source failure",["what"]="what failed",["why"]="why it failed",
    ["next"]=new JObject{["action"]="call_tool",["tool"]="read",["arguments"]=new JObject()}};
  var copy=ToolResult(complete,true)["structuredContent"];
  Check(JToken.DeepEquals(copy["next"],complete["next"]),"explicit recovery route was lost");
  complete.Remove("next");
  var bare=ToolResult(complete,true)["structuredContent"];
  Check(bare["next"]==null && (string)bare["why"]=="why it failed","raw failure guidance was replaced");
  Console.WriteLine("checked all Core failure envelopes");
 }
}
'''.replace("CONTRACT", contract).replace("METHODS", methods)
    assert "checked all Core failure envelopes" in run(tmp_path, ("#define DEBUG\n" if development else "") + program)
