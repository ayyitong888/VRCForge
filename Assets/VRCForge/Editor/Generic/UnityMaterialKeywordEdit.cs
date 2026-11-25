using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEngine;
using UnityEngine.Rendering;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    // Keyword-only mode of vrc_set_material_shader; not a separate command.
    public static class UnityMaterialKeywordEdit
    {
        public static object HandleCommand(JObject args)
        {
            string path = null, restorePath = null;
            JObject before = null;
            byte[] original = null;
            string dirtyMaterial = null;
            StableAssetEvidence owned = null;
            var started = false;
            var group = -1;
            try
            {
                foreach (var key in new[] { "assignments", "shaderName", "shaderAssetPath", "rendererPath", "rendererComponentId", "slotIndex", "targetShader", "propertyChanges", "renderQueue" })
                    if (args[key] != null) throw new InvalidOperationException("Keyword editing cannot be combined with " + key + ".");
                if (!MaterialShaderTool.MatchesCurrentProject(args["expectedProjectPath"]?.ToString()))
                    throw new InvalidOperationException("Expected project does not match the active Unity project.");
                path = args["materialAssetPath"]?.ToString();
                if (string.IsNullOrEmpty(path) || !path.StartsWith("Assets/", StringComparison.Ordinal) || !path.EndsWith(".mat", StringComparison.Ordinal) || path.Contains("\\") || path.Contains(":") || path.Split('/').Any(p => p == "." || p == ".." || p == ""))
                    throw new InvalidOperationException("One exact Assets/... .mat path is required.");
                var absolute = SceneObjectCopyCore.ToAbsoluteAssetPath(path);
                var target = AssetDatabase.LoadAssetAtPath<Material>(path);
                if (target == null || AssetDatabase.GetAssetPath(target) != path) throw new InvalidOperationException("Persistent material target was not found.");
                var visited = new HashSet<Material>();
                for (var chain = target; chain != null; chain = chain.parent)
                    if (!visited.Add(chain) || (chain.isVariant && chain.parent == null))
                        throw new InvalidOperationException("Material has an unresolved Variant chain.");
                if (target.isVariant || target.parent != null) throw new InvalidOperationException("Flatten the Material Variant before editing keywords.");
                if (target.shader == null) throw new InvalidOperationException("Material has no shader.");
                var rows = args["keywordChanges"] as JArray;
                if (rows == null || rows.Count < 1) throw new InvalidOperationException("keywordChanges requires at least one edit.");
                var names = new HashSet<string>(StringComparer.Ordinal);
                foreach (var token in rows)
                {
                    var row = token as JObject;
                    var name = row?["keyword"]?.Type == JTokenType.String ? row["keyword"].ToString() : null;
                    if (row == null || row.Count != 2 || string.IsNullOrEmpty(name) || name.Length > 256 || name.Trim() != name || row["enabled"]?.Type != JTokenType.Boolean || !names.Add(name))
                        throw new InvalidOperationException("Each keyword must have a unique exact name and boolean enabled value.");
                    if (!target.shader.keywordSpace.FindKeyword(name).isValid) throw new InvalidOperationException("Keyword is not declared by the current shader: " + name);
                }
                before = Evidence(path, target, true);
                var expectedState = (JObject)before["state"].DeepClone();
                var keywords = new HashSet<string>(target.shaderKeywords, StringComparer.Ordinal);
                foreach (var row in rows) { var name = row["keyword"].ToString(); if ((bool)row["enabled"]) keywords.Add(name); else keywords.Remove(name); }
                expectedState["keywords"] = new JArray(keywords.OrderBy(k => k, StringComparer.Ordinal));
                var changed = !JToken.DeepEquals(before["state"], expectedState);
                var preview = (bool?)args["preview"] ?? false;
                if (!preview && (bool?)args["saveAssets"] == false)
                    throw new InvalidOperationException("Keyword apply requires persistent saving.");
                if (!preview && !MatchesTarget(args["expectedKeywordEvidence"], before, names))
                    return VRCForgeToolResult.TargetChanged("Material, shader or selected keyword changed since preview.", "write_preflight");
                var payload = new JObject { ["schema"] = "vrcforge.material_keyword_edit.v1", ["ok"] = true, ["preview"] = preview,
                    ["verified"] = true, ["before"] = before.DeepClone(), ["after"] = expectedState, ["keywordChanges"] = rows.DeepClone(),
                    ["wouldChange"] = changed, ["mutationStarted"] = false, ["committed"] = false, ["commitState"] = "not_started", ["persistedReadback"] = false };
                if (preview) return VRCForgeToolResult.Completed("Keyword edit preview verified; no files changed.", payload);
                bool ReadSelectedKeywords(Material value) => rows.All(row =>
                    value.IsKeywordEnabled((string)row["keyword"]) == (bool)row["enabled"]);
                if (changed || !ReadPersistedMaterial(target, ReadSelectedKeywords))
                {
                    original = File.ReadAllBytes(absolute);
                    dirtyMaterial = MaterialShaderTool.CaptureDirtyMaterial(target);
                    Undo.IncrementCurrentGroup(); group = Undo.GetCurrentGroup();
                    Undo.SetCurrentGroupName("Edit VRCForge material keywords"); Undo.RegisterCompleteObjectUndo(target, "Edit VRCForge material keywords");
                    started = true;
                    foreach (var row in rows) target.SetKeyword(target.shader.keywordSpace.FindKeyword(row["keyword"].ToString()), (bool)row["enabled"]);
                    EditorUtility.SetDirty(target);
                    AssetDatabase.SaveAssetIfDirty(target);
                    owned = SceneObjectCopyCore.ReadStableAssetEvidence(path, "saved keyword ownership");
                    RequirePersistedMaterial(target);
                }
                if (started) AssetDatabase.ImportAsset(path, ImportAssetOptions.ForceSynchronousImport);
                target = AssetDatabase.LoadAssetAtPath<Material>(path);
                if (!ReadSelectedKeywords(target) || !ReadPersistedMaterial(target, ReadSelectedKeywords))
                    throw new InvalidOperationException("Selected keyword state did not survive material readback.");
                var readback = Evidence(path, target, true);
                if (!JToken.DeepEquals(readback["state"], expectedState) || readback["guid"].ToString() != before["guid"].ToString() || readback["metaDigest"].ToString() != before["metaDigest"].ToString())
                    throw new InvalidOperationException("Saved material keyword, property, or asset identity readback differs.");
                if (started) Undo.CollapseUndoOperations(group);
                payload["readback"] = readback; payload["persistedReadback"] = true; payload["mutationStarted"] = started;
                payload["savedPreviouslyDirtyTarget"] = !changed && started;
                payload["committed"] = true; payload["commitState"] = "committed";
                return VRCForgeToolResult.Completed(changed ? "Material keywords saved and independently verified." : "Material keywords already match; readback verified.", payload);
            }
            catch (Exception ex)
            {
                var restored = false;
                if (started)
                {
                    try
                    {
                        var current = SceneObjectCopyCore.ReadStableAssetEvidence(path, "keyword rollback identity");
                        if (current.Guid != before["guid"].ToString() || current.Meta.Digest != before["metaDigest"].ToString() || current.File.Digest != (owned == null ? before["fileDigest"].ToString() : owned.File.Digest)) throw new InvalidOperationException("Target identity changed; checkpoint recovery is required.");
                        Undo.FlushUndoRecordObjects(); Undo.RevertAllDownToGroup(group);
                        var absolute = SceneObjectCopyCore.ToAbsoluteAssetPath(path);
                        restorePath = absolute + ".vrcforge-restore-" + Guid.NewGuid().ToString("N") + ".tmp";
                        File.WriteAllBytes(restorePath, original); File.Replace(restorePath, absolute, null);
                        AssetDatabase.ImportAsset(path, ImportAssetOptions.ForceSynchronousImport);
                        var restoredMaterial = AssetDatabase.LoadAssetAtPath<Material>(path);
                        restored = MaterialShaderTool.RestoreDirtyMaterial(restoredMaterial, dirtyMaterial)
                            && JToken.DeepEquals(before, Evidence(path, restoredMaterial, true));
                    }
                    catch { restored = false; }
                    finally { if (restorePath != null && File.Exists(restorePath)) { try { File.Delete(restorePath); } catch { restored = false; } } }
                }
                return VRCForgeToolResult.FailedWithException("Material keyword edit rejected or failed: " + ex.Message,
                    ex,
                    new JObject {
                    ["schema"] = "vrcforge.material_keyword_edit.v1", ["ok"] = false, ["mutationStarted"] = started,
                    ["committed"] = started && !restored ? JValue.CreateNull() : new JValue(false),
                    ["commitState"] = !started ? "not_started" : restored ? "rolled_back" : "unknown",
                    ["restored"] = restored, ["checkpointRecoveryRequired"] = started && !restored });
            }
        }

        private static bool MatchesTarget(JToken preview, JObject current, IEnumerable<string> names)
        {
            if (!(preview?["state"]?["keywords"] is JArray prior)
                || !(current["state"]["keywords"] is JArray live)) return false;
            var shader = current["state"]["shader"];
            var boundShader = preview["state"]["shader"];
            return (string)preview["guid"] == (string)current["guid"]
                && (string)preview["materialAssetPath"] == (string)current["materialAssetPath"]
                && JToken.DeepEquals(boundShader?["guid"], shader["guid"])
                && JToken.DeepEquals(boundShader?["localId"], shader["localId"])
                && names.All(name => prior.Values<string>().Contains(name) == live.Values<string>().Contains(name));
        }

        // Unity may retain a material dirty flag after a successful targeted save.
        // Compare an independent disk deserialization; never clear dirty flags or
        // accept an unsaved value merely because the save API returned.
        internal static bool HasUnsavedChanges(Material material)
        {
            if (!EditorUtility.IsDirty(material)) return false;
            try { RequirePersistedMaterial(material); return false; }
            catch { return true; }
        }

        internal static void RequirePersistedMaterial(Material material)
        {
            ReadPersistedMaterial(material, disk =>
            {
                var memory = JObject.Parse(EditorJsonUtility.ToJson(material));
                var persisted = JObject.Parse(EditorJsonUtility.ToJson(disk));
                if (!JToken.DeepEquals(memory, persisted))
                    throw new InvalidOperationException(
                        "Material disk contents differ from memory after saving: "
                        + DescribeDifferences(memory, persisted));
                return true;
            });
        }

        internal static T ReadPersistedMaterial<T>(Material material, Func<Material, T> read)
        {
            var path = AssetDatabase.GetAssetPath(material);
            if (string.IsNullOrEmpty(path) || !AssetDatabase.IsMainAsset(material))
                throw new InvalidOperationException("Persistent main material required for disk readback.");
            // These deserialized objects belong only to this call. No file writes,
            // listener or shared cache; destroy only nonpersistent readback objects.
            var objects = UnityEditorInternal.InternalEditorUtility.LoadSerializedFileAndForget(path);
            try
            {
                if (objects == null || objects.Length != 1 || !(objects[0] is Material disk)
                    || EditorUtility.IsPersistent(disk))
                    throw new InvalidOperationException("Independent material disk readback is unavailable.");
                return read(disk);
            }
            finally
            {
                if (objects != null)
                    foreach (var obj in objects)
                        if (obj != null && !EditorUtility.IsPersistent(obj))
                            UnityEngine.Object.DestroyImmediate(obj);
            }
        }

        private static string DescribeDifferences(JToken memory, JToken persisted)
        {
            var differences = new List<string>();
            CollectDifferences(memory, persisted, "$", differences);
            return string.Join("; ", differences.Take(8));
        }

        private static void CollectDifferences(JToken memory, JToken persisted, string path, List<string> output)
        {
            if (output.Count >= 8) return;
            if (memory == null || persisted == null || memory.Type != persisted.Type)
            {
                output.Add(path + " memory=" + BoundedToken(memory) + " disk=" + BoundedToken(persisted));
                return;
            }
            var memoryObject = memory as JObject;
            var persistedObject = persisted as JObject;
            if (memoryObject != null && persistedObject != null)
            {
                foreach (var property in memoryObject.Properties().Select(item => item.Name)
                    .Union(persistedObject.Properties().Select(item => item.Name), StringComparer.Ordinal)
                    .OrderBy(item => item, StringComparer.Ordinal))
                {
                    CollectDifferences(memoryObject[property], persistedObject[property], path + "." + property, output);
                    if (output.Count >= 8) return;
                }
                return;
            }
            var memoryArray = memory as JArray;
            var persistedArray = persisted as JArray;
            if (memoryArray != null && persistedArray != null)
            {
                var count = Math.Max(memoryArray.Count, persistedArray.Count);
                for (var i = 0; i < count && output.Count < 8; i++)
                    CollectDifferences(i < memoryArray.Count ? memoryArray[i] : null,
                        i < persistedArray.Count ? persistedArray[i] : null, path + "[" + i + "]", output);
                return;
            }
            if (!JToken.DeepEquals(memory, persisted))
                output.Add(path + " memory=" + BoundedToken(memory) + " disk=" + BoundedToken(persisted));
        }

        private static string BoundedToken(JToken value)
        {
            if (value == null) return "<missing>";
            var text = value.ToString(Newtonsoft.Json.Formatting.None);
            return text.Length <= 256 ? text : text.Substring(0, 256) + "…";
        }

        private static JObject Identity(UnityEngine.Object obj, bool shader = false)
        {
            if (obj == null) return null;
            var path = AssetDatabase.GetAssetPath(obj);
            if (!AssetDatabase.TryGetGUIDAndLocalFileIdentifier(obj, out string guid, out long localId) || string.IsNullOrEmpty(guid))
                throw new InvalidOperationException("Shader or texture lacks persistent asset identity.");
            var result = new JObject { ["name"] = obj.name, ["path"] = path, ["guid"] = guid, ["localId"] = localId };
            if (shader) result["dependencyHash"] = AssetDatabase.GetAssetDependencyHash(path).ToString();
            return result;
        }

        internal static JObject Evidence(string path, Material material, bool allowDirty = false)
        {
            if (material == null || material.shader == null || (!allowDirty && HasUnsavedChanges(material))) throw new InvalidOperationException("Material readback is unavailable or dirty.");
            var evidence = SceneObjectCopyCore.ReadStableAssetEvidence(path, "material keyword evidence");
            var state = new JObject { ["shader"] = Identity(material.shader, true), ["isVariant"] = material.isVariant,
                ["parent"] = material.parent == null ? "" : AssetDatabase.GetAssetPath(material.parent), ["renderQueue"] = material.renderQueue,
                ["enableInstancing"] = material.enableInstancing, ["doubleSidedGI"] = material.doubleSidedGI,
                ["globalIlluminationFlags"] = (int)material.globalIlluminationFlags,
                ["keywords"] = new JArray(material.shaderKeywords.OrderBy(k => k, StringComparer.Ordinal)) };
            var properties = new JArray();
            for (var i = 0; i < material.shader.GetPropertyCount(); i++)
            {
                var name = material.shader.GetPropertyName(i); var type = material.shader.GetPropertyType(i);
                var row = new JObject { ["name"] = name, ["type"] = type.ToString() };
                if (type == ShaderPropertyType.Float || type == ShaderPropertyType.Range) row["value"] = material.GetFloat(name);
                else if (type == ShaderPropertyType.Int) row["value"] = material.GetInteger(name);
                else if (type == ShaderPropertyType.Color) { var v = material.GetColor(name); row["value"] = new JArray(v.r, v.g, v.b, v.a); }
                else if (type == ShaderPropertyType.Vector) { var v = material.GetVector(name); row["value"] = new JArray(v.x, v.y, v.z, v.w); }
                else if (type == ShaderPropertyType.Texture) { row["texture"] = Identity(material.GetTexture(name)); var s = material.GetTextureScale(name); var o = material.GetTextureOffset(name); row["scale"] = new JArray(s.x, s.y); row["offset"] = new JArray(o.x, o.y); }
                properties.Add(row);
            }
            state["properties"] = properties;
            // Serialize and parse once so Unity float JValues use the same JSON numeric
            // representation after the MCP transport round trip (DeepEquals remains strict).
            var serialized = new JObject { ["materialAssetPath"] = path, ["guid"] = evidence.Guid, ["fileDigest"] = evidence.File.Digest, ["metaDigest"] = evidence.Meta.Digest, ["state"] = state };
            return JObject.Parse(serialized.ToString(Newtonsoft.Json.Formatting.None));
        }
    }
}
