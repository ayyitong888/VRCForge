using System;
using System.IO;
using System.Collections.Generic;
using System.Linq;
using Newtonsoft.Json.Linq;
using UdonSharp;
using UdonSharpEditor;
using UnityEditor;
using UnityEngine;
using VRCForge.Core.MCP;
using static VRCForge.Editor.UdonSource;

namespace VRCForge.Editor
{
    internal static class UdonOperations
    {
        internal static UdonSharpProgramAsset[] Programs() => AssetDatabase.FindAssets("t:UdonSharpProgramAsset")
            .Select(g => AssetDatabase.LoadAssetAtPath<UdonSharpProgramAsset>(AssetDatabase.GUIDToAssetPath(g)))
            .Where(p => p).OrderBy(p => AssetDatabase.GetAssetPath(p), StringComparer.Ordinal).ToArray();

        internal static void RequireSources(UdonSharpProgramAsset[] programs)
        {
            var orphans = programs.Where(p => !p.sourceCsScript).Select(p => AssetDatabase.GetAssetPath(p)).ToArray();
            Require(orphans.Length == 0, "Programs missing source: " + string.Join(", ", orphans));
        }

        internal static void SaveCompiledPrograms(JObject scope)
        {
            var files = new HashSet<string>(scope["existing"].Values<string>().Concat(scope["absent"].Values<string>()));
            foreach (var program in Programs().Where(p => files.Contains(AssetDatabase.GetAssetPath(p))))
            {
                AssetDatabase.SaveAssetIfDirty(program);
                var serialized = program.GetSerializedUdonProgramAsset();
                if (serialized && AssetDatabase.GetAssetPath(serialized) == "Assets/SerializedUdonPrograms/"
                    + AssetDatabase.AssetPathToGUID(AssetDatabase.GetAssetPath(program)) + ".asset")
                    AssetDatabase.SaveAssetIfDirty(serialized);
            }
        }

        private static JObject ProgramInfo(UdonSharpProgramAsset p)
        {
            string path = AssetDatabase.GetAssetPath(p);
            return new JObject { ["path"] = path, ["guid"] = AssetDatabase.AssetPathToGUID(path),
                ["syncMode"] = p.behaviourSyncMode.ToString(), ["compiled"] = UdonDiagnostics.Current(p),
                ["serializedPath"] = AssetDatabase.GetAssetPath(p.GetSerializedUdonProgramAsset()) };
        }

