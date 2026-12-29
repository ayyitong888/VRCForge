"""Execute the production importer class offline; Unity lifecycle remains a live gate."""
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "Assets/VRCForge/Editor/OutfitPackageImporter.cs"

STUBS = r'''
namespace UnityEngine {
 public class Object {}
 public enum LogType { Log, Warning, Error }
 public enum RuntimePlatform { WindowsEditor }
 public static class Application {
  public static RuntimePlatform platform=>RuntimePlatform.WindowsEditor;
  public delegate void LogCallback(string text,string stack,LogType type);
  public static event LogCallback logMessageReceived;
  public static void Emit(string text)=>logMessageReceived?.Invoke(text,"fixture stack",LogType.Error);
 }
}
namespace UnityEditor {
 public class InitializeOnLoadAttribute:System.Attribute {}
 [System.Flags] public enum ImportAssetOptions {ForceSynchronousImport=1,ForceUpdate=2}
 public static class EditorApplication {public static bool isCompiling,isUpdating; public static string applicationContentsPath=>System.Environment.GetEnvironmentVariable("VRCFORGE_ARCHIVE_TEST_CONTENTS")??throw new System.InvalidOperationException("Polling must not prepare another native import.");}
 public static class SessionState {
  public static System.Collections.Generic.Dictionary<string,string> Values=new System.Collections.Generic.Dictionary<string,string>();
  public static void SetString(string k,string v)=>Values[k]=v;
  public static string GetString(string k,string fallback)=>Values.TryGetValue(k,out var v)?v:fallback;
  public static void EraseString(string k)=>Values.Remove(k);
 }
 public static class AssetDatabase {
  public static event System.Action<string> importPackageStarted,importPackageCompleted,importPackageCancelled;
  public static event System.Action<string,string> importPackageFailed;
  public static System.Action<string[]> onImportPackageItemsCompleted;
  public static bool Available; public static int Reads,Imports,Saves,Refreshes; public static ImportAssetOptions RefreshOptions; public static System.Action RefreshAction;
  public static readonly System.Collections.Generic.HashSet<string> RegisteredFolders=new System.Collections.Generic.HashSet<string>();
  public static void SaveAssets() {Saves++;}
  public static void Refresh(ImportAssetOptions o) {Refreshes++;RefreshOptions=o;RefreshAction?.Invoke();}
  public static bool IsValidFolder(string p)=>RegisteredFolders.Contains(p);
  public static System.Type GetMainAssetTypeAtPath(string p) {Reads++;return Available?(IsValidFolder(p)?typeof(UnityEditor.DefaultAsset):typeof(string)):null;}
  public static string LoadMessage="Unity could not load serialized script type.";
  public static string GUIDToAssetPath(string guid)=>"";
  public static UnityEngine.Object LoadMainAssetAtPath(string p){
   if(Available)return new UnityEngine.Object();
   UnityEngine.Application.Emit(LoadMessage);return null;
  }
  public static string AssetPathToGUID(string p)=>Available?new string('a',32):"";
  public static void ImportPackage(string p,bool i) {Imports++;}
 }
 public class DefaultAsset {}
}
namespace UnityEditor.PackageManager {public class PackageInfo {}}
namespace VRCForge.Core.MCP {
 public class VRCForgeInputAttribute:System.Attribute {public bool IsRequired{get;set;} public VRCForgeInputAttribute(string description){}}

}
namespace VRCForge.Editor {
 using UnityEngine;
 public class DriveInfo {
  public static Func<string,long> ReadFree = root => new System.IO.DriveInfo(root).AvailableFreeSpace;
  public string Name { get; }
  public DriveInfo(string root) { Name=root; }
  public long AvailableFreeSpace => ReadFree(Name);
 }
 public class SceneObjectCopyException : InvalidOperationException { public SceneObjectCopyException(string message):base(message){} }
 public static class SceneObjectCopyCore {
  // PRODUCTION_VALIDATE_DISK_PATH
  public static string ToAbsoluteAssetPath(string path)=>System.IO.Path.GetFullPath(System.IO.Path.Combine(CheckpointPrepareTool.ProjectRoot(),path));
 }
 public static class CheckpointPrepareTool {
  public static string ProjectRoot()=>System.Environment.GetEnvironmentVariable("VRCFORGE_TEST_PROJECT_ROOT")??"D:/Fixture";
  public static void ValidateProject(Newtonsoft.Json.Linq.JObject o){}
  public static void EnsureEditorReady(){}
 }
}
'''

ARCHIVE_CLOSE_FAILURE = r'''
using System;
using System.IO;
using System.Text;
namespace ICSharpCode.SharpZipLib.Tar {
 public class TarHeader { public byte TypeFlag => (byte)'0'; }
 public class TarEntry {
  public string Name {get;set;}
  public long Size {get;set;}
  public TarHeader TarHeader {get;} = new TarHeader();
  public static TarEntry CreateTarEntry(string name) => new TarEntry {Name=name};
 }
 public class TarInputStream : MemoryStream {
  private bool entryReturned;
  public TarInputStream(Stream raw, Encoding encoding)
   :base(encoding.GetBytes(raw.ReadByte()==1?"Assets/Other.asset":"Assets/Fixture.asset")) {}
  public TarEntry GetNextEntry() {
   if(entryReturned)return null;
   entryReturned=true;
   return new TarEntry {Name="fixture/pathname", Size=Length};
  }
 }
 public class TarOutputStream : MemoryStream {
  public TarOutputStream(Stream raw, Encoding encoding) {}
  public void PutNextEntry(TarEntry entry) {}
  public void CloseEntry() {}
  protected override void Dispose(bool disposing) {
   if(disposing)throw new IOException("fixture failed while closing tar output");
  }
 }
}
'''

