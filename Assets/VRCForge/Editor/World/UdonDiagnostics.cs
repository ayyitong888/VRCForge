using System;
using System.Collections;
using System.Linq;
using System.Reflection;
using Newtonsoft.Json.Linq;
using UdonSharp;
using UdonSharp.Compiler;
using UnityEditor;

namespace VRCForge.Editor
{
    // SDK 3.10.7 exposes compilation but keeps the job and diagnostic cache internal.
    [InitializeOnLoad]
    internal static class UdonDiagnostics
    {
        private const string Prefix = "VRCForge.Udon.";
        private static readonly Type CacheType = typeof(UdonSharpProgramAsset).Assembly.GetType("UdonSharp.UdonSharpEditorCache");
        private static readonly PropertyInfo Job = typeof(UdonSharpCompilerV1).GetProperty("CurrentJob", BindingFlags.NonPublic | BindingFlags.Static);
        private static object Cache => CacheType.GetProperty("Instance").GetValue(null);
        internal static bool Busy => Job.GetValue(null) != null;

        static UdonDiagnostics()
        {
            AssemblyReloadEvents.beforeAssemblyReload += () => SessionState.SetBool(Prefix + "reload", true);
            SessionState.SetBool(Prefix + "reload", false);
            if (SessionState.GetString(Prefix + "pending", "") != "") EditorApplication.update += FinishImport;
        }

        internal static void Settled(string id, string state) => SessionState.SetString(Prefix + id + ".settled", state);

        private static int idleFrames;
        private static void FinishImport()
        {
            string pending = SessionState.GetString(Prefix + "pending", "");
            if (pending == "") { EditorApplication.update -= FinishImport; return; }
            var job = JObject.Parse(pending);
            string id = (string)job["id"];
            bool source = SessionState.GetBool(Prefix + id + ".source", false);
            bool stale = source && CompileErrorMonitor.CapturedAt == SessionState.GetString(Prefix + id + ".baseline", "");
            bool expired = EditorApplication.timeSinceStartup > (double)job["deadline"];
            if (!expired && (EditorApplication.isCompiling || EditorApplication.isUpdating || Busy || stale || ++idleFrames < 3)) return;
            EditorApplication.update -= FinishImport;
            SessionState.EraseString(Prefix + "pending");
            try
            {
                if (expired) throw new TimeoutException("SDK import not confirmed.");
                var scope = (JObject)job["scope"];
                if (!EditorUtility.scriptCompilationFailed && scope["compilePath"] != null && (bool?)job["dispatched"] != true)
                {
                    var script = AssetDatabase.LoadAssetAtPath<MonoScript>((string)scope["compilePath"]);
                    UdonSource.Require(script && script.GetClass() != null && typeof(UdonSharpBehaviour).IsAssignableFrom(script.GetClass()),
                        "The imported script has no UdonSharp class.");
                    var programs = UdonOperations.Programs();
                    UdonOperations.RequireSources(programs);
                    var program = programs.SingleOrDefault(p => p.sourceCsScript == script);
                    if (!program && (bool)scope["createProgram"])
                        program = UdonOperations.CreateProgram(script, (string)scope["programPath"], id);
                    UdonSource.Require(program, "Missing program after import.");
                    if (!Current(program) && !Busy && !(bool)CacheType.GetMethod("HasUdonSharpCompileError",
                        BindingFlags.NonPublic | BindingFlags.Instance).Invoke(Cache, null))
                        UdonSharpProgramAsset.CompileAllCsPrograms(true);
                    if (Busy)
                    {
                        job["dispatched"] = true;
                        idleFrames = 0;
                        SessionState.SetString(Prefix + "pending", job.ToString());
                        EditorApplication.update += FinishImport;
                        return;
                    }
                }
                if (!EditorUtility.scriptCompilationFailed) UdonOperations.SaveCompiledPrograms(scope);
                SessionState.SetString(Prefix + id + ".settled", "done");
            }
            catch (Exception ex) { SessionState.SetString(Prefix + id + ".settled", ex.Message); }
        }

        internal static void Begin(string path, string id, bool source, JObject scope)
        {
            SessionState.SetString(Prefix + path, id);
            SessionState.SetString(Prefix + id, path);
            SessionState.SetString(Prefix + id + ".baseline", source ? CompileErrorMonitor.CapturedAt : "");
            SessionState.SetBool(Prefix + id + ".source", source);
            SessionState.SetBool(Prefix + id + ".expectsProgram", scope?["compilePath"] != null);
            if (scope == null) return;
            idleFrames = 0;
            SessionState.SetString(Prefix + "pending", new JObject { ["id"] = id,
                ["deadline"] = EditorApplication.timeSinceStartup + 90, ["scope"] = scope }.ToString());
            EditorApplication.update -= FinishImport;
            EditorApplication.update += FinishImport;
        }