        private static JObject Scope(string path, string programPath, GameObject go, bool source,
            bool ensure, UdonSharpProgramAsset[] programs, string newGuid, JArray skipped)
        {
            var files = new SortedSet<string>(StringComparer.Ordinal);
            var dirs = new SortedSet<string>(StringComparer.Ordinal);
            void Asset(string file)
            {
                files.Add(file);
                files.Add(file + ".meta");
            }
            if (go) return new JObject { ["scenePath"] = go.scene.path, ["project"] = Directory.GetCurrentDirectory(),
                ["scriptGuid"] = AssetDatabase.AssetPathToGUID(path), ["programPath"] = programPath };
            if (ensure && newGuid == null) Asset(programPath);
            else
            {
                if (source)
                {
                    Asset(path);
                    foreach (var parent in MissingFolders(path)) dirs.Add(parent);
                }
                const string folder = "Assets/SerializedUdonPrograms";
                if (newGuid != null)
                {
                    string destination = folder + "/" + newGuid + ".asset";
                    Require(string.IsNullOrEmpty(AssetDatabase.GUIDToAssetPath(newGuid)) && !File.Exists(destination)
                        && !File.Exists(destination + ".meta"), "New program GUID conflict.");
                    Asset(programPath);
                    Asset(destination);
                }
                bool needsSerializedFolder = newGuid != null;
                foreach (var p in programs)
                {
                    string file = AssetDatabase.GetAssetPath(p);
                    string guid = AssetDatabase.AssetPathToGUID(file);
                    string serialized = folder + "/" + guid + ".asset";
                    string problem = null;
                    if (!(file.StartsWith("Assets/", StringComparison.Ordinal) || file.StartsWith("Packages/", StringComparison.Ordinal))
                        || !File.Exists(file) || !File.Exists(file + ".meta") || string.IsNullOrEmpty(guid))
                        problem = "SDK program must have a local checkpointable path.";
                    else
                    {
                        var existing = p.GetSerializedUdonProgramAsset();
                        if (existing ? existing.name != guid || AssetDatabase.GetAssetPath(existing) != serialized
                            : File.Exists(serialized) || File.Exists(serialized + ".meta"))
                            problem = "Conflicting serialized program ownership.";
                    }
                    if (problem != null)
                    {
                        Require(file != programPath, problem + " " + file);
                        skipped.Add(new JObject { ["path"] = file, ["reason"] = problem });
                        continue;
                    }
                    needsSerializedFolder = true;
                    Asset(file);
                    Asset(serialized);
                }
                if (needsSerializedFolder && !Directory.Exists(folder)) dirs.Add(folder);
                foreach (var dir in dirs) files.Add(dir + ".meta");
            }
            return new JObject { ["existing"] = new JArray(files.Where(File.Exists)),
                ["absent"] = new JArray(files.Where(f => !File.Exists(f))), ["directories"] = new JArray(dirs),
                ["project"] = Directory.GetCurrentDirectory(), ["scriptGuid"] = AssetDatabase.AssetPathToGUID(path),
                ["programPath"] = programPath, ["sourceBefore"] = source && File.Exists(path) ? File.ReadAllText(path) : "" };
        }

        internal static UdonSharpProgramAsset CreateProgram(MonoScript script, string path, string guid)
        {
            Require(!File.Exists(path) && !File.Exists(path + ".meta") && !AssetDatabase.LoadMainAssetAtPath(path),
                "Program destination already exists.");
            var asset = ScriptableObject.CreateInstance<UdonSharpProgramAsset>();
            asset.sourceCsScript = script;
            asset.name = Path.GetFileNameWithoutExtension(path);
            asset.ScriptVersion = UdonSharpProgramVersion.CurrentVersion;
            // Reserve the program GUID in the approved scope before import. CreateAsset
            // allocates its own GUID, making the SDK output unknowable at checkpoint time.
            string temp = path + "." + guid + "~";
            bool created = false, meta = false;
            try
            {
                UnityEditorInternal.InternalEditorUtility.SaveToSerializedFileAndForget(new UnityEngine.Object[] { asset }, temp, true);
                File.Move(temp, path);
                created = true;
                using (var writer = new StreamWriter(new FileStream(path + ".meta", FileMode.CreateNew)))
                {
                    meta = true;
                    writer.Write("fileFormatVersion: 2\nguid: " + guid + "\nNativeFormatImporter:\n  mainObjectFileID: 1\n");
                }
                AssetDatabase.ImportAsset(path, ImportAssetOptions.ForceSynchronousImport);
                var actual = AssetDatabase.LoadAssetAtPath<UdonSharpProgramAsset>(path);
                Require(actual && actual.sourceCsScript == script && AssetDatabase.AssetPathToGUID(path) == guid,
                    "Program creation failed readback.");
                return actual;
            }
            catch
            {
                if (created) File.Delete(path);
                if (meta) File.Delete(path + ".meta");
                throw;
            }
            finally
            {
                UnityEngine.Object.DestroyImmediate(asset);
                if (File.Exists(temp)) File.Delete(temp);
            }
        }