RUNNER = r'''
class Runner {
 static System.Type T=typeof(VRCForge.Editor.UnityPackageImporterTool);
 static System.Reflection.BindingFlags Flags=System.Reflection.BindingFlags.NonPublic|System.Reflection.BindingFlags.Static;
 static object Call(string name,params object[] args)=>T.GetMethod(name,Flags).Invoke(null,args);
 static object Get(object job,string name)=>job.GetType().GetProperty(name).GetValue(job);
 static void ArchiveCloseFailure(string mode) {
  if(mode=="archive_space_unknown")VRCForge.Editor.DriveInfo.ReadFree=_=>throw new UnauthorizedAccessException("cannot read volume statistics");
  if(mode=="archive_space_short")VRCForge.Editor.DriveInfo.ReadFree=_=>0;
  var source=System.IO.Path.Combine(UnityEditorProjectRoot(), "fixture.unitypackage");
  using(var file=System.IO.File.Create(source))
  using(var encoded=new System.IO.Compression.GZipStream(file,System.IO.Compression.CompressionMode.Compress))
   encoded.WriteByte(mode=="archive_primary_error"?(byte)1:(byte)0);
  var receipt=((VRCForgeToolResult)VRCForge.Editor.UnityPackageImporterTool.HandleCommand(new JObject {
   ["unityPackagePath"]=source,["expectedAssetPaths"]=new JArray("Assets/Fixture.asset"),["estimatedTarBytes"]=1024
  })).ToStructuredContent();
  var reason=mode=="archive_primary_error"?"UnityPackage asset targets changed since approval: fixture/pathname => Assets/Other.asset.":"fixture failed while closing tar output";
  if(mode=="archive_space_short")reason="UnityPackage import needs 2048 temporary bytes and 1024 target bytes; available are 0 and 0.";
  Check((string)receipt["code"]=="unitypackage_archive_preparation_failed"&&(string)receipt["error"]==reason, "wrong archive failure: "+receipt);
  Check((string)receipt["data"]["rootCause"]["message"]==reason,"structured root cause must retain the primary failure");
  Check((string)receipt["data"]["commitState"]=="not_started"&&!(bool)receipt["data"]["mutationStarted"]&&Active=="","failed preparation must release the job without affecting Unity");
  var staging=System.IO.Path.Combine(System.IO.Path.GetTempPath(),"VRCForge-import-"+(string)receipt["data"]["jobId"]);
  Check(!System.IO.Directory.Exists(staging)&&System.IO.File.Exists(source),"cleanup must preserve the source and remove only staging");
 }
 static void Put(object job,string name,object value)=>job.GetType().GetProperty(name).SetValue(job,value);
 static string Id(object job)=>(string)Get(job,"jobId");
 static void Check(bool ok,string message){if(!ok)throw new System.Exception(message);}
 static string Active=>(string)T.GetField("activeJobId",Flags).GetValue(null);
 static System.Collections.IDictionary Jobs=>(System.Collections.IDictionary)T.GetField("Jobs",Flags).GetValue(null);
 static void WriteProjectAsset(string assetPath){var path=System.IO.Path.Combine(UnityEditorProjectRoot(),assetPath.Replace('/',System.IO.Path.DirectorySeparatorChar));System.IO.Directory.CreateDirectory(System.IO.Path.GetDirectoryName(path));System.IO.File.WriteAllBytes(path,new byte[]{1});}
 static void WriteFixtureAsset()=>WriteProjectAsset("Assets/Fixture.asset");
 static void Reset(){Jobs.Clear();T.GetField("activeJobId",Flags).SetValue(null,"");UnityEditor.SessionState.Values.Clear();UnityEditor.AssetDatabase.Available=false;UnityEditor.AssetDatabase.Reads=0;UnityEditor.AssetDatabase.RefreshAction=null;UnityEditor.EditorApplication.isCompiling=false;UnityEditor.EditorApplication.isUpdating=false;var assets=System.IO.Path.Combine(UnityEditorProjectRoot(),"Assets");if(System.IO.Directory.Exists(assets))System.IO.Directory.Delete(assets,true);System.IO.Directory.CreateDirectory(assets);}
 static object Job(){
  var j=System.Activator.CreateInstance(T.GetNestedType("ImportJob",System.Reflection.BindingFlags.NonPublic),true);
  Put(j,"jobId",System.Guid.NewGuid().ToString("N"));Put(j,"projectPath",UnityEditorProjectRoot());Put(j,"mutationStarted",true);Put(j,"startedForThisJob",true);Put(j,"importEventPackageName","fixture");Put(j,"expectedEventPackageName","fixture");Put(j,"expectedAssetPaths",new System.Collections.Generic.List<string>{"Assets/Fixture.asset"});Put(j,"status","running");
  Jobs[Id(j)]=j;T.GetField("activeJobId",Flags).SetValue(null,Id(j));UnityEditor.SessionState.SetString("VRCForge.UnityPackageImport.ActiveJob",Id(j));Call("PersistJob",j);return j;
 }
 static Newtonsoft.Json.Linq.JObject Poll(object j){Put(j,"readbackAttemptedUtc",System.DateTime.UtcNow.AddSeconds(-3));return(Newtonsoft.Json.Linq.JObject)Call("PollJob",Id(j));}
 static void Reload(){Jobs.Clear();T.GetField("activeJobId",Flags).SetValue(null,"");Call("RestorePersistedActiveJob");}
 static void Exhaust(object j){for(int i=0;i<5&&Get(j,"result")==null;i++)Poll(j);}
 static int Main(string[] args){try{Reset();if(args[0].StartsWith("archive_")){ArchiveCloseFailure(args[0]);Check(UnityEditor.AssetDatabase.Imports==0,"failed preparation must not import into Unity");return 0;}var j=Job();switch(args[0]){
  case "permanent":
   WriteFixtureAsset();Call("OnImportCompleted","fixture");Exhaust(j);var r=(Newtonsoft.Json.Linq.JObject)Get(j,"result");
   Check(r!=null,"completed import with permanent missing asset must terminate");Check(!(bool)r["ok"]&&!(bool)r["pending"],"failure must be terminal");Check((string)r["commitState"]=="unknown"&&(bool)r["checkpointRecoveryRequired"]&&!(bool)r["retryable"],"failure must preserve unknown recovery");Check(r["committed"].Type==Newtonsoft.Json.Linq.JTokenType.Null,"commit must not be fabricated");Check(Active=="","matching active lock must release");Check(UnityEditor.AssetDatabase.Reads==3,"exactly three failed idle reads");break;
  case "timing_reload":
   WriteFixtureAsset();Call("OnImportCompleted","fixture");string timedId=Id(j);Reload();j=Jobs[timedId];
   UnityEditor.AssetDatabase.Available=true;var timed=Poll(j);var detail=timed["importTimingMs"];
   Check((bool)timed["ok"]&&detail?["callbackAt"]!=null&&detail["callbackRefresh"]!=null&&detail["assetReadback"]!=null,"callback and readback times must survive reload");
   Check((double)detail["callbackAt"]<=(double)detail["terminalAt"]&&detail["archivePreparation"]==null,"only observed phases can be reported");break;
  case "transient":
   WriteFixtureAsset();Call("OnImportCompleted","fixture");UnityEditor.AssetDatabase.Available=true;var success=Poll(j);Check((bool)success["ok"]&&!(bool)success["pending"]&&Active=="","transient asset must complete");break;
  case "running":
   Exhaust(j);Check(Get(j,"result")==null&&Active==Id(j)&&UnityEditor.AssetDatabase.Reads==0,"ordinary running job cannot expire or read prematurely");break;
  case "busy":
   Call("OnImportCompleted","fixture");int before=UnityEditor.AssetDatabase.Reads;UnityEditor.EditorApplication.isCompiling=true;Exhaust(j);Check(Get(j,"result")==null&&UnityEditor.AssetDatabase.Reads==before,"compilation consumes no readback budget");UnityEditor.EditorApplication.isCompiling=false;UnityEditor.EditorApplication.isUpdating=true;Exhaust(j);Check(UnityEditor.AssetDatabase.Reads==before,"updating consumes no budget");UnityEditor.EditorApplication.isUpdating=false;Exhaust(j);Check(Get(j,"result")!=null,"idle failure must eventually terminate");break;
  case "reload_budget":
   WriteFixtureAsset();Call("OnImportCompleted","fixture");Poll(j);string id=Id(j);Reload();j=Jobs[id];Exhaust(j);Check(Get(j,"result")!=null&&UnityEditor.AssetDatabase.Reads==3,"reload must preserve completed evidence and two consumed failures");break;
  case "legacy_completed":
   WriteFixtureAsset();UnityEditor.AssetDatabase.Available=true;Put(j,"status","readback_pending");Put(j,"readbackFailureCode","unitypackage_async_readback_pending");Put(j,"readbackFailurePath","Assets/Fixture.asset");Put(j,"readbackFailureReason","missing");Put(j,"readbackAttemptedUtc",System.DateTime.UtcNow.AddMinutes(-2));Call("PersistJob",j);string oldId=Id(j);Reload();j=Jobs[oldId];Exhaust(j);Check(Get(j,"result")!=null&&(bool)((Newtonsoft.Json.Linq.JObject)Get(j,"result"))["ok"],"strict legacy completed state must recover bounded readback");break;
  case "legacy_ambiguous":
   Put(j,"status","readback_pending");Put(j,"restoredAfterDomainReload",true);Put(j,"readbackFailureCode","unitypackage_restored_readback_pending");Call("PersistJob",j);string unknownId=Id(j);Reload();j=Jobs[unknownId];Put(j,"restoredUtc",System.DateTime.UtcNow.AddMinutes(-1));Exhaust(j);Check(Get(j,"result")==null&&Active==unknownId,"ambiguous legacy reload must not be terminalized");break;
  case "wrong_job":
   Call("OnImportCompleted","unrelated");Check(UnityEditor.AssetDatabase.Reads==0&&Get(j,"result")==null&&Active==Id(j),"wrong event must not advance job");Call("OnImportCompleted","fixture");var other=Job();Exhaust(j);Check(Get(j,"result")!=null&&Active==Id(other),"terminal old job must not release newer lock");break;
  case "completed_before_refresh":
   bool persisted=false;UnityEditor.AssetDatabase.RefreshAction=()=>{var p=Newtonsoft.Json.Linq.JObject.Parse(UnityEditor.SessionState.GetString("VRCForge.UnityPackageImport.Job."+Id(j),"{}"));persisted=p["importCompletedObserved"]?.Value<bool>()==true;};Call("OnImportCompleted","fixture");Check(persisted,"completed event fact must persist before refresh/reload");break;
  case "completed_no_global_save":
   WriteFixtureAsset();UnityEditor.AssetDatabase.Available=true;Call("OnImportCompleted","fixture");
   Check(UnityEditor.AssetDatabase.Saves==0,"completed import must not globally save loaded assets");
   Check(UnityEditor.AssetDatabase.Refreshes==1&&UnityEditor.AssetDatabase.RefreshOptions==(UnityEditor.ImportAssetOptions.ForceSynchronousImport|UnityEditor.ImportAssetOptions.ForceUpdate),"completed import must retain forced synchronous refresh");
   var complete=(Newtonsoft.Json.Linq.JObject)Get(j,"result");Check(complete!=null&&(bool)complete["ok"]&&Active==""&&UnityEditor.AssetDatabase.Reads==1,"completed import must retain expected asset readback and release matching lock");break;
  case "completed_without_expected_assets":
   Put(j,"expectedAssetPaths",new System.Collections.Generic.List<string>());Call("OnImportCompleted","fixture");Exhaust(j);var missingInventory=(Newtonsoft.Json.Linq.JObject)Get(j,"result");
   Check(missingInventory!=null&&!(bool)missingInventory["ok"]&&!(bool)missingInventory["pending"],"completion without an expected asset inventory must fail terminally");
   Check((string)missingInventory["reason"]=="unitypackage_completed_readback_failed"&&missingInventory["committed"].Type==Newtonsoft.Json.Linq.JTokenType.Null&&(string)missingInventory["commitState"]=="unknown"&&(bool)missingInventory["checkpointRecoveryRequired"],"empty inventory failure must preserve unknown mutation and recovery facts");
   Check((bool)missingInventory["mutationStarted"]&&((string)missingInventory["readbackFailureReason"]).Contains("expected asset path inventory is empty")&&Active=="","terminal failure must explain the missing inventory and release the matching lock");break;
  case "completed_without_expected_assets_null":
   Put(j,"expectedAssetPaths",null);Call("OnImportCompleted","fixture");Exhaust(j);var nullInventory=(Newtonsoft.Json.Linq.JObject)Get(j,"result");
   Check(nullInventory!=null&&!(bool)nullInventory["ok"]&&nullInventory["committed"].Type==Newtonsoft.Json.Linq.JTokenType.Null&&(string)nullInventory["commitState"]=="unknown"&&(bool)nullInventory["checkpointRecoveryRequired"],"legacy null inventory must not hang or claim success after mutation");
   Check((bool)nullInventory["mutationStarted"]&&((string)nullInventory["readbackFailureReason"]).Contains("expected asset path inventory is empty")&&Active=="","legacy null inventory must terminate with recovery and a clear reason");break;
  case "restored_without_expected_assets":
   Put(j,"expectedAssetPaths",null);Put(j,"status","readback_pending");Put(j,"importCompletedObserved",true);Put(j,"readbackAttemptedUtc",System.DateTime.UtcNow.AddMinutes(-1));Call("PersistJob",j);string emptyLegacyId=Id(j);Reload();j=Jobs[emptyLegacyId];Put(j,"restoredUtc",System.DateTime.UtcNow.AddSeconds(-3));Exhaust(j);var restoredEmpty=(Newtonsoft.Json.Linq.JObject)Get(j,"result");
   Check(restoredEmpty!=null&&!(bool)restoredEmpty["ok"]&&restoredEmpty["committed"].Type==Newtonsoft.Json.Linq.JTokenType.Null&&(string)restoredEmpty["commitState"]=="unknown"&&(bool)restoredEmpty["checkpointRecoveryRequired"]&&Active=="","restored legacy job without inventory must terminate as unknown and release the lock");break;
  case "asset_database_entry_without_file":
   Put(j,"expectedAssetPaths",new System.Collections.Generic.List<string>{"Assets/Fixture.png"});System.IO.File.WriteAllBytes(System.IO.Path.Combine(UnityEditorProjectRoot(),"Assets","Fixture.png.meta"),new byte[]{1});UnityEditor.AssetDatabase.Available=true;Call("OnImportCompleted","fixture");Exhaust(j);var missingFile=(Newtonsoft.Json.Linq.JObject)Get(j,"result");
   Check(missingFile!=null&&!(bool)missingFile["ok"]&&(string)missingFile["commitState"]=="unknown"&&(bool)missingFile["checkpointRecoveryRequired"],"AssetDatabase metadata without an imported file must not report success");
   Check(((string)missingFile["readbackFailureReason"]).Contains("assetExists=false")&&((string)missingFile["readbackFailureReason"]).Contains("Assets/Fixture.png")&&UnityEditor.AssetDatabase.Reads==0,"missing texture file must return the exact path and stop before accepting metadata alone");break;
  case "script_guid_readback":
   var yaml="%YAML 1.1\n--- !u!114 &11400000\nMonoBehaviour:\n  m_Script: {fileID: 11500000, guid: 44c4987a40f7ec94f8e64e20854be1c7, type: 3}\n";
   var largePath=System.IO.Path.Combine(UnityEditorProjectRoot(),"Assets/Fixture.asset");
   System.IO.File.WriteAllText(largePath,yaml);
   using(var large=System.IO.File.OpenWrite(largePath)){
    large.Position=40723600;
    var trailing=System.Text.Encoding.UTF8.GetBytes("\n  m_Script: {fileID: 11500000, guid: 11111111111111111111111111111111, type: 3}\n");
    large.Write(trailing,0,trailing.Length);
   }
   Call("OnImportCompleted","fixture");Exhaust(j);
   var unloaded=(Newtonsoft.Json.Linq.JObject)Get(j,"result");
   Check((bool?)unloaded["facts"]?["diskExists"]==true && (long?)unloaded["facts"]?["sizeBytes"]==new System.IO.FileInfo(largePath).Length,"import failure must preserve on-disk identity");
   Check((string)unloaded["facts"]["unityReadback"]["messages"][0]["message"]=="Unity could not load serialized script type.","Unity load error verbatim");
   Check((string)unloaded["facts"]["unresolvedScriptGuids"][0]=="44c4987a40f7ec94f8e64e20854be1c7" && (string)unloaded["decision"]["code"]=="unity_asset_unloadable","missing script reference must survive terminal import receipt");
   var head=unloaded["facts"]["scriptInspection"];
   Check((int?)head?["bytesRead"]==65536 && (bool?)head?["entireFileRead"]==false && ((Newtonsoft.Json.Linq.JArray)unloaded["facts"]["unresolvedScriptGuids"]).Count==1,"only the first 64 KiB of a 40 MB YAML file may be inspected; tail GUID outside coverage");
   break;
  case "long_unity_load_output":
   WriteFixtureAsset();UnityEditor.AssetDatabase.LoadMessage="unity-original-head "+new string('x',10000)+" unity-original-tail";
   Put(j,"expectedAssetPaths",new System.Collections.Generic.List<string>{"Assets/Fixture.asset","Assets/Absent.asset"});
   Call("OnImportCompleted","fixture");Exhaust(j);
   var failedBatch=(Newtonsoft.Json.Linq.JObject)Get(j,"result");
   var problems=(Newtonsoft.Json.Linq.JArray)failedBatch["facts"]["exceptionItems"];
   Check(problems.Count==2 && (string)problems[1]["decision"]["code"]=="asset_file_missing","report every failed exact asset");
   var longLoad=problems[0];
   var logged=(string)longLoad["facts"]["unityReadback"]["messages"][0]["message"];
   Check((bool?)longLoad["facts"]["scriptInspection"]?["unityYaml"]==false && (int?)longLoad["facts"]["scriptInspection"]?["bytesRead"]==1,"binary content skipped after signature check");
   var expectedDirectory=System.Environment.GetEnvironmentVariable("VRCFORGE_TEST_DIAGNOSTIC_FALLBACK")??"Library";
   Check(System.IO.Path.GetFullPath((string)longLoad["fullOutputPath"]).StartsWith(System.IO.Path.Combine(UnityEditorProjectRoot(),expectedDirectory,"VRCForge","Diagnostics")+System.IO.Path.DirectorySeparatorChar),"archive belongs in the private runtime diagnostics directory");
   var raw=Newtonsoft.Json.Linq.JObject.Parse(System.IO.File.ReadAllText((string)longLoad["fullOutputPath"]));
   Check(logged.Contains("unity-original-head")&&logged.Contains("unity-original-tail")&&logged.Length<2000,"oversize Unity messages retain head and tail");
   Check((string)raw["facts"]["unityReadback"]["messages"][0]["message"]==UnityEditor.AssetDatabase.LoadMessage,"archive must preserve full Unity output");break;
  case "texture_file_exists":
   Put(j,"expectedAssetPaths",new System.Collections.Generic.List<string>{"Assets/Fixture.png"});WriteProjectAsset("Assets/Fixture.png");UnityEditor.AssetDatabase.Available=true;Call("OnImportCompleted","fixture");var textureReadback=(Newtonsoft.Json.Linq.JObject)Get(j,"result");
   Check(textureReadback!=null&&(bool)textureReadback["ok"]&&((Newtonsoft.Json.Linq.JArray)textureReadback["expectedAssets"]).Count==1&&(string)textureReadback["expectedAssets"][0]["assetPath"]=="Assets/Fixture.png","an imported texture file plus AssetDatabase identity should complete");break;
  case "directory_without_asset_file":
   Put(j,"expectedAssetPaths",new System.Collections.Generic.List<string>{"Assets/Fixture.png"});UnityEditor.AssetDatabase.Available=true;var directoryPath=System.IO.Path.Combine(UnityEditorProjectRoot(),"Assets","Fixture.png");System.IO.Directory.CreateDirectory(directoryPath);Call("OnImportCompleted","fixture");Exhaust(j);var directoryReadback=(Newtonsoft.Json.Linq.JObject)Get(j,"result");
   Check(directoryReadback!=null&&!(bool)directoryReadback["ok"]&&(string)directoryReadback["facts"]["diskKind"]=="directory" && (bool?)directoryReadback["facts"]["unityReadback"]["isValidFolder"]==false&&(bool)directoryReadback["checkpointRecoveryRequired"]&&UnityEditor.AssetDatabase.Reads==0,"a directory unregistered in Unity must fail readback and preserve checkpoint recovery");break;
  case "registered_directory_and_file_exist":
   const string folder="Assets/FixtureFolder";
   const string child="Assets/FixtureFolder/Fixture.png";
   Put(j,"expectedAssetPaths",new System.Collections.Generic.List<string>{folder,child});
   WriteProjectAsset(child);
   UnityEditor.AssetDatabase.RegisteredFolders.Add(folder);
   UnityEditor.AssetDatabase.Available=true;
   Call("OnImportCompleted","fixture");
   var folderReadback=(Newtonsoft.Json.Linq.JObject)Get(j,"result");
   Check(folderReadback!=null&&(bool)folderReadback["ok"]&&Active=="","an imported folder and child file must complete readback");
   var folderAssets=(Newtonsoft.Json.Linq.JArray)folderReadback["expectedAssets"];
   Check(folderAssets.Count==2&&(string)folderAssets[0]["assetPath"]==folder&&(string)folderAssets[0]["assetType"]=="UnityEditor.DefaultAsset"&&(string)folderAssets[0]["guid"]==new string('a',32)&&(string)folderAssets[1]["assetPath"]==child,"folder and child must both retain their AssetDatabase identities");break;
  case "empty_inventory_rejected":
   Jobs.Clear();T.GetField("activeJobId",Flags).SetValue(null,"");UnityEditor.SessionState.Values.Clear();
   var packagePath=System.IO.Path.Combine(System.IO.Path.GetTempPath(),System.Guid.NewGuid().ToString("N")+".unitypackage");var packageBytes=new byte[]{1,2,3};System.IO.File.WriteAllBytes(packagePath,packageBytes);
   try { var request=new Newtonsoft.Json.Linq.JObject{{"unityPackagePath",packagePath},{"projectPath","D:/Fixture"},{"expectedAssetPaths",new Newtonsoft.Json.Linq.JArray()}};var rejected=((VRCForgeToolResult)VRCForge.Editor.UnityPackageImporterTool.HandleCommand(request)).ToStructuredContent();Check((bool)rejected["success"]==false&&(string)rejected["code"]=="unitypackage_identity_failed"&&((string)rejected["error"]).Contains("expectedAssetPaths"),"empty inventory must carry the failure code and rejected field"); }
   finally {System.IO.File.Delete(packagePath);}
   Check(UnityEditor.AssetDatabase.Imports==0&&Jobs.Count==0&&Active=="","empty inventory must be rejected before dispatch or job mutation");break;
  case "selected_unobserved":
   var absent=(Newtonsoft.Json.Linq.JObject)Call("BuildPendingPayload",j);Check(absent["selectedItemsEvidence"]!=null,"pending result must expose selection observation");Check(!(bool)absent["selectedItemsEvidence"]["observed"]&&absent["selectedItemsEvidence"]["items"].Type==Newtonsoft.Json.Linq.JTokenType.Null,"no callback is not an empty selection");break;
  case "selected_empty":
   Check(UnityEditor.AssetDatabase.onImportPackageItemsCompleted!=null,"production callback must subscribe");UnityEditor.AssetDatabase.onImportPackageItemsCompleted(new string[0]);
   var empty=(Newtonsoft.Json.Linq.JObject)Call("BuildPendingPayload",j);Check((bool)empty["selectedItemsEvidence"]["observed"]&&empty["selectedItemsEvidence"]["items"] is Newtonsoft.Json.Linq.JArray&&((Newtonsoft.Json.Linq.JArray)empty["selectedItemsEvidence"]["items"]).Count==0,"empty callback must stay observed empty");Check(Get(j,"result")==null&&UnityEditor.AssetDatabase.Reads==0&&Active==Id(j),"selection callback cannot complete or verify a job");break;
  case "selected_raw_reload":
   WriteFixtureAsset();Check(UnityEditor.AssetDatabase.onImportPackageItemsCompleted!=null,"production callback must subscribe");var rawItems=new string[]{"Assets/Exact Name.mat"," raw\\item ",null};UnityEditor.AssetDatabase.onImportPackageItemsCompleted(rawItems);rawItems[0]="mutated by caller";string selectedId=Id(j);Reload();j=Jobs[selectedId];
   var selected=(Newtonsoft.Json.Linq.JObject)Call("BuildPendingPayload",j);var ev=selected["selectedItemsEvidence"];Check((bool)ev["observed"]&&(string)ev["items"][0]=="Assets/Exact Name.mat"&&(string)ev["items"][1]==" raw\\item "&&ev["items"][2].Type==Newtonsoft.Json.Linq.JTokenType.Null,"copied raw items must survive reload without normalization");Check((string)ev["meaning"]=="selected_items_not_written_assets"&&(string)ev["attribution"]=="active_started_job_without_callback_identity"&&ev["observedUtc"].Type==Newtonsoft.Json.Linq.JTokenType.String,"public evidence must state correlation limits and time");
   UnityEditor.AssetDatabase.Available=true;Call("OnImportCompleted","fixture");var selectedResult=(Newtonsoft.Json.Linq.JObject)Get(j,"result");Check(Newtonsoft.Json.Linq.JToken.DeepEquals(ev,selectedResult["selectedItemsEvidence"]),"terminal result must retain selection evidence");var persistedSelection=(Newtonsoft.Json.Linq.JObject)Call("LoadPersistedJob",Id(j));Check(Newtonsoft.Json.Linq.JToken.DeepEquals(Newtonsoft.Json.Linq.JToken.Parse(ev.ToString()),persistedSelection["result"]["selectedItemsEvidence"]),"terminal evidence must persist");break;
  case "selected_not_started_or_terminal":
   Check(UnityEditor.AssetDatabase.onImportPackageItemsCompleted!=null,"production callback must subscribe");Put(j,"startedForThisJob",false);UnityEditor.AssetDatabase.onImportPackageItemsCompleted(new[]{"unrelated"});Put(j,"startedForThisJob",true);var beforeSelection=(Newtonsoft.Json.Linq.JObject)Call("BuildPendingPayload",j);Check(!(bool)beforeSelection["selectedItemsEvidence"]["observed"],"not-started job must ignore callback");Call("OnImportFailed","fixture","failed");var terminalBefore=((Newtonsoft.Json.Linq.JObject)Get(j,"result")).ToString();UnityEditor.AssetDatabase.onImportPackageItemsCompleted(new[]{"late"});Check(terminalBefore==((Newtonsoft.Json.Linq.JObject)Get(j,"result")).ToString()&&Active=="","late unbound callback must not rewrite terminal result or lock");break;
  case "running_reload":
   string runningId=Id(j);Reload();j=Jobs[runningId];Put(j,"restoredUtc",System.DateTime.UtcNow.AddMinutes(-1));Exhaust(j);Check(Get(j,"result")==null&&Active==runningId,"running reload missing asset is not completed evidence");break;
  case "event_failure":
   Call("OnImportFailed","fixture","Unexpected archive end");var failed=((VRCForgeToolResult)VRCForge.Editor.UnityPackageImporterTool.HandleCommand(new JObject{{"jobId",Id(j)}})).ToStructuredContent();Check((bool)failed["data"]["ok"]==false&&(string)failed["data"]["reason"]=="unitypackage_async_failed"&&(string)failed["data"]["error"]=="Unexpected archive end"&&Active=="","Unity failure callback cause must survive a real poll");break;
  case "event_cancel":
   Call("OnImportCancelled","fixture");Check(Get(j,"result")!=null&&Active=="","Unity cancelled event remains terminal");break;
 }Check(UnityEditor.AssetDatabase.Imports==0,"poll/reload must not replay ImportPackage");System.Console.WriteLine(args[0]+":pass");return 0;}catch(System.Exception e){System.Console.Error.WriteLine(e);return 1;}}
 static string UnityEditorProjectRoot()=>VRCForge.Editor.CheckpointPrepareTool.ProjectRoot();
}
'''


