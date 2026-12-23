using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Security.Cryptography;
using System.Text;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEngine;
using UnityEngine.SceneManagement;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    [VRCForgeCommand(toolId: "vrc_get_execution_targets", Summary = "Read-only: discover current Unity project, Core, scene, Avatar, object, and component identities for a fail-closed ExecutionTarget.", Access = VRCForgeCommandAccess.ReadOnly)]
    public static class ExecutionTargetInspector
    {
        public const string ToolName = "vrc_get_execution_targets";
        private const string Schema = "vrcforge.execution_target.v1";
        private const string AvatarDescriptorTypeName = "VRC.SDK3.Avatars.Components.VRCAvatarDescriptor";

        public sealed class Parameters
        {
            [VRCForgeInput("Identity scope: project, scene, avatar, object, or component.", IsRequired = false, DefaultLiteral = "project")] public string scope { get; set; } = "project";
            [VRCForgeInput("Search loaded scene objects or components without an Avatar.", IsRequired = false)] public bool sceneSearch { get; set; }
            [VRCForgeInput("Exact loaded scene asset path.", IsRequired = false)] public string scenePath { get; set; }
            [VRCForgeInput("Exact direct parent ID.", IsRequired = false)] public string parentGlobalObjectId { get; set; }
            [VRCForgeInput("Exact GameObject name.", IsRequired = false)] public string name { get; set; }
            [VRCForgeInput("Exact Avatar GlobalObjectId, when already known.", IsRequired = false)] public string avatarGlobalObjectId { get; set; }
            [VRCForgeInput("Exact object GlobalObjectId, when already known.", IsRequired = false)] public string objectGlobalObjectId { get; set; }
            [VRCForgeInput("Exact component GlobalObjectId, when already known.", IsRequired = false)] public string componentGlobalObjectId { get; set; }
            [VRCForgeInput("Expected fully qualified component type, when already known.", IsRequired = false)] public string componentType { get; set; }
            [VRCForgeInput("Zero-based component candidate offset for bounded Avatar discovery.", IsRequired = false, DefaultLiteral = "0")] public int? offset { get; set; } = 0;
            [VRCForgeInput("Maximum component candidates returned for bounded Avatar discovery.", IsRequired = false, DefaultLiteral = "50")] public int? maxItems { get; set; } = 50;
        }

        public static object HandleCommand(JObject @params)
        {
            try
            {
                var parameters = (@params ?? new JObject()).ToObject<Parameters>() ?? new Parameters();
                var scope = NormalizeScope(parameters.scope);
                var root = GetProjectRoot();
                var project = new JObject { ["root"] = root, ["projectId"] = VRCForgeMcpCoreServer.CurrentProjectId };
                var editor = new JObject { ["unityPid"] = System.Diagnostics.Process.GetCurrentProcess().Id, ["processStartTime"] = CurrentProcessStartTime(), ["coreInstanceId"] = GetCoreInstanceId() };
                if (scope == "project") return VRCForgeToolResult.Completed("Execution target discovered.", BuildTarget(scope, project, editor, null, null, null, null));
                var search = parameters.sceneSearch || !string.IsNullOrEmpty(parameters.name)
                    || !string.IsNullOrEmpty(parameters.parentGlobalObjectId)
                    || (!string.IsNullOrEmpty(parameters.scenePath) && scope != "scene" && string.IsNullOrEmpty(parameters.objectGlobalObjectId));
                var activeScene = string.IsNullOrEmpty(parameters.scenePath)
                    ? SceneManager.GetActiveScene() : SceneManager.GetSceneByPath(parameters.scenePath);
                if (!search && scope != "scene" && activeScene != SceneManager.GetActiveScene())
                    return VRCForgeToolResult.Failed("Exact identity binding requires the active scene.");
                var scene = BuildScene(activeScene);
                if (scene == null) return VRCForgeToolResult.FailedWithCode("execution_target_scene_unavailable", "The current Unity scene is not loaded.", BuildDiscovery(project, editor, scope, null));
                if (search) return SearchScene(parameters, scope, activeScene, project, editor, scene);
                if (scope == "scene") return VRCForgeToolResult.Completed("Execution target discovered.", BuildTarget(scope, project, editor, scene, null, null, null));
                if (scope == "component"
                    && string.IsNullOrWhiteSpace(parameters.objectGlobalObjectId)
                    && string.IsNullOrWhiteSpace(parameters.avatarGlobalObjectId))
                    return VRCForgeToolResult.FailedWithCode("execution_target_avatar_required", "An exact Avatar GlobalObjectId is required for Avatar-scoped component discovery.", BuildDiscovery(project, editor, scope, null));
                if (parameters.offset.HasValue && parameters.offset.Value < 0)
                    return VRCForgeToolResult.FailedWithCode("execution_target_paging_invalid", "offset must be greater than or equal to 0.", BuildDiscovery(project, editor, scope, null));
                if (parameters.maxItems.HasValue && (parameters.maxItems.Value < 1 || parameters.maxItems.Value > 128))
                    return VRCForgeToolResult.FailedWithCode("execution_target_paging_invalid", "maxItems must be between 1 and 128.", BuildDiscovery(project, editor, scope, null));
                var avatars = DiscoverAvatars(activeScene);
                var avatar = ResolveAvatar(avatars, parameters.avatarGlobalObjectId, parameters.objectGlobalObjectId, parameters.componentGlobalObjectId);
                if ((scope == "object" || scope == "component")
                    && !string.IsNullOrWhiteSpace(parameters.objectGlobalObjectId)
                    && !string.IsNullOrWhiteSpace(parameters.avatarGlobalObjectId)
                    && (avatar == null || ResolveObject(parameters.objectGlobalObjectId, avatar) == null))
                    return VRCForgeToolResult.FailedWithCode("execution_target_avatar_unavailable", "The exact object is not under the explicitly requested Avatar.", BuildDiscovery(project, editor, scope, null));
                if ((avatar == null || ResolveObject(parameters.objectGlobalObjectId, avatar) == null)
                    && (scope == "object" || scope == "component")
                    && !string.IsNullOrWhiteSpace(parameters.objectGlobalObjectId))
                {
                    var standaloneObject = ResolveGameObject(parameters.objectGlobalObjectId);
                    if (standaloneObject == null || standaloneObject.scene != SceneManager.GetActiveScene())
                        return VRCForgeToolResult.FailedWithCode("execution_target_object_unavailable", "The exact scene GameObject GlobalObjectId is not present in the active scene.", BuildDiscovery(project, editor, scope, null));
                    if (scope == "object") return VRCForgeToolResult.Completed("Execution target discovered.", BuildTarget(scope, project, editor, scene, null, DescribeGameObject(standaloneObject), null));
                    var standaloneComponent = ResolveComponent(parameters.componentGlobalObjectId, parameters.componentType, standaloneObject);
                    if (standaloneComponent == null)
                        return VRCForgeToolResult.FailedWithCode("execution_target_component_unavailable", "An exact component GlobalObjectId on the object is required.", BuildDiscovery(project, editor, scope, null));
                    return VRCForgeToolResult.Completed("Execution target discovered.", BuildTarget(scope, project, editor, scene, null, DescribeGameObject(standaloneObject), DescribeComponent(standaloneComponent)));
                }
                if (avatar == null)
                {
                    if (!string.IsNullOrWhiteSpace(parameters.avatarGlobalObjectId))
                        return VRCForgeToolResult.FailedWithCode("execution_target_avatar_unavailable", "The exact Avatar GlobalObjectId is not present in the current scene.", BuildDiscovery(project, editor, scope, null));
                    return VRCForgeToolResult.Completed("Avatar candidates discovered.", BuildDiscovery(project, editor, scope, avatars.Select(item => BuildTarget(scope, project, editor, scene, item, null, null)).ToList()));
                }
                if (scope == "avatar") return VRCForgeToolResult.Completed("Execution target discovered.", BuildTarget(scope, project, editor, scene, avatar, null, null));
                if (scope == "component" && string.IsNullOrWhiteSpace(parameters.objectGlobalObjectId))
                {
                    if (string.IsNullOrWhiteSpace(parameters.componentType))
                        return VRCForgeToolResult.FailedWithCode("execution_target_component_type_required", "componentType is required for Avatar-scoped component discovery.", BuildDiscovery(project, editor, scope, null));
                    var componentType = FindType(parameters.componentType);
                    if (componentType == null)
                        return VRCForgeToolResult.FailedWithCode("execution_target_component_type_unavailable", "The requested component type is unavailable in the running Unity domain.", BuildDiscovery(project, editor, scope, null));
                    var allComponents = DiscoverComponents(avatar, componentType, parameters.componentType);
                    var offset = Math.Max(0, parameters.offset ?? 0);
                    var maxItems = Math.Max(1, Math.Min(parameters.maxItems ?? 50, 128));
                    var page = allComponents.Skip(offset).Take(maxItems).ToList();
                    var targets = page.Select(component => BuildTarget(scope, project, editor, scene, avatar, DescribeGameObject(component.gameObject), DescribeComponent(component))).ToList();
                    var discovery = BuildDiscovery(project, editor, scope, targets);
                    discovery["scene"] = scene;
                    discovery["avatar"] = avatar;
                    discovery["componentType"] = parameters.componentType;
                    discovery["offset"] = offset;
                    discovery["limit"] = maxItems;
                    discovery["totalCandidateCount"] = allComponents.Count;
                    discovery["returnedCount"] = targets.Count;
                    discovery["hasMore"] = offset + targets.Count < allComponents.Count;
                    discovery["complete"] = offset + targets.Count >= allComponents.Count;
                    discovery["candidateSetHash"] = ComputeCandidateSetHash(allComponents);
                    discovery["nextOffset"] = offset + targets.Count < allComponents.Count
                        ? new JValue(offset + targets.Count)
                        : JValue.CreateNull();
                    return VRCForgeToolResult.Completed("Avatar component targets discovered.", discovery);
                }
                var targetObject = ResolveObject(parameters.objectGlobalObjectId, avatar);
                if (targetObject == null) return VRCForgeToolResult.FailedWithCode("execution_target_object_unavailable", "An exact object GlobalObjectId under the Avatar is required.", BuildDiscovery(project, editor, scope, null));
                if (scope == "object") return VRCForgeToolResult.Completed("Execution target discovered.", BuildTarget(scope, project, editor, scene, avatar, DescribeGameObject(targetObject), null));
                var component = ResolveComponent(parameters.componentGlobalObjectId, parameters.componentType, targetObject);
                if (component == null) return VRCForgeToolResult.FailedWithCode("execution_target_component_unavailable", "An exact component GlobalObjectId on the object is required.", BuildDiscovery(project, editor, scope, null));
                return VRCForgeToolResult.Completed("Execution target discovered.", BuildTarget(scope, project, editor, scene, avatar, DescribeGameObject(targetObject), DescribeComponent(component)));
            }
            catch (Exception exception) { return VRCForgeToolResult.FailedWithException("execution_target_discovery_failed", "Execution target discovery failed: " + exception.Message, exception); }
        }

        private static object SearchScene(Parameters p, string scope, Scene selected, JObject project, JObject editor, JObject scene)
        {
            if ((scope != "object" && scope != "component") || !string.IsNullOrEmpty(p.avatarGlobalObjectId)
                || !string.IsNullOrEmpty(p.objectGlobalObjectId) || !string.IsNullOrEmpty(p.componentGlobalObjectId))
                return VRCForgeToolResult.Failed("Scene search requires object or component scope without exact target IDs.");
            var offset = p.offset ?? 0;
            var limit = p.maxItems ?? 50;
            if (offset < 0 || limit < 1 || limit > 128) return VRCForgeToolResult.Failed("Invalid scene search page.");
            var parent = string.IsNullOrEmpty(p.parentGlobalObjectId) ? null : ResolveGameObject(p.parentGlobalObjectId);
            if (!string.IsNullOrEmpty(p.parentGlobalObjectId) && (parent == null || parent.scene != selected))
                return VRCForgeToolResult.Failed("Parent is unavailable in the selected scene.");
            var targets = new List<JObject>();
            var observations = new JArray();
            int total = 0, missingScripts = 0;
            foreach (var root in selected.GetRootGameObjects())
            foreach (var transform in root.GetComponentsInChildren<Transform>(true))
            {
                var go = transform.gameObject;
                if (parent != null && transform.parent != parent.transform) continue;
                if (!string.IsNullOrEmpty(p.name) && go.name != p.name) continue;
                var components = go.GetComponents<Component>();
                missingScripts += components.Count(c => c == null);
                foreach (var c in components)
                {
                    if (c == null || (!string.IsNullOrEmpty(p.componentType) && c.GetType().FullName != p.componentType)) continue;
                    if (total++ >= offset && targets.Count < limit)
                    {
                        var obj = DescribeGameObject(go);
                        // Checkpoints compare identity groups exactly. Keep changing scene facts outside the binding.
                        var facts = new JObject { ["globalObjectId"] = obj.Value<string>("globalObjectId") };
                        observations.Add(facts);
                        facts["layer"] = go.layer;
                        facts["layerName"] = LayerMask.LayerToName(go.layer);
                        facts["components"] = new JArray(components.Where(item => item != null).Select(DescribeComponent));
                        var renderer = go.GetComponent<Renderer>();
                        var collider = go.GetComponent<Collider>();
                        Bounds? bounds = renderer != null ? renderer.bounds :
                            collider != null && collider.enabled && go.activeInHierarchy ? collider.bounds : (Bounds?)null;
                        if (bounds.HasValue)
                        {
                            var b = bounds.Value;
                            facts["bounds"] = new JObject {
                                ["center"] = new JArray(b.center.x, b.center.y, b.center.z),
                                ["size"] = new JArray(b.size.x, b.size.y, b.size.z) };
                        }
                        var avatarRoot = FindAvatarRoot(transform);
                        targets.Add(BuildTarget(scope, project, editor, scene,
                            avatarRoot == null ? null : DescribeGameObject(avatarRoot), obj,
                            scope == "component" ? DescribeComponent(c) : null));
                    }
                    if (scope == "object") break;
                }
            }
            var result = BuildDiscovery(project, editor, scope, targets);
            result["scene"] = scene;
            result["offset"] = offset;
            result["limit"] = limit;
            result["totalCandidateCount"] = result["resolutionCandidateCount"] = total;
            result["ambiguous"] = total != 1;
            result["returnedCount"] = targets.Count;
            result["observations"] = observations;
            result["missingScriptCount"] = missingScripts;
            var more = offset < total - targets.Count;
            result["hasMore"] = result["truncated"] = more;
            result["complete"] = !more && missingScripts == 0;
            result["nextOffset"] = more ? new JValue(offset + targets.Count) : JValue.CreateNull();
            result["layers"] = new JArray(Enumerable.Range(0, 32).Select(i =>
                new JObject { ["index"] = i, ["name"] = LayerMask.LayerToName(i) }));
            return VRCForgeToolResult.Completed("Scene targets discovered.", result);
        }

        private static JObject BuildDiscovery(JObject project, JObject editor, string scope, IList<JObject> candidates)
        {
            return new JObject { ["schema"] = Schema, ["scope"] = scope, ["project"] = project, ["editor"] = editor, ["ambiguous"] = candidates != null && candidates.Count != 1, ["resolutionCandidateCount"] = candidates == null ? 0 : candidates.Count, ["targets"] = candidates == null ? new JArray() : new JArray(candidates) };
        }

        private static List<Component> DiscoverComponents(JObject avatar, Type componentType, string expectedType)
        {
            var root = ResolveGameObject(avatar.Value<string>("globalObjectId"));
            if (root == null) return new List<Component>();
            return root.GetComponentsInChildren(componentType, true)
                .OfType<Component>()
                .Where(component => component != null
                    && component.gameObject != null
                    && component.gameObject.scene == SceneManager.GetActiveScene()
                    && string.Equals(component.GetType().FullName, expectedType, StringComparison.Ordinal))
                .OrderBy(component => HierarchyPath(component.transform), StringComparer.Ordinal)
                .ThenBy(component => component.GetType().FullName, StringComparer.Ordinal)
                .ThenBy(component => GlobalObjectId.GetGlobalObjectIdSlow(component).ToString(), StringComparer.Ordinal)
                .ToList();
        }

        private static string ComputeCandidateSetHash(IEnumerable<Component> components)
        {
            using (var sha = SHA256.Create())
            {
                var value = string.Join("\n", components.Select(component => GlobalObjectId.GetGlobalObjectIdSlow(component).ToString()));
                return Hex(sha.ComputeHash(Encoding.UTF8.GetBytes(value)));
            }
        }

        private static JObject BuildTarget(string scope, JObject project, JObject editor, JObject scene, JObject avatar, JObject targetObject, JObject component)
        {
            var result = BuildDiscovery(project, editor, scope, new List<JObject>()) as JObject;
            result["ambiguous"] = false; result["resolutionCandidateCount"] = 1; result["scene"] = scene == null ? JValue.CreateNull() : scene;
            if (avatar != null) result["avatar"] = avatar; if (targetObject != null) result["object"] = targetObject; if (component != null) result["component"] = component;
            result["namespace"] = BuildNamespace(result); result.Remove("targets"); return result;
        }

        private static string BuildNamespace(JObject target)
        {
            var value = "vrcforge://projects/" + target["project"]["projectId"];
            var scene = target["scene"] as JObject; var avatar = target["avatar"] as JObject; var targetObject = target["object"] as JObject; var component = target["component"] as JObject;
            if (scene != null) value += "/scenes/" + scene["guid"]; if (avatar != null) value += "/avatars/" + avatar["globalObjectId"]; if (targetObject != null) value += "/objects/" + targetObject["globalObjectId"]; if (component != null) value += "/components/" + component["globalObjectId"]; return value;
        }

        private static JObject BuildScene(Scene scene)
        {
            if (!scene.IsValid() || !scene.isLoaded) return null;
            if (string.IsNullOrWhiteSpace(scene.path))
            {
                var untitledId = "untitled:" + scene.handle.ToString(CultureInfo.InvariantCulture);
                return new JObject
                {
                    ["assetPath"] = "",
                    ["absolutePath"] = "",
                    ["guid"] = untitledId,
                    ["name"] = string.IsNullOrWhiteSpace(scene.name) ? "Untitled" : scene.name,
                    ["handle"] = scene.handle,
                    ["untitled"] = true,
                    ["dirty"] = scene.isDirty,
                    ["revision"] = untitledId
                };
            }
            var assetPath = scene.path.Replace('\\', '/'); var absolute = Path.GetFullPath(Path.Combine(GetProjectRoot(), assetPath.Replace('/', Path.DirectorySeparatorChar)));
            if (!File.Exists(absolute)) return null;
            return new JObject
            {
                ["assetPath"] = assetPath,
                ["absolutePath"] = absolute,
                ["guid"] = ReadUnityMetaGuid(absolute + ".meta"),
                ["name"] = scene.name,
                ["handle"] = scene.handle,
                ["untitled"] = false,
                ["dirty"] = scene.isDirty,
                ["revision"] = File.GetLastWriteTimeUtc(absolute).Ticks.ToString(CultureInfo.InvariantCulture)
            };
        }

        private static List<JObject> DiscoverAvatars(Scene activeScene)
        {
            var result = new List<JObject>(); var descriptorType = FindType(AvatarDescriptorTypeName); if (descriptorType == null) return result;
            foreach (var descriptor in Resources.FindObjectsOfTypeAll(descriptorType).OfType<Component>())
            {
                if (descriptor == null || descriptor.gameObject == null || !descriptor.gameObject.scene.IsValid() || !descriptor.gameObject.scene.isLoaded || EditorUtility.IsPersistent(descriptor) || descriptor.gameObject.scene.handle != activeScene.handle) continue;
                var id = GlobalObjectId.GetGlobalObjectIdSlow(descriptor.gameObject).ToString(); if (string.IsNullOrEmpty(id) || result.Any(item => item.Value<string>("globalObjectId") == id)) continue; result.Add(DescribeGameObject(descriptor.gameObject));
            }
            result.Sort((left, right) => string.CompareOrdinal(left.Value<string>("exactHierarchyPath"), right.Value<string>("exactHierarchyPath"))); return result;
        }

        private static JObject ResolveAvatar(List<JObject> candidates, string requestedId, string objectId, string componentId)
        {
            if (!string.IsNullOrWhiteSpace(requestedId)) return candidates.FirstOrDefault(item => item.Value<string>("globalObjectId") == requestedId);
            var exactObject = !string.IsNullOrWhiteSpace(objectId) ? ResolveGameObject(objectId) : null;
            if (exactObject == null && !string.IsNullOrWhiteSpace(componentId))
            {
                GlobalObjectId parsed;
                if (GlobalObjectId.TryParse(componentId, out parsed)) exactObject = (GlobalObjectIdentifierToObject(parsed) as Component)?.gameObject;
            }
            var exactRoot = exactObject == null ? null : FindAvatarRoot(exactObject.transform);
            if (exactRoot != null) return candidates.FirstOrDefault(item => item.Value<string>("globalObjectId") == GlobalObjectId.GetGlobalObjectIdSlow(exactRoot).ToString());
            return candidates.Count == 1 ? candidates[0] : null;
        }

        private static GameObject FindAvatarRoot(Transform value)
        {
            var type = FindType(AvatarDescriptorTypeName); for (var current = value; current != null; current = current.parent) if (type != null && current.GetComponent(type) != null) return current.gameObject; return null;
        }

        private static GameObject ResolveObject(string id, JObject avatar)
        {
            var value = string.IsNullOrWhiteSpace(id) ? null : ResolveGameObject(id); var root = ResolveGameObject(avatar.Value<string>("globalObjectId")); return value != null && root != null && (value == root || value.transform.IsChildOf(root.transform)) ? value : null;
        }

        private static Component ResolveComponent(string id, string expectedType, GameObject targetObject)
        {
            GlobalObjectId parsed; if (string.IsNullOrWhiteSpace(id) || !GlobalObjectId.TryParse(id, out parsed)) return null; var value = GlobalObjectId.GlobalObjectIdentifierToObjectSlow(parsed) as Component; return value != null && value.gameObject == targetObject && (string.IsNullOrWhiteSpace(expectedType) || string.Equals(value.GetType().FullName, expectedType, StringComparison.Ordinal)) ? value : null;
        }

        private static JObject DescribeGameObject(GameObject value) { return new JObject { ["globalObjectId"] = GlobalObjectId.GetGlobalObjectIdSlow(value).ToString(), ["exactHierarchyPath"] = HierarchyPath(value.transform), ["name"] = value.name }; }
        private static JObject DescribeComponent(Component value) { return new JObject { ["globalObjectId"] = GlobalObjectId.GetGlobalObjectIdSlow(value).ToString(), ["type"] = value.GetType().FullName, ["exactHierarchyPath"] = HierarchyPath(value.transform) }; }
        private static GameObject ResolveGameObject(string id) { GlobalObjectId parsed; return GlobalObjectId.TryParse(id, out parsed) ? GlobalObjectId.GlobalObjectIdentifierToObjectSlow(parsed) as GameObject : null; }
        private static UnityEngine.Object GlobalObjectIdentifierToObject(GlobalObjectId id) { return GlobalObjectId.GlobalObjectIdentifierToObjectSlow(id); }
        private static string HierarchyPath(Transform value) { var parts = new List<string>(); for (var current = value; current != null; current = current.parent) parts.Add(current.name); parts.Reverse(); return string.Join("/", parts.ToArray()); }
        private static Type FindType(string name) { return AppDomain.CurrentDomain.GetAssemblies().Select(item => item.GetType(name, false)).FirstOrDefault(item => item != null); }
        private static string GetProjectRoot() { return Path.GetFullPath(Directory.GetParent(Application.dataPath).FullName).TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar); }
        private static string GetCoreInstanceId() { return VRCForgeMcpCoreServer.CurrentInstanceId; }
        private static string CurrentProcessStartTime() { const long epoch = 621355968000000000L; var ticks = System.Diagnostics.Process.GetCurrentProcess().StartTime.ToUniversalTime().Ticks - epoch; return ((double)ticks / TimeSpan.TicksPerSecond).ToString("F6", CultureInfo.InvariantCulture); }
        private static string Hex(byte[] bytes) { var builder = new StringBuilder(bytes.Length * 2); foreach (var value in bytes) builder.Append(value.ToString("x2", CultureInfo.InvariantCulture)); return builder.ToString(); }
        private static string ReadUnityMetaGuid(string path) { if (!File.Exists(path)) return string.Empty; foreach (var line in File.ReadLines(path)) if (line.StartsWith("guid:", StringComparison.Ordinal)) return line.Substring(5).Trim(); return string.Empty; }
        private static string NormalizeScope(string value) { var scope = (value ?? "project").Trim().ToLowerInvariant(); if (scope != "project" && scope != "scene" && scope != "avatar" && scope != "object" && scope != "component") throw new ArgumentException("scope must be project, scene, avatar, object, or component."); return scope; }
    }
}