        internal static bool Known(string id, string path) => !string.IsNullOrEmpty(id)
            && SessionState.GetString(Prefix + id, "") == path;

        internal static bool Current(UdonSharpProgramAsset program)
        {
            return program && program.sourceCsScript && program.GetSerializedUdonProgramAsset()
                && !EditorApplication.isCompiling && !EditorUtility.scriptCompilationFailed && !Busy
                && string.IsNullOrEmpty(program.AssemblyError)
                && program.CompiledVersion == UdonSharpProgramVersion.CurrentVersion
                && !(bool)CacheType.GetMethod("HasUdonSharpCompileError", BindingFlags.NonPublic | BindingFlags.Instance).Invoke(Cache, null)
                && !(bool)CacheType.GetMethod("IsSourceFileDirty").Invoke(Cache, new object[] { program.sourceCsScript });
        }

        internal static void Pending(JObject result, string path, string id)
        {
            result["status"] = result["compilation"] = "pending";
            result["verified"] = false;
            result["jobId"] = id;
            result["nextAction"] = new JObject {
                ["tool"] = "vrcforge_get_udonsharp_diagnostics",
                ["arguments"] = new JObject { ["scriptPath"] = path, ["operationId"] = id }
            };
        }

        internal static JObject Read(string path, string requested)
        {
            var id = SessionState.GetString(Prefix + path, "");
            bool matched = !string.IsNullOrEmpty(id) && (string.IsNullOrEmpty(requested) || requested == id);
            bool source = matched && SessionState.GetBool(Prefix + id + ".source", false);
            bool fresh = source && CompileErrorMonitor.CaptureComplete
                && CompileErrorMonitor.CapturedAt != SessionState.GetString(Prefix + id + ".baseline", "");
            var errors = new JArray();
            var cache = Cache;
            var entries = (IEnumerable)CacheType.GetProperty("LastCompileDiagnostics",
                BindingFlags.NonPublic | BindingFlags.Instance).GetValue(cache);
            foreach (object entry in entries)
            {
                object Field(string name) => entry.GetType().GetField(name).GetValue(entry);
                errors.Add(new JObject { ["file"] = (string)Field("file"), ["message"] = (string)Field("message"),
                    ["line"] = string.IsNullOrEmpty((string)Field("file")) ? null : (int?)Field("line") + 1,
                    ["column"] = string.IsNullOrEmpty((string)Field("file")) ? null : (int?)Field("character") + 1,
                    ["severity"] = Field("severity").ToString() });
            }
            var script = AssetDatabase.LoadAssetAtPath<MonoScript>(path);
            var programs = UdonOperations.Programs().Where(p => script && p.sourceCsScript == script).ToArray();
            var state = !string.IsNullOrEmpty(requested) && !matched ? "unknown"
                : SessionState.GetBool(Prefix + "reload", false) ? "reloading"
                : EditorApplication.isCompiling ? "csharp_compiling"
                : fresh && EditorUtility.scriptCompilationFailed ? "error"
                : source && !fresh ? "queued"
                : Busy ? "compiling"
                : fresh && programs.Length == 0 && !SessionState.GetBool(Prefix + id + ".expectsProgram", false) ? "completed"
                : programs.Length == 1 && Current(programs[0]) ? "completed"
                : errors.Any(e => (string)e["severity"] == "Error" && ((string)e["file"] ?? string.Empty).Replace('\\','/').EndsWith(path, StringComparison.Ordinal))
                    ? "error" : "unknown";
            var result = new JObject { ["ok"] = true, ["scriptPath"] = path, ["scriptGuid"] = AssetDatabase.AssetPathToGUID(path),
                ["operationId"] = id, ["compilation"] = state,
                ["settlement"] = matched ? SessionState.GetString(Prefix + id + ".settled", "") : null,
                ["state"] = state, ["programCount"] = programs.Length, ["sourceWriteConfirmed"] = source,
                ["csharpCapturedAt"] = CompileErrorMonitor.CapturedAt, ["csharpCaptureChanged"] = fresh,
                ["csharp"] = fresh ? JArray.FromObject(CompileErrorMonitor.LoadEntries()) : null,
                ["lastSdkDiagnostics"] = errors, ["truncated"] = false };
            bool finished = state == "completed" || state == "error";
            if (matched && finished)
            {
                result["jobId"] = id;
                result["status"] = "completed";
            }
            if (source)
            {
                result["writeOccurred"] = true;
                result["compiler"] = programs.Length == 0 || EditorUtility.scriptCompilationFailed ? "csharp" : "udonsharp";
                result["verified"] = finished;
                if (!finished) Pending(result, path, id);
            }
            return result;
        }
    }
}