@pytest.fixture(scope="module")
def importer_probe(tmp_path_factory):
    output = tmp_path_factory.mktemp("import-readback-lifecycle")
    project_root = output / "UnityProject"
    (project_root / "Assets").mkdir(parents=True)
    base = Path(os.environ["DOTNET_ROOT"]) if os.environ.get("DOTNET_ROOT") else Path.home() / "AppData" / "Local" / "Microsoft" / "dotnet"
    compilers = sorted((base / "sdk").glob("*/Roslyn/bincore/csc.dll"))
    references = sorted((base / "packs/Microsoft.NETCore.App.Ref").glob("*/ref/net8.0"))
    if not compilers or not references:
        pytest.skip("Local .NET SDK required; no Unity is launched")
    compiler = compilers[-1]
    newtonsoft = compiler.parents[2] / "Newtonsoft.Json.dll"
    source_path = Path(os.environ.get("VRCFORGE_IMPORTER_TEST_SOURCE", str(SOURCE)))
    source = source_path.read_text(encoding="utf-8")
    first_class = source.split("    [InitializeOnLoad]", 2)
    assert len(first_class) == 3
    production = first_class[0] + "    [InitializeOnLoad]" + first_class[1] + "}\n"
    cs = output / "Probe.cs"
    copy_core = (SOURCE.parent / "SceneObjectCopyCore.cs").read_text(encoding="utf-8")
    validation = copy_core.split("        internal static void ValidateRecoveryDiskPath", 1)[1].split("\n        }", 1)[0]
    stubs = STUBS.replace("// PRODUCTION_VALIDATE_DISK_PATH", "internal static void ValidateRecoveryDiskPath" + validation + "\n}")
    cs.write_text(production + stubs + RUNNER, encoding="utf-8")
    dll = output / "Probe.dll"
    command = [str(base / "dotnet.exe"), str(compiler), "-nologo", "-target:exe", "-langversion:8.0", f"-out:{dll}", *[f"-r:{p}" for p in references[-1].glob("*.dll")], f"-r:{newtonsoft}", str(cs), str(ROOT / "Assets/VRCForge/Editor/AssetReadbackEvidence.cs"), str(ROOT / "Assets/VRCForge/Core/MCP/VRCForgeCommandAttribute.cs"), str(ROOT / "Assets/VRCForge/Core/MCP/VRCForgeToolResult.cs")]
    result = subprocess.run(command, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    shutil.copy2(newtonsoft, output / newtonsoft.name)
    (output / "Probe.runtimeconfig.json").write_text(json.dumps({"runtimeOptions": {"tfm": "net8.0", "framework": {"name": "Microsoft.NETCore.App", "version": "8.0.0"}}}), encoding="utf-8")
    os.environ["VRCFORGE_TEST_PROJECT_ROOT"] = str(project_root)
    return base / "dotnet.exe", dll


@pytest.mark.parametrize("case", ["permanent", "timing_reload", "transient", "running", "busy", "reload_budget", "legacy_completed", "legacy_ambiguous", "wrong_job", "completed_before_refresh", "completed_no_global_save", "completed_without_expected_assets", "completed_without_expected_assets_null", "restored_without_expected_assets", "asset_database_entry_without_file", "texture_file_exists", "script_guid_readback", "long_unity_load_output", "directory_without_asset_file", "registered_directory_and_file_exist", "empty_inventory_rejected", "running_reload", "event_failure", "event_cancel", "selected_unobserved", "selected_empty", "selected_raw_reload", "selected_not_started_or_terminal"])
def test_import_readback_lifecycle(importer_probe, case):
    dotnet, dll = importer_probe
    result = subprocess.run([str(dotnet), str(dll), case], capture_output=True, text=True, timeout=30, env=os.environ.copy())
    assert result.returncode == 0, result.stdout + result.stderr


def test_diagnostic_directory_redirect_to_packages(importer_probe, tmp_path):
    project = tmp_path / "Project"
    packages = project / "Packages"
    packages.mkdir(parents=True)
    library = project / "Library"
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(library), str(packages)], check=True, capture_output=True)
    else:
        library.symlink_to(packages, target_is_directory=True)
    env = {**os.environ, "VRCFORGE_TEST_PROJECT_ROOT": str(project), "VRCFORGE_TEST_DIAGNOSTIC_FALLBACK": "Logs"}
    dotnet, dll = importer_probe
    result = subprocess.run([str(dotnet), str(dll), "long_unity_load_output"], env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert list(packages.iterdir()) == []


@pytest.fixture(scope="module")
def archive_close_fixture(importer_probe):
    dotnet, probe = importer_probe
    toolchain = dotnet.parent
    compiler = sorted((toolchain / "sdk").glob("*/Roslyn/bincore/csc.dll"))[-1]
    references = sorted((toolchain / "packs/Microsoft.NETCore.App.Ref").glob("*/ref/net8.0"))[-1]
    editor_contents = probe.parent / "EditorContents"
    assembly = editor_contents / "Resources/PackageManager/Server/bin/ICSharpCode.SharpZipLib.dll"
    assembly.parent.mkdir(parents=True)
    source = probe.parent / "ArchiveCloseFailure.cs"
    source.write_text(ARCHIVE_CLOSE_FAILURE, encoding="utf-8")
    command = [str(dotnet), str(compiler), "-nologo", "-target:library", f"-out:{assembly}",
               *[f"-r:{path}" for path in references.glob("*.dll")], str(source)]
    result = subprocess.run(command, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    return editor_contents


@pytest.mark.parametrize("case", ["archive_primary_error", "archive_close_error", "archive_space_unknown", "archive_space_short"])
def test_archive_close_failure_preserves_first_error(importer_probe, archive_close_fixture, tmp_path, case):
    dotnet, dll = importer_probe
    environment = {
        **os.environ,
        "VRCFORGE_ARCHIVE_TEST_CONTENTS": str(archive_close_fixture),
        **dict.fromkeys(("TEMP", "TMP", "TMPDIR"), str(tmp_path)),
    }
    result = subprocess.run([str(dotnet), str(dll), case], capture_output=True, text=True, timeout=30, env=environment)
    assert result.returncode == 0, result.stdout + result.stderr
