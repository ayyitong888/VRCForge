"""Focused Core-runtime probes for the read-only recovery witness lane."""

from pathlib import Path

from test_material_checkpoint_safety_lane import ROOT, _run_safety_probe, _safety_predicate_methods


def test_recovery_witness_requires_authorized_mode_and_exact_scope(tmp_path):
    server = (ROOT / "Assets/VRCForge/Editor/MCP/VRCForgeMcpCoreServer.cs").read_text(encoding="utf-8")
    methods, checkpoint_class = _safety_predicate_methods(server)
    checkpoint = (ROOT / "Assets/VRCForge/Editor/CheckpointRecoveryTool.cs").read_text(encoding="utf-8")
    start = checkpoint.index('                if (@params?["recoveryEvidenceOnly"] != null')
    flag_check = checkpoint[start:checkpoint.index('                if (@params?["recoveryEvidenceOnly"]?.Value<bool>()', start)]
    start = checkpoint.index('            var fileScope =', checkpoint.index('private static VRCForgeToolResult HandleRecoveryEvidenceOnly'))
    scope_check = checkpoint[start:checkpoint.index('            using (var evidence', start)].replace(
        'ExactFileScope(', 'CheckpointPrepareTool.ExactFileScope('
    )
    program = '''using System; using System.Collections.Generic; using System.Linq; using Newtonsoft.Json.Linq;
''' + checkpoint_class + '''
class Probe {
''' + methods + '''
static bool Witness(JObject @params) {
    if (!Accepts("PrepareCheckpoint", @params)) return false;
    try {
''' + flag_check + '''
        if (@params["recoveryEvidenceOnly"].Value<bool>()) {
''' + scope_check + '''
        }
        return true;
    } catch (InvalidOperationException) { return false; }
}
static void Check(bool value,string name){if(!value)throw new Exception(name);}
static JObject Valid(){return new JObject { ["projectPath"]="D:/Actual",
 ["checkpointFiles"]=new JArray("Assets/Recovery.controller"), ["recoveryEvidenceOnly"]=true };}
static int Main(){
 var args=Valid(); Check(Witness(args),"valid witness rejected");
 args=Valid(); args["checkpointFiles"]=new JArray(); Check(!Witness(args),"empty witness scope accepted");
 args=Valid(); args.Remove("checkpointFiles"); Check(!Witness(args),"missing witness scope accepted");
 args=Valid(); args["recoveryEvidenceOnly"]="true"; Check(!Witness(args),"string witness flag accepted");
 args=Valid(); args["checkpointFiles"]=new JArray("Assets/../Recovery.controller"); Check(!Witness(args),"traversal witness scope accepted");
 args=new JObject { ["projectPath"]="D:/Actual", ["recoveryEvidenceOnly"]=false };
 Check(Witness(args),"false witness flag changed normal route");
 args=Valid(); args["extensionMetadata"]=true; Check(Witness(args),"unrelated metadata rejected a scoped witness");
 Console.WriteLine("PASS recovery witness route"); return 0; }}
'''
    assert "PASS recovery witness route" in _run_safety_probe(tmp_path, program)


def test_recovery_evidence_writer_fails_closed_without_full_json_response(tmp_path):
    source = (ROOT / "Assets/VRCForge/Editor/CheckpointRecoveryTool.cs").read_text(encoding="utf-8")
    start = source.index("    internal sealed class CheckpointEvidenceFiles")
    end = source.index("\n    [VRCForgeCommand(", start)
    writer = source[start:end]
    result = (ROOT / "Assets/VRCForge/Core/MCP/VRCForgeToolResult.cs").read_text(encoding="utf-8")
    program = '''using System; using System.IO; using System.Linq; using System.Text;
using System.Collections.Generic; using System.Security.Cryptography; using Newtonsoft.Json; using Newtonsoft.Json.Linq;
using VRCForge.Core.MCP;
static class Debug { public static void LogWarning(string value) {} }
''' + result.replace("using System;", "").replace("using Newtonsoft.Json.Linq;", "") + writer + '''
class Probe {
static void Check(bool value,string name){if(!value)throw new Exception(name);}
static int Main(){
 var root=Path.Combine(Path.GetTempPath(),"vrc-witness-"+Guid.NewGuid().ToString("N")); Directory.CreateDirectory(root);
 try{
  using(var files=new CheckpointEvidenceFiles(root,
      ()=>new object[]{new JObject{["complete"]=false,["serializedState"]="opaque"}},
      "recoveryEvidence",true)){
   files.RecordBefore(new object[]{new JObject{["complete"]=false,["serializedState"]="opaque"}});
   var result=files.Complete(VRCForgeToolResult.Completed("ok",new {recoveryEvidenceOnly=true}));
   Check(!result.IsSuccessful,"incomplete witness succeeded");
   Check(result.ErrorCode=="checkpoint_recovery_evidence_incomplete","wrong witness error");
   var wire=result.ToStructuredContent().ToString(Formatting.None);
   Check(!wire.Contains("serializedState"),"full JSON leaked into response");
   var data=(JObject)result.ToStructuredContent()["data"];
   Check(data["recoveryEvidenceBefore"]!=null && data["recoveryEvidenceAfter"]!=null,"witness references missing");
   Check(data["recoveryEvidenceComplete"].Value<bool>()==false,"incomplete witness marked complete");
  }
  Check(Directory.GetFiles(Path.Combine(root,"Library/VRCForge/CheckpointEvidence")).Length==2,"witness files not published");
  Console.WriteLine("PASS recovery witness writer"); return 0;
 } finally { Directory.Delete(root,true); }
}}
'''
    assert "PASS recovery witness writer" in _run_safety_probe(tmp_path, program)


def test_recovery_witness_source_is_read_only_and_captures_global_state():
    source = (ROOT / "Assets/VRCForge/Editor/CheckpointRecoveryTool.cs").read_text(encoding="utf-8")
    start = source.index("internal static object CaptureRecoveryWitness")
    witness = source[start : source.index("internal sealed class CheckpointEvidenceFiles", start)]
    assert "EditorSceneManager.SaveScene" not in witness
    assert "EditorSceneManager.CloseScene" not in witness
    assert "EditorSceneManager.NewScene" not in witness
    assert "AssetDatabase.ImportAsset" not in witness
    assert "AssetDatabase.Refresh" not in witness
    for marker in (
        "dirtyCount", "serializedState", "topology", "loadedScenes",
        "CurrentInstanceId", "coreInstanceId", "coreProductIdentity",
        "unityProcessId", "unityProcessStartedAtUtc", "projectPath", "complete",
    ):
        assert marker in witness
    assert "!string.IsNullOrWhiteSpace(coreInstanceId)" in witness