        internal static object Run(string tool, JObject args)
        {
            var result = new JObject { ["ok"] = true, ["changed"] = false, ["executed"] = false };
            try
            {
                string id = (string)args["operationId"];
                string path = (string)args["scriptPath"];
                bool variable = tool == SetUdonsharpVariableTool.ToolName;
                bool bind = tool == BindUdonsharpTool.ToolName;
                bool source = tool == WriteUdonsharpSourceTool.ToolName;
                bool ensure = tool == EnsureUdonsharpProgramTool.ToolName;
                bool compile = tool == CompileUdonsharpTool.ToolName;
                bool preview = (bool?)args["preview"] ?? true;
                var proxy = args["behaviourId"] == null ? null : UdonScene.Proxy((string)args["behaviourId"]);
                if (proxy && !bind) path = AssetDatabase.GetAssetPath(MonoScript.FromMonoBehaviour(proxy));
                PathCheck(path);
                if (tool == GetUdonsharpDiagnosticsTool.ToolName || (!preview && (compile || source || ensure) && UdonDiagnostics.Known(id, path)))
                    return VRCForgeToolResult.Completed("UdonSharp diagnostics.", UdonDiagnostics.Read(path, id));
                var script = AssetDatabase.LoadAssetAtPath<MonoScript>(path);
                string guid = AssetDatabase.AssetPathToGUID(path);
                var programs = Programs();
                var candidates = programs.Where(p => script && p.sourceCsScript == script).ToArray();
                result["scriptPath"] = path;
                result["scriptGuid"] = guid;
                result["programs"] = new JArray(candidates.Select(ProgramInfo));
                if (tool == InspectUdonsharpTool.ToolName)
                {
                    result["source"] = File.Exists(path) ? File.ReadAllText(path) : null;
                    result["imported"] = script != null;
                    result["classLoaded"] = script && script.GetClass() != null;
                    result["loadedScenesOnly"] = true;
                    result["truncated"] = false;
                    result["bindings"] = new JArray(Resources.FindObjectsOfTypeAll<UdonSharpBehaviour>()
                        .Where(b => b && b.gameObject.scene.isLoaded && (proxy ? b == proxy : script && MonoScript.FromMonoBehaviour(b) == script))
                        .Select(UdonScene.Describe));
                    return VRCForgeToolResult.Completed("UdonSharp inspection.", result);
                }
                Require(!EditorApplication.isPlayingOrWillChangePlaymode && !EditorApplication.isCompiling && !UdonDiagnostics.Busy,
                    "Editor must be idle.");
                Require(Guid.TryParseExact(id, "N", out _), "Missing operation identity.");
                result["operationId"] = id;
                bool writeAndCompile = source && (string)args["operation"] == "write_and_compile";
                bool create = source && ((string)args["operation"] == "create" || (writeAndCompile && args["scriptGuid"] == null));
                if (create) Require(!File.Exists(path) && !File.Exists(path + ".meta") && !script, "Script destination exists.");
                else if (!variable) Require(File.Exists(path) && !string.IsNullOrEmpty(guid)
                    && guid == (string)args["scriptGuid"], "Script identity changed.");
                if (source)
                {
                    Require(create || writeAndCompile || (string)args["operation"] == "update", "Expected create or update.");
                }
                else Require(script && script.GetClass() != null && typeof(UdonSharpBehaviour).IsAssignableFrom(script.GetClass()),
                    "A loaded UdonSharp script is required.");
                Require(candidates.Length <= 1, "Conflicting programs. Inspect candidates.");
                var program = candidates.SingleOrDefault();
                string programPath = program ? AssetDatabase.GetAssetPath(program) : Path.ChangeExtension(path, ".asset");
                if (ensure) Require(programPath.StartsWith("Assets/", StringComparison.Ordinal), "Program is package-owned.");
                if (ensure && !program) Require(!File.Exists(programPath) && !File.Exists(programPath + ".meta"), "Program destination exists.");
                var go = bind ? UdonScene.Resolve((string)args["objectId"]) as GameObject : variable && proxy ? proxy.gameObject : null;
                if (bind || variable) Require(go && program && (!bind || AssetDatabase.AssetPathToGUID(programPath) == (string)args["programGuid"]),
                    "Missing or mismatched binding target.");
                if (compile) Require(program && !EditorUtility.scriptCompilationFailed, "Ensure a program and resolve C# errors first.");
                var skipped = new JArray();
                if (compile || writeAndCompile)
                    RequireSources(programs);
                var scope = Scope(path, programPath, go, source, ensure, programs, (ensure || writeAndCompile) && !program ? id : null, skipped);
                if (writeAndCompile)
                {
                    Require(program || (!File.Exists(programPath) && !File.Exists(programPath + ".meta")), "Program destination exists.");
                    scope["compilePath"] = path;
                    scope["createProgram"] = !program;
                }
                result["scope"] = scope;
                result["skippedPrograms"] = skipped;
                if (preview && source) result["beforeSource"] = (string)scope["sourceBefore"] ?? "";
                if (!preview)
                {
                    var approved = args["scope"] as JObject;
                    Require(approved != null, "Missing approved scope.");
                    var changed = scope.Properties().Where(p => !JToken.DeepEquals(approved[p.Name], p.Value))
                        .Select(p => p.Name).ToArray();
                    Require(changed.Length == 0, "Approved scope changed: " + string.Join(", ", changed));
                }
                result["mutationStarted"] = false;
                if (go) UdonScene.Apply(args, result, go, proxy, program, variable, preview);
                if (preview) return VRCForgeToolResult.Completed("UdonSharp preview.", result);
                result["executed"] = true;
                if (source)
                {
                    result["mutationStarted"] = true;
                    result["source"] = Write(path, (string)args["source"], create ? null : (string)scope["sourceBefore"]);
                    result["changed"] = true;
                    UdonDiagnostics.Begin(path, id, true, scope);
                    try
                    {
                        AssetDatabase.ImportAsset(path, ImportAssetOptions.ForceSynchronousImport);
                        result["scriptGuid"] = AssetDatabase.AssetPathToGUID(path);
                        var imported = AssetDatabase.LoadAssetAtPath<MonoScript>(path);
                        result["imported"] = imported != null;
                        if (writeAndCompile && !program && imported)
                            CreateProgram(imported, programPath, id);
                    }
                    catch (Exception e) { result["importError"] = e.Message; }
                    result["writeOccurred"] = true;
                    result["sourceWriteConfirmed"] = true;
                    result["settling"] = true;
                    UdonDiagnostics.Pending(result, path, id);
                }
                if (ensure)
                {
                    if (!program)
                    {
                        result["mutationStarted"] = true;
                        program = CreateProgram(script, programPath, id);
                        result["changed"] = true;
                        result["settling"] = true;
                        UdonDiagnostics.Begin(path, id, false, scope);
                    }
                    result["program"] = ProgramInfo(program);
                }
                if (compile)
                {
                    UdonDiagnostics.Begin(path, id, false, null);
                    if (!UdonDiagnostics.Current(program))
                    {
                        result["mutationStarted"] = true;
                        UdonSharpProgramAsset.CompileAllCsPrograms(true);
                        result["changed"] = UdonDiagnostics.Current(program);
                        if (UdonDiagnostics.Busy)
                        {
                            UdonDiagnostics.Begin(path, id, false, scope);
                            result["settling"] = true;
                        }
                    }
                    if ((bool)result["changed"]) SaveCompiledPrograms(scope);
                    result["diagnostics"] = UdonDiagnostics.Read(path, id);
                    result["compilation"] = (string)result["diagnostics"]["state"];
                }
                return VRCForgeToolResult.Completed("UdonSharp operation.", result);
            }
            catch (Exception ex)
            {
                if ((bool?)result["mutationStarted"] == true)
                {
                    result["executed"] = true;
                    result["changed"] = null;
                    result["commitState"] = "unknown";
                }
                result["ok"] = false;
                result["error"] = ex.Message;
                return VRCForgeToolResult.Failed(ex.Message, result);
            }
        }
    }
}
