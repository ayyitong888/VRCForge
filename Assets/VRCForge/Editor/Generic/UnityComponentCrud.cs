using System;
using System.Collections;
using System.Collections.Generic;
using System.Globalization;
using System.Linq;
using System.Reflection;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;
using UnityEngine.SceneManagement;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    // ------------------------------------------------------------------
    // Generic Unity component CRUD layer (v0.5 "first cut").
    //
    // Five MCP tools, all reflection-based so VRCForge never hard-references
    // Modular Avatar / VRChat SDK assemblies:
    //   vrc_get_property    (read)
    //   vrc_inspect_skinned_mesh_bone_usage (read)
    //   vrc_add_component   (write, Undo-registered)
    //   vrc_remove_component(write, Undo-registered)
    //   vrc_set_property    (write, Undo-registered)
    //
    // All write tools register a Unity Undo entry so the checkpoint timeline
    // (bound to Undo) can roll them back. Each write tool also supports a
    // preview mode that reports what *would* change without mutating, feeding
    // the per-action approval card (preview + risk summary).
    // ------------------------------------------------------------------

    internal static class ComponentCrudCore
    {
        internal sealed class GameObjectNotFoundException : InvalidOperationException
        {
            internal JArray Candidates { get; }

            internal GameObjectNotFoundException(string message, JArray candidates = null) : base(message)
            {
                Candidates = candidates ?? new JArray();
            }
        }

        internal sealed class GameObjectAmbiguousException : InvalidOperationException
        {
            internal JArray Candidates { get; }

            internal GameObjectAmbiguousException(string message, JArray candidates) : base(message)
            {
                Candidates = candidates ?? new JArray();
            }
        }

        private static JArray BuildGameObjectCandidates(IEnumerable<GameObject> matches)
        {
            var list = new JArray();
            foreach (var go in matches.Take(10))
            {
                if (go == null) continue;
                list.Add(new JObject
                {
                    ["scenePath"] = go.scene.path ?? string.Empty,
                    ["hierarchyPath"] = GetHierarchyPath(go.transform),
                    ["globalObjectId"] = GlobalObjectId.GetGlobalObjectIdSlow(go).ToString(),
                });
            }
            return list;
        }

        internal static VRCForgeToolResult TargetLookupFailureResult(
            Exception ex,
            bool write,
            string action,
            string gameObjectPath,
            string scenePath,
            string globalObjectId)
        {
            var ambiguous = ex as GameObjectAmbiguousException;
            var notFound = ex as GameObjectNotFoundException;
            var candidates = ambiguous != null ? ambiguous.Candidates : (notFound != null ? notFound.Candidates : new JArray());
            var reasonCode = ambiguous != null ? "target_ambiguous" : "target_not_found";
            var what = ambiguous != null
                ? $"Multiple Unity objects matched '{gameObjectPath}'."
                : "Target Unity GameObject was not found.";
            var nextInstruction = candidates.Count > 0
                ? "Select one exact candidate using its globalObjectId or scenePath + hierarchyPath, or call vrcforge_get_hierarchy / vrcforge_list_execution_targets."
                : "Call vrcforge_get_hierarchy or vrcforge_list_execution_targets to inspect currently loaded scenes and objects.";
            var payload = new JObject
            {
                ["status"] = "not_executed",
                ["reason"] = reasonCode,
                ["failureLayer"] = "unity_editor_tool",
                ["failurePhase"] = "target_resolution",
                ["toolRoutingStarted"] = true,
                ["mutationStarted"] = false,
                ["committed"] = false,
                ["commitState"] = "not_started",
                ["retryable"] = false,
                ["checkpointRecoveryRequired"] = false,
                ["temporaryCleanupRequired"] = false,
                ["action"] = action ?? string.Empty,
                ["gameObjectPath"] = gameObjectPath ?? string.Empty,
                ["scenePath"] = scenePath ?? string.Empty,
                ["globalObjectId"] = globalObjectId ?? string.Empty,
                ["candidates"] = candidates,
                ["what"] = what,
                ["why"] = ex.Message,
                ["next"] = ToolFailureGuidance.Instruction(nextInstruction),
            };
            return VRCForgeToolResult.FailedWithCode(reasonCode, ex.Message, payload);
        }

        internal static GameObject ResolveGameObject(string pathOrName)
        {
            return ResolveGameObject(pathOrName, string.Empty, string.Empty);
        }

        internal static GameObject ResolveGameObject(string pathOrName, string scenePath, string globalObjectId, bool allowComponentId = true)
        {
            var normalizedScene = (scenePath ?? string.Empty).Trim().Replace('\\', '/');
            var gid = string.IsNullOrWhiteSpace(globalObjectId) ? string.Empty : globalObjectId.Trim();
            if (!string.IsNullOrEmpty(gid))
            {
                GlobalObjectId parsed;
                if (!GlobalObjectId.TryParse(gid, out parsed))
                {
                    throw new GameObjectNotFoundException($"Invalid globalObjectId: '{gid}'.");
                }
                var identified = GlobalObjectId.GlobalObjectIdentifierToObjectSlow(parsed);
                var resolved = identified as GameObject ?? (allowComponentId ? (identified as Component)?.gameObject : null);
                if (resolved == null || EditorUtility.IsPersistent(resolved) || !resolved.scene.isLoaded
                    || (normalizedScene.Length != 0 && !string.Equals(resolved.scene.path, normalizedScene, StringComparison.OrdinalIgnoreCase)))
                {
                    throw new GameObjectNotFoundException($"No loaded GameObject matches globalObjectId '{gid}' within scenePath '{normalizedScene}'.");
                }
                return resolved;
            }

            var normalized = NormalizePath(pathOrName);
            if (string.IsNullOrEmpty(normalized))
            {
                throw new InvalidOperationException("gameObjectPath or globalObjectId is required.");
            }

            var sceneObjects = EnumerateSceneGameObjects().ToList();
            if (!string.IsNullOrEmpty(normalizedScene))
            {
                sceneObjects = sceneObjects.Where(go => string.Equals(
                    (go.scene.path ?? string.Empty).Replace('\\', '/'),
                    normalizedScene,
                    StringComparison.OrdinalIgnoreCase)).ToList();
                if (sceneObjects.Count == 0)
                {
                    var loaded = new JArray();
                    for (var i = 0; i < SceneManager.sceneCount; i++)
                    {
                        var s = SceneManager.GetSceneAt(i);
                        if (s.IsValid() && s.isLoaded)
                        {
                            loaded.Add(new JObject { ["scenePath"] = s.path ?? string.Empty, ["name"] = s.name });
                        }
                    }
                    throw new GameObjectNotFoundException(
                        $"Scene not loaded for scenePath: '{scenePath}'.",
                        loaded);
                }
            }

            // 1) Exact full-hierarchy-path match (handles inactive objects too).
            var exactMatches = sceneObjects.Where(go => string.Equals(
                GetHierarchyPath(go.transform), normalized, StringComparison.Ordinal)).ToList();
            if (exactMatches.Count > 1)
            {
                throw new GameObjectAmbiguousException(
                    $"GameObject path '{normalized}' is ambiguous ({exactMatches.Count} matches in loaded scenes).",
                    BuildGameObjectCandidates(exactMatches));
            }
            if (exactMatches.Count == 1)
            {
                return exactMatches[0];
            }
            if (normalized.Contains('/'))
            {
                throw new GameObjectNotFoundException($"GameObject not found in loaded scenes: '{pathOrName}'.");
            }

            // 2) Leaf-name match as a convenience fallback.
            var leaf = normalized.Contains('/')
                ? normalized.Substring(normalized.LastIndexOf('/') + 1)
                : normalized;
            var nameMatches = sceneObjects.Where(go => string.Equals(go.name, leaf, StringComparison.Ordinal)).ToList();
            if (nameMatches.Count == 1)
            {
                return nameMatches[0];
            }
            if (nameMatches.Count > 1)
            {
                throw new GameObjectAmbiguousException(
                    $"GameObject name '{leaf}' is ambiguous ({nameMatches.Count} matches). Pass a full hierarchy path, scenePath, or globalObjectId.",
                    BuildGameObjectCandidates(nameMatches));
            }

            throw new GameObjectNotFoundException($"GameObject not found in loaded scenes: '{pathOrName}'.");
        }

        internal static GameObject ResolveLiveGameObject(int instanceId, SavedSceneSnapshot scene)
        {
            var target = EditorUtility.InstanceIDToObject(instanceId) as GameObject;
            if (target == null || target.scene.handle != scene.Handle)
                throw new InvalidOperationException("The resolved GameObject no longer belongs to the bound scene.");
            return target;
        }

        internal static IEnumerable<GameObject> EnumerateSceneGameObjects()
        {
            var seen = new HashSet<int>();
            foreach (var transform in Resources.FindObjectsOfTypeAll<Transform>())
            {
                if (transform == null)
                {
                    continue;
                }
                var go = transform.gameObject;
                if (go == null || EditorUtility.IsPersistent(go))
                {
                    continue;
                }
                if (!go.scene.IsValid() || !go.scene.isLoaded)
                {
                    continue;
                }
                if (seen.Add(go.GetInstanceID()))
                {
                    yield return go;
                }
            }
        }

        internal static Type ResolveComponentType(string typeName)
        {
            if (string.IsNullOrWhiteSpace(typeName))
            {
                throw new InvalidOperationException("componentType is required.");
            }

            var trimmed = typeName.Trim();

            // 1) Direct full-name lookup.
            var direct = FindType(trimmed);
            if (direct != null && typeof(Component).IsAssignableFrom(direct))
            {
                return direct;
            }

            // 2) Common UnityEngine shorthand (e.g. "BoxCollider").
            var qualified = FindType("UnityEngine." + trimmed);
            if (qualified != null && typeof(Component).IsAssignableFrom(qualified))
            {
                return qualified;
            }

            // 3) Last-segment name scan across all component types.
            Type byShortName = null;
            var matchCount = 0;
            foreach (var assembly in AppDomain.CurrentDomain.GetAssemblies())
            {
                Type[] types;
                try
                {
                    types = assembly.GetTypes();
                }
                catch (ReflectionTypeLoadException ex)
                {
                    types = ex.Types.Where(t => t != null).ToArray();
                }
                catch
                {
                    continue;
                }

                foreach (var type in types)
                {
                    if (type == null || !typeof(Component).IsAssignableFrom(type))
                    {
                        continue;
                    }
                    if (string.Equals(type.Name, trimmed, StringComparison.Ordinal))
                    {
                        byShortName = type;
                        matchCount++;
                    }
                }
            }

            if (matchCount == 1)
            {
                return byShortName;
            }
            if (matchCount > 1)
            {
                throw new InvalidOperationException(
                    $"Component type '{typeName}' is ambiguous ({matchCount} matches). Pass a fully-qualified type name.");
            }

            throw new InvalidOperationException(
                $"Component type not found or not a UnityEngine.Component: '{typeName}'.");
        }

        internal static Component ResolveComponent(GameObject go, Type type, int index)
        {
            var components = go.GetComponents(type);
            if (components == null || components.Length == 0)
            {
                throw new InvalidOperationException(
                    $"GameObject '{go.name}' has no component of type '{type.FullName}'.");
            }
            if (index < 0 || index >= components.Length)
            {
                throw new InvalidOperationException(
                    $"componentIndex {index} out of range; '{go.name}' has {components.Length} component(s) of type '{type.Name}'.");
            }
            return components[index];
        }

        internal static MemberInfo ResolveMember(Type type, string memberName)
        {
            const BindingFlags flags = BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic;
            var field = type.GetField(memberName, flags);
            if (field != null)
            {
                return field;
            }
            var property = type.GetProperty(memberName, flags);
            if (property != null)
            {
                return property;
            }
            throw new InvalidOperationException($"Member '{memberName}' not found on type '{type.FullName}'.");
        }

        internal static Type GetMemberType(MemberInfo member)
        {
            return member is FieldInfo field ? field.FieldType : ((PropertyInfo)member).PropertyType;
        }

        internal static object GetMemberValue(object source, MemberInfo member)
        {
            return member is FieldInfo field ? field.GetValue(source) : ((PropertyInfo)member).GetValue(source);
        }

        internal static object GetReadOnlyMemberValue(object source, MemberInfo member)
        {
            // These standard Unity getters instantiate resources even during a read.
            // Check the declaring type so unrelated fields/custom properties keep
            // their existing behavior; write-transaction reads use GetMemberValue.
            var property = member as PropertyInfo;
            var sharedName = property != null && property.DeclaringType == typeof(Renderer)
                && (property.Name == "material" || property.Name == "materials")
                ? (property.Name == "material" ? "sharedMaterial" : "sharedMaterials")
                : property != null && property.DeclaringType == typeof(MeshFilter) && property.Name == "mesh"
                ? "sharedMesh"
                : property != null && property.DeclaringType == typeof(Collider) && property.Name == "material"
                ? "sharedMaterial" : null;
            if (sharedName != null)
                throw new InvalidOperationException($"{property.DeclaringType.Name}.{property.Name} instantiates a resource and is not read-only; read {sharedName} instead.");
            return GetMemberValue(source, member);
        }

        internal static void SetMemberValue(object target, MemberInfo member, object value)
        {
            if (member is FieldInfo field)
            {
                field.SetValue(target, value);
                return;
            }
            var property = (PropertyInfo)member;
            if (!property.CanWrite)
            {
                throw new InvalidOperationException($"Property '{property.Name}' on '{property.DeclaringType?.FullName}' is read-only.");
            }
            property.SetValue(target, value);
        }

        internal static string ResolvePropertyPath(string propertyPath, string serializedPropertyPath)
        {
            var hasMemberPath = !string.IsNullOrWhiteSpace(propertyPath);
            var hasSerializedPath = !string.IsNullOrWhiteSpace(serializedPropertyPath);
            if (hasMemberPath == hasSerializedPath)
            {
                throw new InvalidOperationException(
                    "Provide exactly one of propertyPath or serializedPropertyPath.");
            }
            return hasSerializedPath ? serializedPropertyPath.Trim() : propertyPath;
        }

        internal static FieldInfo ResolveSerializedRootField(Type componentType, string serializedPropertyPath)
        {
            var rootName = (serializedPropertyPath ?? string.Empty).Split('.')[0];
            const BindingFlags flags = BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic;
            for (var current = componentType; current != null; current = current.BaseType)
            {
                var field = current.GetField(rootName, flags | BindingFlags.DeclaredOnly);
                if (field != null)
                {
                    return field;
                }
            }
            throw new InvalidOperationException(
                $"SerializedProperty path '{serializedPropertyPath}' does not start with a serialized field on '{componentType.FullName}'.");
        }

        internal static SerializedProperty ResolveSerializedProperty(SerializedObject serialized, string path)
        {
            if (serialized == null || string.IsNullOrWhiteSpace(path))
            {
                throw new InvalidOperationException("serializedPropertyPath is required.");
            }
            serialized.UpdateIfRequiredOrScript();
            var property = serialized.FindProperty(path);
            if (property == null)
            {
                throw new InvalidOperationException($"SerializedProperty '{path}' was not found.");
            }
            return property;
        }

        internal static object ReadSerializedPropertyValue(SerializedProperty property)
        {
            if (property == null)
            {
                throw new InvalidOperationException("SerializedProperty is unavailable.");
            }
            switch (property.propertyType)
            {
                case SerializedPropertyType.Boolean: return property.boolValue;
                case SerializedPropertyType.LayerMask:
                case SerializedPropertyType.Integer:
                    return property.type == "long" || property.type == "ulong"
                        ? (object)property.longValue
                        : property.intValue;
                case SerializedPropertyType.Float:
                    return property.type == "double" ? (object)property.doubleValue : property.floatValue;
                case SerializedPropertyType.String: return property.stringValue;
                case SerializedPropertyType.Enum:
                    return property.enumValueIndex >= 0 && property.enumValueIndex < property.enumNames.Length
                        ? property.enumNames[property.enumValueIndex]
                        : property.enumValueIndex.ToString(CultureInfo.InvariantCulture);
                case SerializedPropertyType.ObjectReference: return property.objectReferenceValue;
                case SerializedPropertyType.ExposedReference: return property.exposedReferenceValue;
                case SerializedPropertyType.Color: return property.colorValue;
                case SerializedPropertyType.Vector2: return property.vector2Value;
                case SerializedPropertyType.Vector3: return property.vector3Value;
                case SerializedPropertyType.Vector4: return property.vector4Value;
                case SerializedPropertyType.Quaternion: return property.quaternionValue;
                case SerializedPropertyType.ArraySize: return property.intValue;
                default:
                    throw new InvalidOperationException(
                        $"SerializedProperty '{property.propertyPath}' has unsupported non-leaf type '{property.propertyType}'. Address a nested scalar or an array element leaf.");
            }
        }

        internal static object ConvertSerializedPropertyValue(JToken token, SerializedProperty property)
        {
            if (property == null)
            {
                throw new InvalidOperationException("SerializedProperty is unavailable.");
            }
            switch (property.propertyType)
            {
                case SerializedPropertyType.Boolean: return token.ToObject<bool>();
                case SerializedPropertyType.LayerMask:
                case SerializedPropertyType.Integer:
                case SerializedPropertyType.ArraySize:
                    return property.type == "long" || property.type == "ulong"
                        ? (object)token.ToObject<long>()
                        : token.ToObject<int>();
                case SerializedPropertyType.Float:
                    return property.type == "double" ? (object)token.ToObject<double>() : token.ToObject<float>();
                case SerializedPropertyType.String: return token.Type == JTokenType.Null ? null : token.ToString();
                case SerializedPropertyType.Enum:
                    if (token.Type == JTokenType.Integer)
                    {
                        var index = token.ToObject<int>();
                        if (index < 0 || index >= property.enumNames.Length)
                            throw new InvalidOperationException("Enum index is outside the serialized enum range.");
                        return property.enumNames[index];
                    }
                    var enumName = token.ToString();
                    var enumIndex = Array.IndexOf(property.enumNames, enumName);
                    if (enumIndex < 0)
                        throw new InvalidOperationException($"'{enumName}' is not a serialized enum member.");
                    return enumName;
                case SerializedPropertyType.ObjectReference:
                case SerializedPropertyType.ExposedReference:
                    return ResolveObjectReference(token, ResolveSerializedObjectReferenceType(property));
                case SerializedPropertyType.Color:
                    return ConvertValue(token, typeof(Color));
                case SerializedPropertyType.Vector2:
                    return ConvertValue(token, typeof(Vector2));
                case SerializedPropertyType.Vector3:
                    return ConvertValue(token, typeof(Vector3));
                case SerializedPropertyType.Vector4:
                    return ConvertValue(token, typeof(Vector4));
                case SerializedPropertyType.Quaternion:
                    return ConvertValue(token, typeof(Quaternion));
                default:
                    throw new InvalidOperationException(
                        $"SerializedProperty '{property.propertyPath}' has unsupported non-leaf type '{property.propertyType}'. Address a nested scalar or an array element leaf.");
            }
        }

        internal static void WriteSerializedPropertyValue(SerializedProperty property, object value)
        {
            switch (property.propertyType)
            {
                case SerializedPropertyType.Boolean: property.boolValue = (bool)value; return;
                case SerializedPropertyType.LayerMask:
                case SerializedPropertyType.Integer:
                    if (property.type == "long" || property.type == "ulong") property.longValue = Convert.ToInt64(value, CultureInfo.InvariantCulture);
                    else property.intValue = Convert.ToInt32(value, CultureInfo.InvariantCulture);
                    return;
                case SerializedPropertyType.ArraySize: property.intValue = Convert.ToInt32(value, CultureInfo.InvariantCulture); return;
                case SerializedPropertyType.Float:
                    if (property.type == "double") property.doubleValue = Convert.ToDouble(value, CultureInfo.InvariantCulture);
                    else property.floatValue = Convert.ToSingle(value, CultureInfo.InvariantCulture);
                    return;
                case SerializedPropertyType.String: property.stringValue = (string)value; return;
                case SerializedPropertyType.Enum:
                    var enumName = Convert.ToString(value, CultureInfo.InvariantCulture);
                    var enumIndex = Array.IndexOf(property.enumNames, enumName);
                    if (enumIndex < 0) throw new InvalidOperationException($"'{enumName}' is not a serialized enum member.");
                    property.enumValueIndex = enumIndex;
                    return;
                case SerializedPropertyType.ObjectReference: property.objectReferenceValue = (UnityEngine.Object)value; return;
                case SerializedPropertyType.ExposedReference: property.exposedReferenceValue = (UnityEngine.Object)value; return;
                case SerializedPropertyType.Color: property.colorValue = (Color)value; return;
                case SerializedPropertyType.Vector2: property.vector2Value = (Vector2)value; return;
                case SerializedPropertyType.Vector3: property.vector3Value = (Vector3)value; return;
                case SerializedPropertyType.Vector4: property.vector4Value = (Vector4)value; return;
                case SerializedPropertyType.Quaternion: property.quaternionValue = (Quaternion)value; return;
                default:
                    throw new InvalidOperationException(
                        $"SerializedProperty '{property.propertyPath}' has unsupported non-leaf type '{property.propertyType}'. Address a nested scalar or an array element leaf.");
            }
        }

        internal static Type ResolveSerializedObjectReferenceType(SerializedProperty property)
        {
            var serializedType = property.type ?? string.Empty;
            var start = serializedType.IndexOf("<$", StringComparison.Ordinal);
            var end = serializedType.LastIndexOf('>');
            if (start >= 0 && end > start + 2)
            {
                var shortName = serializedType.Substring(start + 2, end - start - 2);
                var resolved = FindType(shortName) ?? FindType("UnityEngine." + shortName);
                if (resolved == null)
                {
                    var matches = AppDomain.CurrentDomain.GetAssemblies()
                        .Select(assembly => { try { return assembly.GetTypes(); } catch (ReflectionTypeLoadException ex) { return ex.Types.Where(type => type != null).ToArray(); } catch { return Type.EmptyTypes; } })
                        .SelectMany(types => types)
                        .Where(type => type != null && string.Equals(type.Name, shortName, StringComparison.Ordinal))
                        .Distinct().Take(2).ToList();
                    if (matches.Count == 1) resolved = matches[0];
                    else if (matches.Count > 1) throw new InvalidOperationException($"Serialized object-reference type '{shortName}' is ambiguous.");
                }
                if (resolved != null && typeof(UnityEngine.Object).IsAssignableFrom(resolved)) return resolved;
            }
            return typeof(UnityEngine.Object);
        }


        // Convert an arbitrary JSON token into the target CLR/Unity type.
        internal static object ConvertValue(JToken token, Type targetType)
        {
            if (targetType == typeof(string))
            {
                return token?.Type == JTokenType.Null ? null : token?.ToString();
            }

            if (token == null || token.Type == JTokenType.Null)
            {
                return targetType.IsValueType ? Activator.CreateInstance(targetType) : null;
            }

            if (targetType.IsEnum)
            {
                if (token.Type == JTokenType.Integer)
                {
                    return Enum.ToObject(targetType, token.ToObject<long>());
                }
                return Enum.Parse(targetType, token.ToString(), true);
            }

            if (targetType == typeof(LayerMask)) return (LayerMask)token.ToObject<int>();
            if (targetType == typeof(Vector2))
            {
                var v = ReadFloats(token, 2);
                return new Vector2(v[0], v[1]);
            }
            if (targetType == typeof(Vector3))
            {
                var v = ReadFloats(token, 3);
                return new Vector3(v[0], v[1], v[2]);
            }
            if (targetType == typeof(Vector4))
            {
                var v = ReadFloats(token, 4);
                return new Vector4(v[0], v[1], v[2], v[3]);
            }
            if (targetType == typeof(Quaternion))
            {
                var v = ReadFloats(token, 4);
                return new Quaternion(v[0], v[1], v[2], v[3]);
            }
            if (targetType == typeof(Color))
            {
                var v = ReadFloats(token, 4, defaultLast: 1f);
                return new Color(v[0], v[1], v[2], v[3]);
            }

            if (typeof(IList).IsAssignableFrom(targetType) && token.Type == JTokenType.Array)
            {
                return ConvertListValue((JArray)token, targetType);
            }

            if (typeof(UnityEngine.Object).IsAssignableFrom(targetType))
            {
                return ResolveObjectReference(token, targetType);
            }

            // Primitive / numeric / bool fall-through.
            try
            {
                return token.ToObject(targetType);
            }
            catch (Exception ex)
            {
                throw new InvalidOperationException(
                    $"Cannot convert value '{token}' to type '{targetType.FullName}': {ex.Message}");
            }
        }

        private static float[] ReadFloats(JToken token, int count, float defaultLast = 0f)
        {
            var result = new float[count];
            for (var i = 0; i < count; i++)
            {
                result[i] = (i == count - 1) ? defaultLast : 0f;
            }

            if (token.Type == JTokenType.Array)
            {
                var arr = (JArray)token;
                for (var i = 0; i < count && i < arr.Count; i++)
                {
                    result[i] = arr[i].ToObject<float>();
                }
                return result;
            }

            if (token.Type == JTokenType.Object)
            {
                string[] keys = { "x", "y", "z", "w" };
                string[] colorKeys = { "r", "g", "b", "a" };
                var obj = (JObject)token;
                for (var i = 0; i < count; i++)
                {
                    var t = obj[keys[i]] ?? obj[colorKeys[i]];
                    if (t != null)
                    {
                        result[i] = t.ToObject<float>();
                    }
                }
                return result;
            }

            throw new InvalidOperationException(
                $"Expected an array or object with {count} numeric components, got: {token}");
        }

        private static UnityEngine.Object ResolveObjectReference(JToken token, Type targetType)
        {
            // Accept null/empty as a cleared reference.
            var raw = token.ToString().Trim();
            if (string.IsNullOrEmpty(raw))
            {
                return null;
            }

            // Integer => instance ID lookup.
            if (token.Type == JTokenType.Integer)
            {
                var obj = EditorUtility.InstanceIDToObject(token.ToObject<int>());
                if (obj != null && targetType.IsInstanceOfType(obj))
                {
                    return obj;
                }
                throw new InvalidOperationException(
                    $"Instance ID {raw} did not resolve to a '{targetType.Name}'.");
            }

            // Asset-relative path => load from AssetDatabase.
            if (raw.Replace("\\", "/").StartsWith("Assets/", StringComparison.OrdinalIgnoreCase))
            {
                var asset = AssetDatabase.LoadAssetAtPath(raw.Replace("\\", "/"), targetType);
                if (asset != null)
                {
                    return asset;
                }
                throw new InvalidOperationException(
                    $"No '{targetType.Name}' asset found at '{raw}'.");
            }

            // Scene hierarchy path => resolve GameObject, then component if needed.
            var go = ResolveGameObject(raw);
            if (targetType == typeof(GameObject))
            {
                return go;
            }
            if (typeof(Component).IsAssignableFrom(targetType))
            {
                var comp = go.GetComponent(targetType);
                if (comp != null)
                {
                    return comp;
                }
                throw new InvalidOperationException(
                    $"GameObject '{raw}' has no '{targetType.Name}' component to reference.");
            }

            throw new InvalidOperationException(
                $"Cannot resolve an object reference of type '{targetType.Name}' from '{raw}'.");
        }

        private static object ConvertListValue(JArray array, Type targetType)
        {
            var elementType = ResolveListElementType(targetType);
            if (elementType == null)
            {
                throw new InvalidOperationException($"Cannot determine list element type for '{targetType.FullName}'.");
            }

            if (targetType.IsArray)
            {
                var convertedArray = Array.CreateInstance(elementType, array.Count);
                for (var i = 0; i < array.Count; i++)
                {
                    convertedArray.SetValue(ConvertValue(array[i], elementType), i);
                }
                return convertedArray;
            }

            IList list;
            if (targetType.IsInterface || targetType.IsAbstract)
            {
                var concrete = typeof(List<>).MakeGenericType(elementType);
                list = (IList)Activator.CreateInstance(concrete);
            }
            else
            {
                list = (IList)Activator.CreateInstance(targetType);
            }

            foreach (var item in array)
            {
                list.Add(ConvertValue(item, elementType));
            }
            return list;
        }

        private static Type ResolveListElementType(Type targetType)
        {
            if (targetType.IsGenericType)
            {
                return targetType.GetGenericArguments()[0];
            }
            foreach (var iface in targetType.GetInterfaces())
            {
                if (iface.IsGenericType && iface.GetGenericTypeDefinition() == typeof(IList<>))
                {
                    return iface.GetGenericArguments()[0];
                }
            }
            return typeof(object);
        }

        private static object DescribeUnityObject(UnityEngine.Object value)
        {
            if (value == null)
            {
                return null;
            }

            var assetPath = string.Empty;
            var assetGuid = string.Empty;
            long localFileId = 0;
            if (AssetDatabase.Contains(value))
            {
                assetPath = (AssetDatabase.GetAssetPath(value) ?? string.Empty).Replace('\\', '/');
                AssetDatabase.TryGetGUIDAndLocalFileIdentifier(value, out assetGuid, out localFileId);
            }

            var component = value as Component;
            var gameObject = value as GameObject ?? component?.gameObject;
            var globalObjectId = string.Empty;
            var hierarchyPath = string.Empty;
            if (gameObject != null && gameObject.scene.IsValid())
            {
                globalObjectId = GlobalObjectId.GetGlobalObjectIdSlow(value).ToString();
                hierarchyPath = GetHierarchyPath(gameObject.transform);
            }

            return new
            {
                name = value.name,
                type = value.GetType().FullName,
                instanceId = value.GetInstanceID(),
                assetPath,
                assetGuid,
                localFileId,
                globalObjectId,
                hierarchyPath
            };
        }

        internal static object DescribeValue(object value)
        {
            switch (value)
            {
                case null:
                    return null;
                case string s:
                    return s;
                case bool b:
                    return b;
                case Enum e:
                    return e.ToString();
                case LayerMask mask: return mask.value;
                case Vector2 v2:
                    return new { x = v2.x, y = v2.y };
                case Vector3 v3:
                    return new { x = v3.x, y = v3.y, z = v3.z };
                case Vector4 v4:
                    return new { x = v4.x, y = v4.y, z = v4.z, w = v4.w };
                case Quaternion q:
                    return new { x = q.x, y = q.y, z = q.z, w = q.w };
                case Color c:
                    return new { r = c.r, g = c.g, b = c.b, a = c.a };
                // Geometry values use numeric fields, like Vector3, rather than
                // Unity's rounded display strings. Bounds stores center/extents;
                // matrix names mRC identify row R and column C explicitly.
                case Bounds bounds:
                    return new { center = DescribeValue(bounds.center), extents = DescribeValue(bounds.extents) };
                case Matrix4x4 matrix:
                    return new
                    {
                        m00 = matrix.m00, m01 = matrix.m01, m02 = matrix.m02, m03 = matrix.m03,
                        m10 = matrix.m10, m11 = matrix.m11, m12 = matrix.m12, m13 = matrix.m13,
                        m20 = matrix.m20, m21 = matrix.m21, m22 = matrix.m22, m23 = matrix.m23,
                        m30 = matrix.m30, m31 = matrix.m31, m32 = matrix.m32, m33 = matrix.m33
                    };
                case UnityEngine.Object uo:
                    return DescribeUnityObject(uo);
            }

            if (value is IEnumerable enumerable && !(value is string))
            {
                var items = new List<object>();
                var count = 0;
                foreach (var item in enumerable)
                {
                    if (count >= 50)
                    {
                        break;
                    }
                    items.Add(DescribeValue(item));
                    count++;
                }
                return items;
            }

            if (value.GetType().IsPrimitive)
            {
                return value;
            }
            return value.ToString();
        }

        internal static object DescribeValue(
            object value,
            int maxItems,
            out int returnedItemCount,
            out int valueItemCount,
            out bool valueTruncated,
            out bool valueIncomplete,
            Dictionary<string, object> enumValues = null)
        {
            returnedItemCount = -1;
            valueItemCount = -1;
            valueTruncated = false;
            valueIncomplete = false;
            var nodesRemaining = 2048;
            var activeObjects = new HashSet<object>(ReferenceEqualityComparer.Instance);
            // UnityEngine.Object values remain scalar; preserve the existing
            // collection dispatch contract: value is UnityEngine.Object || !(value is IEnumerable enumerable) || value is string.
            var described = DescribeValueBounded(value, maxItems, 0, ref nodesRemaining, activeObjects, ref valueTruncated, ref valueIncomplete, enumValues, "");
            if (value is IEnumerable && !(value is string) && !(value is UnityEngine.Object))
            {
                var collection = value as ICollection;
                if (collection != null)
                {
                    valueItemCount = collection.Count;
                    returnedItemCount = Math.Min(collection.Count, maxItems);
                    valueTruncated = valueTruncated || collection.Count > returnedItemCount;
                }
                else if (described is IList list)
                {
                    returnedItemCount = list.Count;
                    valueItemCount = valueTruncated ? -1 : returnedItemCount;
                }
            }
            return described;
        }

        private sealed class ReferenceEqualityComparer : IEqualityComparer<object>
        {
            internal static readonly ReferenceEqualityComparer Instance = new ReferenceEqualityComparer();
            public new bool Equals(object left, object right) => ReferenceEquals(left, right);
            public int GetHashCode(object value) => System.Runtime.CompilerServices.RuntimeHelpers.GetHashCode(value);
        }

        private static object DescribeValueBounded(
            object value,
            int maxItems,
            int depth,
            ref int nodesRemaining,
            HashSet<object> activeObjects,
            ref bool truncated,
            ref bool incomplete,
            Dictionary<string, object> enumValues,
            string pointer)
        {
            if (nodesRemaining-- <= 0)
            {
                truncated = true;
                incomplete = true;
                return new Dictionary<string, object> { ["__incomplete"] = true, ["__truncated"] = true };
            }
            if (value is Enum enumValue && enumValues != null)
            {
                enumValues[pointer] = new Dictionary<string, object>
                {
                    ["type"] = enumValue.GetType().FullName,
                    ["name"] = enumValue.ToString(),
                    ["value"] = Convert.ChangeType(enumValue, Enum.GetUnderlyingType(enumValue.GetType()))
                };
            }
            if (value is LayerMask mask) return mask.value;
            if (value is Material material && material != null)
                return ShaderMaterialScanner.DescribeMaterialReference(material, DescribeUnityObject(material));
            if (value == null || value is string || value is bool || value is Enum
                || value.GetType().IsPrimitive || value is Vector2 || value is Vector3
                || value is Vector4 || value is Quaternion || value is Color
                || value is Bounds || value is Matrix4x4 || value is UnityEngine.Object)
            {
                return DescribeValue(value);
            }
            if (value is Keyframe keyframe)
            {
                return new Dictionary<string, object>
                {
                    ["time"] = keyframe.time, ["value"] = keyframe.value,
                    ["inTangent"] = keyframe.inTangent, ["outTangent"] = keyframe.outTangent,
                    ["inWeight"] = keyframe.inWeight, ["outWeight"] = keyframe.outWeight,
                    ["weightedMode"] = DescribeValueBounded(keyframe.weightedMode, maxItems, depth,
                        ref nodesRemaining, activeObjects, ref truncated, ref incomplete, enumValues, pointer + "/weightedMode")
                };
            }
            // Curves expose keys and wrap modes through public Unity properties, not
            // serialized public fields. Read the same shape accepted by Json.NET writes.
            if (value is AnimationCurve curve)
            {
                var keys = new List<object>();
                var sourceKeys = curve.keys;
                for (var index = 0; index < sourceKeys.Length && index < maxItems && nodesRemaining > 0; index++)
                {
                    keys.Add(DescribeValueBounded(sourceKeys[index], maxItems, depth,
                        ref nodesRemaining, activeObjects, ref truncated, ref incomplete, enumValues, pointer + "/keys/" + index));
                }
                if (keys.Count < sourceKeys.Length) { truncated = true; incomplete = true; }
                return new Dictionary<string, object>
                {
                    ["keys"] = keys,
                    ["preWrapMode"] = DescribeValueBounded(curve.preWrapMode, maxItems, depth,
                        ref nodesRemaining, activeObjects, ref truncated, ref incomplete, enumValues, pointer + "/preWrapMode"),
                    ["postWrapMode"] = DescribeValueBounded(curve.postWrapMode, maxItems, depth,
                        ref nodesRemaining, activeObjects, ref truncated, ref incomplete, enumValues, pointer + "/postWrapMode")
                };
            }
            if (depth >= 4)
            {
                truncated = true;
                incomplete = true;
                return new Dictionary<string, object> { ["__incomplete"] = true, ["__truncated"] = true };
            }
            if (!value.GetType().IsValueType && !activeObjects.Add(value))
            {
                incomplete = true;
                return new Dictionary<string, object> { ["__incomplete"] = true, ["__cycle"] = true };
            }
            try
            {
                if (value is IEnumerable enumerable)
                {
                    var items = new List<object>();
                    foreach (var item in enumerable)
                    {
                        if (items.Count >= maxItems)
                        {
                            truncated = true;
                            incomplete = true;
                            break;
                        }
                        items.Add(DescribeValueBounded(item, maxItems, depth + 1, ref nodesRemaining, activeObjects, ref truncated, ref incomplete, enumValues, pointer + "/" + items.Count));
                        if (nodesRemaining <= 0)
                            break;
                    }
                    return items;
                }

                var fields = new Dictionary<string, object>();
                var fieldType = value.GetType();
                if (!fieldType.IsDefined(typeof(SerializableAttribute), false))
                {
                    incomplete = true;
                    return new Dictionary<string, object>
                    {
                        ["__type"] = fieldType.FullName,
                        ["__incomplete"] = true
                    };
                }
                while (fieldType != null && fieldType != typeof(object))
                {
                    foreach (var field in fieldType.GetFields(BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.DeclaredOnly))
                    {
                        if (field.IsStatic || field.IsNotSerialized || field.IsInitOnly
                            || (!field.IsPublic && field.GetCustomAttribute<SerializeField>() == null))
                            continue;
                        if (fields.ContainsKey(field.Name))
                        {
                            incomplete = true;
                            fields["__duplicateField"] = field.Name;
                            continue;
                        }
                        fields[field.Name] = DescribeValueBounded(field.GetValue(value), maxItems, depth + 1, ref nodesRemaining, activeObjects, ref truncated, ref incomplete, enumValues, pointer + "/" + field.Name.Replace("~", "~0").Replace("/", "~1"));
                        if (nodesRemaining <= 0)
                            break;
                    }
                    if (nodesRemaining <= 0)
                        break;
                    fieldType = fieldType.BaseType;
                }
                if (fields.Count == 0)
                {
                    incomplete = true;
                    fields["__type"] = value.GetType().FullName;
                    fields["__incomplete"] = true;
                }
                else if (incomplete)
                {
                    fields["__incomplete"] = true;
                }
                if (truncated)
                    fields["__truncated"] = true;
                return fields;
            }
            finally
            {
                if (!value.GetType().IsValueType)
                    activeObjects.Remove(value);
            }
        }

        internal static object DescribeValue(
            object value,
            int maxItems,
            out int returnedItemCount,
            out int valueItemCount,
            out bool valueTruncated)
        {
            return DescribeValue(value, maxItems, out returnedItemCount, out valueItemCount, out valueTruncated, out _);
        }

        internal static Type FindType(string fullName)
        {
            foreach (var assembly in AppDomain.CurrentDomain.GetAssemblies())
            {
                try
                {
                    var type = assembly.GetType(fullName, false);
                    if (type != null)
                    {
                        return type;
                    }
                }
                catch
                {
                    // Ignore transient reflection failures during editor reloads.
                }
            }
            return null;
        }

        internal static string GetHierarchyPath(Transform transform)
        {
            var segments = new Stack<string>();
            var current = transform;
            while (current != null)
            {
                segments.Push(current.name);
                current = current.parent;
            }
            return string.Join("/", segments);
        }

        internal static string NormalizePath(string value)
        {
            return (value ?? string.Empty).Replace("\\", "/").Trim('/');
        }

        internal static SavedSceneSnapshot ResolveSavedSceneFor(GameObject gameObject, bool includeSceneDigest = true)
        {
            if (gameObject == null
                || !gameObject.scene.IsValid()
                || !gameObject.scene.isLoaded)
            {
                throw new InvalidOperationException("Component writes require one loaded scene object.");
            }
            return SceneObjectCopyCore.ResolveLoadedSceneSnapshot(gameObject.scene, "component target scene");
        }

        private static bool IsEngineComponentAssembly(Assembly assembly)
        {
            var core = typeof(Component).Assembly;
            if (assembly == core)
            {
                return true;
            }
            if (assembly == null || assembly.IsDynamic)
            {
                return false;
            }
            var name = assembly.GetName().Name;
            // Engine modules are loaded beside the actual CoreModule, not from
            // project/plugin assemblies that merely use a UnityEngine name.
            return name.StartsWith("UnityEngine.", StringComparison.Ordinal)
                && string.Equals(System.IO.Path.GetFileName(assembly.Location), name + ".dll", StringComparison.OrdinalIgnoreCase)
                && string.Equals(System.IO.Path.GetDirectoryName(assembly.Location),
                    System.IO.Path.GetDirectoryName(core.Location), StringComparison.OrdinalIgnoreCase);
        }

        private static bool IsPlainSerializedFieldType(Type type, bool allowCollection = true)
        {
            return IsPlainSerializedFieldType(type, allowCollection, new HashSet<Type>());
        }

        private static bool IsPlainSerializedFieldType(Type type, bool allowCollection, HashSet<Type> visiting)
        {
            if (type == null) return false;
            if (type == typeof(string) || type == typeof(bool) || type == typeof(byte)
                || type == typeof(sbyte) || type == typeof(short) || type == typeof(ushort)
                || type == typeof(int) || type == typeof(uint) || type == typeof(long)
                || type == typeof(ulong) || type == typeof(float) || type == typeof(double)
                || type == typeof(char) || type.IsEnum
                || type == typeof(Vector2) || type == typeof(Vector3) || type == typeof(Vector4)
                || type == typeof(Quaternion) || type == typeof(Color) || type == typeof(LayerMask)
                || typeof(UnityEngine.Object).IsAssignableFrom(type))
            {
                return true;
            }
            if (!visiting.Add(type)) return false;
            try
            {
                if (type.IsArray)
                {
                    return allowCollection && type.GetArrayRank() == 1
                        && IsPlainSerializedFieldType(type.GetElementType(), false, visiting);
                }
                if (type.IsGenericType && type.GetGenericTypeDefinition() == typeof(List<>))
                {
                    return allowCollection
                        && IsPlainSerializedFieldType(type.GetGenericArguments()[0], false, visiting);
                }
                if ((!type.IsClass && !type.IsValueType)
                    || !type.GetCustomAttributesData().Any(attribute => attribute.AttributeType == typeof(SerializableAttribute))
                    || typeof(ISerializationCallbackReceiver).IsAssignableFrom(type))
                {
                    return false;
                }
                const BindingFlags flags = BindingFlags.Instance | BindingFlags.Public
                    | BindingFlags.NonPublic | BindingFlags.DeclaredOnly;
                for (var current = type; current != null && current != typeof(object); current = current.BaseType)
                {
                    foreach (var field in current.GetFields(flags))
                    {
                        if (field.IsStatic || field.IsInitOnly || field.IsLiteral || field.IsNotSerialized
                            || (!field.IsPublic && !field.GetCustomAttributesData().Any(
                                attribute => attribute.AttributeType == typeof(SerializeField))))
                        {
                            continue;
                        }
                        if (field.GetCustomAttributesData().Any(
                                attribute => attribute.AttributeType == typeof(SerializeReference))
                            || !IsPlainSerializedFieldType(field.FieldType, true, visiting))
                        {
                            return false;
                        }
                    }
                }
                return true;
            }
            finally
            {
                visiting.Remove(type);
            }
        }

        private static bool IsPlainSceneDataField(Component component, MemberInfo member)
        {
            var field = member as FieldInfo;
            if (!(component is MonoBehaviour) || field == null || field.IsStatic
                || field.IsInitOnly || field.IsLiteral || field.IsNotSerialized
                || (!field.IsPublic && !field.GetCustomAttributesData().Any(
                    attribute => attribute.AttributeType == typeof(SerializeField)))
                || field.GetCustomAttributesData().Any(
                    attribute => attribute.AttributeType == typeof(SerializeReference))
                || !IsPlainSerializedFieldType(field.FieldType)
                || component is ISerializationCallbackReceiver)
            {
                return false;
            }
            // Assigning an existing field never invokes Reset (add/reset only),
            // helper methods or property setters. Validation and edit-mode
            // callbacks can run independently of the direct assignment.
            for (var type = component.GetType(); type != typeof(MonoBehaviour); type = type.BaseType)
            {
                if (type == null || type.TypeInitializer != null
                    || type.GetMethods(BindingFlags.Instance | BindingFlags.Static | BindingFlags.Public
                        | BindingFlags.NonPublic | BindingFlags.DeclaredOnly).Any(method => method.Name == "OnValidate")
                    || type.GetCustomAttributesData().Any(attribute =>
                        attribute.AttributeType == typeof(ExecuteAlways)
                        || attribute.AttributeType == typeof(ExecuteInEditMode)))
                {
                    return false;
                }
                // Saving serializes the whole component, not just the assigned
                // field. Do not admit nested custom data/callback graphs through
                // another serialized field on an otherwise plain component.
                foreach (var serializedField in type.GetFields(BindingFlags.Instance
                    | BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.DeclaredOnly))
                {
                    if (serializedField.IsStatic || serializedField.IsInitOnly || serializedField.IsNotSerialized
                        || (!serializedField.IsPublic && !serializedField.GetCustomAttributesData().Any(
                            attribute => attribute.AttributeType == typeof(SerializeField))))
                    {
                        continue;
                    }
                    if (!IsPlainSerializedFieldType(serializedField.FieldType)
                        || serializedField.GetCustomAttributesData().Any(
                            attribute => attribute.AttributeType == typeof(SerializeReference)))
                    {
                        return false;
                    }
                }
            }
            return true;
        }

        internal static object BuildPropertyCheckpointScope(
            Component component, MemberInfo member, int componentIndex,
            string propertyPath, SavedSceneSnapshot scene, SerializedProperty serializedProperty = null)
        {
            if (component == null || member == null || member.DeclaringType == null || scene == null)
                throw new InvalidOperationException("component_property_checkpoint_owner_invalid: Resolve the exact component, member and saved scene before preparing its checkpoint.");
            var native = !(component is MonoBehaviour)
                && IsEngineComponentAssembly(component.GetType().Assembly)
                && IsEngineComponentAssembly(member.DeclaringType.Assembly);
            if (serializedProperty != null && !serializedProperty.editable)
                throw new InvalidOperationException($"SerializedProperty '{propertyPath}' is read-only.");
            if (!native && serializedProperty == null)
            {
                var field = member as FieldInfo;
                var target = component.GetType().FullName + "." + member.Name;
                if (!(component is MonoBehaviour) || field == null)
                    throw new InvalidOperationException($"component_property_checkpoint_scope_unsupported: '{target}' is not a Unity serialized field. For a MonoBehaviour property, read its serialized backing field and use serializedPropertyPath, or use the component's dedicated writer when setter behavior is required.");
                if (field.IsStatic || field.IsInitOnly || field.IsLiteral || field.IsNotSerialized)
                    throw new InvalidOperationException($"component_property_checkpoint_scope_unsupported: '{target}' is static, read-only, constant or explicitly nonserialized; it cannot be persisted by this field writer. Select the component's writable serialized field instead.");
                if (!field.IsPublic && !field.IsDefined(typeof(SerializeField), true))
                    throw new InvalidOperationException($"component_property_checkpoint_scope_unsupported: Private field '{target}' has no SerializeField attribute. Read the component's serialized fields and select the actual persisted field.");
                if (field.IsDefined(typeof(SerializeReference), true) || !IsPlainSerializedFieldType(field.FieldType))
                    throw new InvalidOperationException($"component_property_checkpoint_scope_unsupported: '{target}' has unsupported serialized data type '{field.FieldType.FullName}'. Read the field schema and use a supported serialized leaf or the component's dedicated writer; do not change the avatar structure to bypass this tool limitation.");
            }
            // Component behavior changes the archive boundary, not whether its
            // serialized configuration is editable. Reuse the full-project
            // checkpoint already used for third-party component add/remove.
            var sceneOnly = native || IsPlainSceneDataField(component, member);
            var owner = component.gameObject;
            if (owner == null || (owner.scene.path ?? string.Empty).Replace("\\", "/") != scene.Path
                || owner.scene.handle != scene.Handle || componentIndex < 0)
            {
                throw new InvalidOperationException("component_property_checkpoint_owner_invalid: The resolved component has no unique scene owner.");
            }
            var objectId = GlobalObjectId.GetGlobalObjectIdSlow(owner);
            var componentId = GlobalObjectId.GetGlobalObjectIdSlow(component);
            if (!scene.IsUntitled
                && (objectId.identifierType != 2 || componentId.identifierType != 2
                    || objectId.targetObjectId == 0 || componentId.targetObjectId == 0
                    || !string.Equals(objectId.assetGUID.ToString(), scene.Guid, StringComparison.OrdinalIgnoreCase)
                    || !string.Equals(componentId.assetGUID.ToString(), scene.Guid, StringComparison.OrdinalIgnoreCase)))
            {
                throw new InvalidOperationException("component_property_checkpoint_owner_invalid: The resolved component and object must belong to the scene identity.");
            }
            var scope = new Dictionary<string, object>
            {
                ["schema"] = "vrcforge.component_property_checkpoint.v1",
                ["ownerKind"] = "scene",
                ["archiveScope"] = sceneOnly ? "scene" : "project",
                ["scenePath"] = scene.Path,
                ["sceneGuid"] = scene.Guid,
                ["sceneUntitled"] = scene.IsUntitled,
                ["sceneDigest"] = scene.FileDigest,
                ["objectGlobalObjectId"] = objectId.ToString(),
                ["componentGlobalObjectId"] = componentId.ToString(),
                ["componentType"] = component.GetType().FullName,
                ["componentIndex"] = componentIndex,
                ["propertyPath"] = serializedProperty != null ? member.Name : propertyPath,
                ["archiveAssetPaths"] = scene.IsUntitled ? Array.Empty<string>() : new[] { scene.Path }
            };
            if (serializedProperty != null)
            {
                scope["serializedPropertyPath"] = propertyPath;
            }
            return scope;
        }

        internal static void RecordPropertyPrefabOverride(Component component)
        {
            if (PrefabUtility.IsPartOfPrefabInstance(component))
            {
                PrefabUtility.RecordPrefabInstancePropertyModifications(component);
            }
        }

        internal static SavedSceneSnapshot MarkSceneDirtyAndResolve(SavedSceneSnapshot beforeScene)
        {
            Undo.FlushUndoRecordObjects();
            EditorSceneManager.MarkSceneDirty(beforeScene.Scene);
            var afterScene = SceneObjectCopyCore.ResolveLoadedSceneSnapshot(
                beforeScene.Scene,
                "component target scene in-memory readback");
            if (afterScene.Guid != beforeScene.Guid
                || afterScene.Handle != beforeScene.Handle)
            {
                throw new InvalidOperationException("The component target scene identity changed during the write.");
            }
            return afterScene;
        }

        // Compare and report serialized data, never an object's display string
        // or a shortened list. Plain fields have no serialization callbacks.
        internal static object DescribePropertyValue(object value)
        {
            if (value is IList list)
                return list.Cast<object>().Select(DescribePropertyValue).ToArray();
            if (value != null && !(value is string) && !(value is UnityEngine.Object))
            {
                var type = value.GetType();
                if (!type.IsPrimitive && !type.IsEnum && type.Assembly != typeof(Vector3).Assembly
                    && IsPlainSerializedFieldType(type))
                    return JObject.Parse(JsonUtility.ToJson(value));
            }
            return DescribeValue(value);
        }

        internal static bool ValuesEqual(object left, object right)
        {
            if (ReferenceEquals(left, right))
            {
                return true;
            }
            if (left == null || right == null)
            {
                return false;
            }
            if (left is UnityEngine.Object leftObject && right is UnityEngine.Object rightObject)
            {
                return leftObject == rightObject;
            }
            if (left is float leftFloat && right is float rightFloat)
            {
                return FloatApproximately(leftFloat, rightFloat);
            }
            if (left is double leftDouble && right is double rightDouble)
            {
                var scale = Math.Max(1d, Math.Max(Math.Abs(leftDouble), Math.Abs(rightDouble)));
                return Math.Abs(leftDouble - rightDouble) <= 1e-9d * scale;
            }
            if (left is Vector2 leftVector2 && right is Vector2 rightVector2)
            {
                return FloatApproximately(leftVector2.x, rightVector2.x)
                    && FloatApproximately(leftVector2.y, rightVector2.y);
            }
            if (left is Vector3 leftVector3 && right is Vector3 rightVector3)
            {
                return FloatApproximately(leftVector3.x, rightVector3.x)
                    && FloatApproximately(leftVector3.y, rightVector3.y)
                    && FloatApproximately(leftVector3.z, rightVector3.z);
            }
            if (left is Vector4 leftVector4 && right is Vector4 rightVector4)
            {
                return FloatApproximately(leftVector4.x, rightVector4.x)
                    && FloatApproximately(leftVector4.y, rightVector4.y)
                    && FloatApproximately(leftVector4.z, rightVector4.z)
                    && FloatApproximately(leftVector4.w, rightVector4.w);
            }
            if (left is Quaternion leftQuaternion && right is Quaternion rightQuaternion)
            {
                return QuaternionComponentsEqual(leftQuaternion, rightQuaternion)
                    || QuaternionComponentsEqual(
                        leftQuaternion,
                        new Quaternion(
                            -rightQuaternion.x,
                            -rightQuaternion.y,
                            -rightQuaternion.z,
                            -rightQuaternion.w));
            }
            if (left is Color leftColor && right is Color rightColor)
            {
                return FloatApproximately(leftColor.r, rightColor.r)
                    && FloatApproximately(leftColor.g, rightColor.g)
                    && FloatApproximately(leftColor.b, rightColor.b)
                    && FloatApproximately(leftColor.a, rightColor.a);
            }
            if (left is IList leftList && right is IList rightList)
            {
                if (leftList.Count != rightList.Count)
                {
                    return false;
                }
                for (var index = 0; index < leftList.Count; index++)
                {
                    if (!ValuesEqual(leftList[index], rightList[index]))
                    {
                        return false;
                    }
                }
                return true;
            }
            var describedLeft = DescribePropertyValue(left);
            var describedRight = DescribePropertyValue(right);
            return JToken.DeepEquals(
                describedLeft == null ? JValue.CreateNull() : JToken.FromObject(describedLeft),
                describedRight == null ? JValue.CreateNull() : JToken.FromObject(describedRight));
        }

        internal static bool ValuesExactlyEqual(object left, object right)
        {
            if (ReferenceEquals(left, right))
            {
                return true;
            }
            if (left == null || right == null)
            {
                return false;
            }
            if (left is UnityEngine.Object leftObject && right is UnityEngine.Object rightObject)
            {
                return leftObject == rightObject;
            }
            if (left is IList leftList && right is IList rightList)
            {
                if (leftList.Count != rightList.Count)
                {
                    return false;
                }
                for (var index = 0; index < leftList.Count; index++)
                {
                    if (!ValuesExactlyEqual(leftList[index], rightList[index]))
                    {
                        return false;
                    }
                }
                return true;
            }
            var describedLeft = DescribePropertyValue(left);
            var describedRight = DescribePropertyValue(right);
            return JToken.DeepEquals(
                describedLeft == null ? JValue.CreateNull() : JToken.FromObject(describedLeft),
                describedRight == null ? JValue.CreateNull() : JToken.FromObject(describedRight));
        }

        private static bool QuaternionComponentsEqual(Quaternion left, Quaternion right)
        {
            return FloatApproximately(left.x, right.x)
                && FloatApproximately(left.y, right.y)
                && FloatApproximately(left.z, right.z)
                && FloatApproximately(left.w, right.w);
        }

        private static bool FloatApproximately(float left, float right)
        {
            // Parent-space/world-space conversion commonly introduces tiny
            // absolute drift around zero where Mathf.Approximately is purely
            // relative and therefore too strict for persisted Transform reads.
            return Mathf.Approximately(left, right) || Mathf.Abs(left - right) <= 0.000001f;
        }

        internal sealed class MutationCleanupResult
        {
            private MutationCleanupResult(bool restored, string stage, string detail)
            {
                Restored = restored;
                Stage = stage ?? string.Empty;
                Detail = detail ?? string.Empty;
            }

            internal bool Restored { get; private set; }
            internal string Stage { get; private set; }
            internal string Detail { get; private set; }

            internal static MutationCleanupResult Completed()
            {
                return new MutationCleanupResult(true, "verified", "The pre-state was restored and verified.");
            }

            internal static MutationCleanupResult Failed(string stage, string detail)
            {
                return new MutationCleanupResult(false, stage, detail);
            }
        }

        internal static MutationCleanupResult RestoreFailedMutation(
            int undoGroup,
            SavedSceneSnapshot beforeScene,
            string gameObjectPath,
            Func<GameObject, bool> verifyObject,
            int gameObjectInstanceId = 0)
        {
            var cleanupStage = "undo_flush";
            try
            {
                Undo.FlushUndoRecordObjects();
                cleanupStage = "undo_revert";
                Undo.RevertAllDownToGroup(undoGroup);
                cleanupStage = "scene_readback";
                var cleanup = SceneObjectCopyCore.ResolveLoadedSceneSnapshot(
                    beforeScene.Scene,
                    "component mutation cleanup");
                if (cleanup.Guid != beforeScene.Guid
                    || cleanup.Handle != beforeScene.Handle)
                {
                    return MutationCleanupResult.Failed("scene_identity", "The restored scene identity did not match the pre-state.");
                }
                cleanupStage = "object_readback";
                var restoredObject = gameObjectInstanceId != 0
                    ? ResolveLiveGameObject(gameObjectInstanceId, cleanup)
                    : SceneObjectCopyCore.ResolveUniqueGameObject(cleanup.Scene, gameObjectPath, "component target cleanup");
                cleanupStage = "pre_state_verification";
                if (verifyObject != null && !verifyObject(restoredObject))
                {
                    return MutationCleanupResult.Failed("pre_state_verification", "The restored object did not match the captured pre-state value.");
                }
                return MutationCleanupResult.Completed();
            }
            catch (Exception cleanupException)
            {
                return MutationCleanupResult.Failed(cleanupStage, SafeExceptionMessage(cleanupException));
            }
        }

        internal static VRCForgeToolResult FailedMutationResult(
            string errorCode,
            string action,
            string failureStage,
            Exception failure,
            SavedSceneSnapshot beforeScene,
            MutationCleanupResult cleanup,
            bool? mutationApplied)
        {
            var restored = cleanup != null && cleanup.Restored;
            var failureDetail = SafeExceptionMessage(failure);
            var rootFailure = UnwrapException(failure);
            var message = restored
                ? $"{action} failed at {failureStage}: {failureDetail} The verified pre-state was restored."
                : $"{action} failed at {failureStage}: {failureDetail} Atomic cleanup could not be verified; checkpoint recovery requires user approval.";
            return VRCForgeToolResult.FailedWithException(
                errorCode,
                message,
                failure,
                new
                {
                    action,
                    failureLayer = "unity_editor_tool",
                    failureStage,
                    failureType = rootFailure == null ? string.Empty : rootFailure.GetType().FullName,
                    failureDetail,
                    scenePath = beforeScene == null ? string.Empty : beforeScene.Path,
                    mutationStarted = true,
                    mutationApplied,
                    writeState = mutationApplied == true
                        ? "applied_in_memory_before_failure"
                        : "application_unknown_before_failure",
                    restored,
                    cleanupVerified = restored,
                    cleanupStage = cleanup == null ? "not_run" : cleanup.Stage,
                    cleanupDetail = cleanup == null ? "Atomic cleanup did not return a result." : cleanup.Detail,
                    committed = restored ? (bool?)false : null,
                    commitState = restored ? "rolled_back" : "unknown",
                    requestMayHaveCommitted = !restored,
                    checkpointRecoveryRequired = !restored
                });
        }

        internal static JObject InspectFailedPropertyTarget(string path)
        {
            return string.IsNullOrWhiteSpace(path?.Trim('/', '\\'))
                ? ToolFailureGuidance.Instruction("Select the exact GameObject hierarchy path whose component you want to inspect.")
                : ToolFailureGuidance.Call("vrcforge_get_gameobject", new JObject
                {
                    ["projectPath"] = CheckpointPrepareTool.ProjectRoot(), ["gameObjectPath"] = path,
                });
        }

        internal static string SafeExceptionMessage(Exception exception)
        {
            var root = UnwrapException(exception);
            var message = root == null || string.IsNullOrWhiteSpace(root.Message)
                ? "Unity component operation failed without an exception message."
                : root.Message.Trim();
            return message.Length <= 1024 ? message : message.Substring(0, 1024);
        }

        private static Exception UnwrapException(Exception exception)
        {
            var current = exception;
            while (current is TargetInvocationException invocation && invocation.InnerException != null)
            {
                current = invocation.InnerException;
            }
            return current;
        }
    }

    [VRCForgeCommand(
        toolId: "vrc_get_property",
        Summary = "when-to-use: for MA configuration prefer vrc_inspect_modular_avatar_component and vrc_add_modular_avatar_component (action=update for existing); for VRCFury prefer the scan/preview entry and vrc_create_component_feature (new Toggle/Armature Link only; existing-feature edits are unsupported). For ordinary Unity components, read a direct component property, a serialized leaf path, or a bounded batch of exact component identities and simple properties. when-NOT-to-use: do not write or mix scalar paths with batch queries. Negative example: changing a nested value requires the approved setter.",
        Access = VRCForgeCommandAccess.ReadOnly
    )]
    public static class GetPropertyTool
    {
        public const string ToolName = "vrc_get_property";

        public class GetPropertyParameters
        {
            [VRCForgeInput("Filter serialized leaves by paths, types, fields, offset and limit.", IsRequired = false)]
            public JObject scan { get; set; }

            [VRCForgeInput("Optional mutually exclusive batch: exact bound component identities and propertyNames; 1–128 rows, at most 512 simple properties. Scalar fields below are required only when queries is absent.", IsRequired = false)]
            public JArray queries { get; set; }

            [VRCForgeInput("Full hierarchy path (e.g. 'Avatar/Body') or unique name of the GameObject (optional if globalObjectId is provided).", IsRequired = false)]
            public string gameObjectPath { get; set; } = "";

            [VRCForgeInput("Optional loaded scene asset path (e.g. 'Assets/Scenes/Main.unity') to scope lookup.", IsRequired = false)]
            public string scenePath { get; set; } = "";

            [VRCForgeInput("Optional Unity GlobalObjectId string to resolve the target directly without hierarchy path.", IsRequired = false)]
            public string globalObjectId { get; set; } = "";

            [VRCForgeInput("Component type. Fully-qualified (e.g. 'UnityEngine.SkinnedMeshRenderer') or unique short name.", IsRequired = true)]
            public string componentType { get; set; } = "";

            [VRCForgeInput("Field/property name or serialized leaf path alternative; provide exactly one of this and serializedPropertyPath.", IsRequired = false)]
            public string propertyPath { get; set; }

            [VRCForgeInput("Serialized leaf path alternative for private/public serialized fields, nested values, and array elements (e.g. 'settings.enabled' or 'entries.Array.data[0].weight'). Mutually exclusive with propertyPath.", IsRequired = false)]
            public string serializedPropertyPath { get; set; }

            [VRCForgeInput("Which component instance to read when several of the same type exist (default 0).", IsRequired = false)]
            public int? componentIndex { get; set; } = 0;

            [VRCForgeInput("Maximum collection items to return (1-2000, default 50). The result reports total/returned counts and truncation.", IsRequired = false)]
            public int? maxItems { get; set; } = 50;

            [VRCForgeInput("If true, return only the authoritative saved-scene checkpoint scope for this scalar component property without invoking its getter. Not supported with queries.", IsRequired = false)]
            public bool? includeCheckpointScope { get; set; } = false;

            [VRCForgeInput("Include the scene content digest in checkpoint scope (default true). Set false when only persistence ownership is needed.", IsRequired = false)]
            public bool? includeSceneDigest { get; set; } = true;
        }

        public static object HandleCommand(JObject @params)
        {
            if (@params != null && @params.ContainsKey("scan"))
                return @params.Count == 1 && @params["scan"] is JObject scan ? UnityEditPlan.Read(scan)
                    : VRCForgeToolResult.Failed("Supply only scan for active scene fields.");
            if (@params != null && @params.ContainsKey("queries"))
            {
                if (@params.Value<bool?>("includeCheckpointScope") == true)
                    return VRCForgeToolResult.Failed("includeCheckpointScope requires one scalar component property; it cannot be combined with queries.");
                if (!string.IsNullOrWhiteSpace(@params.Value<string>("serializedPropertyPath")))
                    return VRCForgeToolResult.Failed("serializedPropertyPath requires one scalar component property; it cannot be combined with queries.");
                return UnityComponentPropertyBatch.Handle(@params);
            }
            var p = (@params ?? new JObject()).ToObject<GetPropertyParameters>() ?? new GetPropertyParameters();
            try
            {
                var go = ComponentCrudCore.ResolveGameObject(p.gameObjectPath, p.scenePath, p.globalObjectId);
                var type = ComponentCrudCore.ResolveComponentType(p.componentType);
                var component = ComponentCrudCore.ResolveComponent(go, type, p.componentIndex ?? 0);
                var propertyPath = ComponentCrudCore.ResolvePropertyPath(p.propertyPath, p.serializedPropertyPath);
                var serializedPath = !string.IsNullOrWhiteSpace(p.serializedPropertyPath);
                // Native components expose serialized leaves without CLR backing fields.
                // Keep the existing member requirement for managed scripts and write scopes.
                MemberInfo member = null;
                if (!serializedPath)
                    member = ComponentCrudCore.ResolveMember(component.GetType(), propertyPath);
                else if (component is MonoBehaviour || p.includeCheckpointScope == true)
                    member = ComponentCrudCore.ResolveSerializedRootField(component.GetType(), propertyPath);
                if (p.includeCheckpointScope == true)
                {
                    var scene = ComponentCrudCore.ResolveSavedSceneFor(component.gameObject, p.includeSceneDigest != false);
                    object checkpointScope;
                    if (serializedPath)
                    {
                        using (var serialized = new SerializedObject(component))
                        {
                            var property = ComponentCrudCore.ResolveSerializedProperty(serialized, propertyPath);
                            ComponentCrudCore.ReadSerializedPropertyValue(property);
                            checkpointScope = ComponentCrudCore.BuildPropertyCheckpointScope(component, member, p.componentIndex ?? 0, propertyPath, scene, property);
                        }
                    }
                    else
                    {
                        checkpointScope = ComponentCrudCore.BuildPropertyCheckpointScope(component, member, p.componentIndex ?? 0, propertyPath, scene);
                    }
                    return VRCForgeToolResult.Completed("Read the resolved component property's checkpoint scope without invoking its getter.", new
                    {
                        gameObjectPath = ComponentCrudCore.GetHierarchyPath(component.gameObject.transform),
                        componentType = component.GetType().FullName,
                        componentIndex = p.componentIndex ?? 0,
                        propertyPath,
                        serializedPropertyPath = serializedPath ? propertyPath : null,
                        checkpointScope
                    });
                }
                object value;
                string valueType;
                if (serializedPath)
                {
                    using (var serialized = new SerializedObject(component))
                    {
                        var serializedProperty = ComponentCrudCore.ResolveSerializedProperty(serialized, propertyPath);
                        value = ComponentCrudCore.ReadSerializedPropertyValue(serializedProperty);
                        valueType = serializedProperty.type;
                    }
                }
                else
                {
                    value = ComponentCrudCore.GetReadOnlyMemberValue(component, member);
                    valueType = ComponentCrudCore.GetMemberType(member).FullName;
                }
                var maxItems = p.maxItems ?? 50;
                if (maxItems < 1 || maxItems > 2000)
                {
                    return VRCForgeToolResult.Failed("maxItems must be between 1 and 2000.");
                }
                var enumValues = new Dictionary<string, object>();
                var propertyValue = ComponentCrudCore.DescribeValue(
                    value,
                    maxItems,
                    out var returnedItemCount,
                    out var valueItemCount,
                    out var valueTruncated,
                    out var valueIncomplete,
                    enumValues);

                var payload = new
                {
                    gameObjectPath = ComponentCrudCore.GetHierarchyPath(go.transform),
                    componentType = component.GetType().FullName,
                    componentIndex = p.componentIndex ?? 0,
                    propertyPath,
                    serializedPropertyPath = serializedPath ? propertyPath : null,
                    valueType,
                    propertyValue,
                    enumValues,
                    returnedItemCount = returnedItemCount >= 0 ? (int?)returnedItemCount : null,
                    valueItemCount = valueItemCount >= 0 ? (int?)valueItemCount : null,
                    valueTruncated,
                    valueIncomplete
                };

                return VRCForgeToolResult.Completed(
                    $"{component.GetType().Name}.{propertyPath} = {payload.propertyValue ?? "null"}",
                    payload);
            }
            catch (ComponentCrudCore.GameObjectAmbiguousException ex)
            {
                return ComponentCrudCore.TargetLookupFailureResult(ex, false, "get_property", p.gameObjectPath, p.scenePath, p.globalObjectId);
            }
            catch (ComponentCrudCore.GameObjectNotFoundException ex)
            {
                return ComponentCrudCore.TargetLookupFailureResult(ex, false, "get_property", p.gameObjectPath, p.scenePath, p.globalObjectId);
            }
            catch (Exception ex)
            {
                var reason = ComponentCrudCore.SafeExceptionMessage(ex);
                var path = string.IsNullOrWhiteSpace(p.propertyPath) ? p.serializedPropertyPath : p.propertyPath;
                return VRCForgeToolResult.FailedWithException(
                    "component_property_read_failed",
                    $"Get property failed: {reason}",
                    ex,
                    new
                    {
                        what = $"Could not read '{path}' on '{p.gameObjectPath}' ({p.componentType}).",
                        why = reason,
                        failureLayer = "unity_editor_tool",
                        failurePhase = p.includeCheckpointScope == true ? "checkpoint_scope" : "property_read",
                        gameObjectPath = p.gameObjectPath,
                        componentType = p.componentType,
                        componentIndex = p.componentIndex ?? 0,
                        propertyPath = p.propertyPath,
                        serializedPropertyPath = p.serializedPropertyPath,
                        next = ComponentCrudCore.InspectFailedPropertyTarget(p.gameObjectPath),
                    });
            }
        }
    }

    [VRCForgeCommand(
        toolId: "vrc_inspect_skinned_mesh_deformation",
        Summary = "when-to-use: measure evaluated geometry with clothing active, including matched regional topology, chest landmarks and adjacent garment fit, or signed foot and shoe-plane heights. when-NOT-to-use: do not change weights or infer unevaluated build-time drivers.",
        Access = VRCForgeCommandAccess.ReadOnly
    )]
    public static class InspectSkinnedMeshDeformationTool
    {
        public const string ToolName = "vrc_inspect_skinned_mesh_deformation";

        public class InspectSkinnedMeshDeformationParameters
        {
            [VRCForgeInput("Full hierarchy path or unique name of the GameObject with a SkinnedMeshRenderer.", IsRequired = true)]
            public string gameObjectPath { get; set; } = "";

            [VRCForgeInput("Which SkinnedMeshRenderer instance to inspect when several exist (default 0).", IsRequired = false)]
            public int? componentIndex { get; set; } = 0;

            [VRCForgeInput("Exact weighted bone hierarchy path under the target Animator.", IsRequired = false)]
            public string boneRegion { get; set; }

            [VRCForgeInput("Include up to five active BlendShapes ranked by displacement on the anomalous measured region (default true).", IsRequired = false)]
            public bool includeSuspectBlendshapes { get; set; } = true;

            [VRCForgeInput("Exact path of a separate reference SkinnedMeshRenderer with the same indexed rest geometry. Requires boneRegion.", IsRequired = false)]
            public string referenceGameObjectPath { get; set; }

            [VRCForgeInput("Exact verified clothing renderer paths for upper arm, forearm, thigh, or calf coverage. Exclude accessories. Pass an empty list only when no clothing is present.", IsRequired = false)]
            public string[] clothingRendererPaths { get; set; }

            [VRCForgeInput("Exact footwear renderer paths beneath the avatar. Requires a foot region and referencePlane.", IsRequired = false)]
            public string[] footwearRendererPaths { get; set; }

            [VRCForgeInput("Optional Unity world reference plane with point and normal vectors. Valid for any explicitly selected bone region.", IsRequired = false)]
            public JObject referencePlane { get; set; }

            [VRCForgeInput("Exact BlendShape names whose authored deltas identify the chest measurement patch. Requires a chest reference.", IsRequired = false)]
            public string[] chestBlendshapeNames { get; set; }

            [VRCForgeInput("Exact members from chestBlendshapeNames proven mutually exclusive by the author's default animation. Omit for authored combinations.", IsRequired = false)]
            public string[] exclusiveChestBlendshapeNames { get; set; }

            [VRCForgeInput("Exact BlendShape names to read as a generic evaluated group on any explicitly selected region.", IsRequired = false)]
            public string[] blendshapeNames { get; set; }

            [VRCForgeInput("Exact members from blendshapeNames that the caller has proven mutually exclusive. Omit when combinations are authored.", IsRequired = false)]
            public string[] exclusiveBlendshapeNames { get; set; }

            [VRCForgeInput("False when chest shape metrics do not apply; still measures the two tape lines and signed projection.", IsRequired = false)]
            public bool measureChestShape { get; set; } = true;

            [VRCForgeInput("Exact garment renderer paths in anatomical order, closest to the chest first. Include authored inactive layers when they must be accounted for.", IsRequired = false)]
            public string[] orderedLayerRendererPaths { get; set; }

            [VRCForgeInput("Compare every supplied outer Renderer directly against the selected inner Renderer instead of only adjacent ordered pairs.", IsRequired = false)]
            public bool compareEachLayerToInner { get; set; }
        }

        internal static List<Renderer> ResolveLayers(SkinnedMeshRenderer body, string[] paths)
        {
            if (paths == null) return null;
            if (paths.Length == 0 || paths.Distinct(StringComparer.Ordinal).Count() != paths.Length)
                throw new ArgumentException("Layer fit requires distinct exact renderer paths.");
            var avatar = body.GetComponentInParent<Animator>(true);
            if (avatar == null) throw new ArgumentException("Layer fit requires an enclosing Avatar Animator.");
            var layers = new List<Renderer>();
            foreach (var path in paths)
            {
                var target = ComponentCrudCore.ResolveGameObject(path);
                if (!string.Equals(ComponentCrudCore.GetHierarchyPath(target.transform), path?.Trim('/'), StringComparison.Ordinal)
                    || !target.transform.IsChildOf(avatar.transform))
                    throw new ArgumentException($"Layer path is not exact or is outside the target Avatar: '{path}'.");
                var renderers = target.GetComponents<Renderer>();
                if (renderers.Length != 1 || renderers[0] == body || layers.Contains(renderers[0]))
                    throw new ArgumentException($"Layer path must identify one distinct outer Renderer: '{path}'.");
                layers.Add(renderers[0]);
            }
            return layers;
        }

        private static bool Finite(Vector3 value)
        {
            return IsFinite(value.x) && IsFinite(value.y) && IsFinite(value.z);
        }

        private static bool IsFinite(float value)
        {
            return !float.IsNaN(value) && !float.IsInfinity(value);
        }

        private static object VectorPayload(Vector3 value)
        {
            return new { x = value.x, y = value.y, z = value.z };
        }

        private static object Aabb(Vector3[] vertices, Matrix4x4 transform, out int finiteCount, out float[] distances)
        {
            var finite = new List<Vector3>();
            for (var i = 0; i < (vertices ?? new Vector3[0]).Length; i++)
            {
                if (Finite(vertices[i])) finite.Add(vertices[i]);
            }
            finiteCount = finite.Count;
            if (finite.Count == 0)
            {
                distances = new float[0];
                return new { min = new { x = 0f, y = 0f, z = 0f }, max = new { x = 0f, y = 0f, z = 0f }, center = new { x = 0f, y = 0f, z = 0f }, size = new { x = 0f, y = 0f, z = 0f } };
            }
            var min = finite[0];
            var max = finite[0];
            var centroid = Vector3.zero;
            foreach (var vertex in finite)
            {
                min = Vector3.Min(min, vertex);
                max = Vector3.Max(max, vertex);
                centroid += vertex;
            }
            centroid /= finite.Count;
            distances = finite.Select(vertex => Vector3.Distance(vertex, centroid)).OrderBy(value => value).ToArray();
            return new
            {
                min = VectorPayload(min),
                max = VectorPayload(max),
                center = VectorPayload((min + max) * 0.5f),
                size = VectorPayload(max - min),
                centroid = VectorPayload(centroid)
            };
        }

        private static object DistanceSummary(float[] distances)
        {
            if (distances == null || distances.Length == 0)
            {
                return new { p50 = 0f, p95 = 0f, p99 = 0f, max = 0f };
            }
            float At(double percentile)
            {
                var index = Mathf.Clamp((int)Math.Ceiling(percentile * distances.Length) - 1, 0, distances.Length - 1);
                return distances[index];
            }
            return new { p50 = At(0.50), p95 = At(0.95), p99 = At(0.99), max = distances[distances.Length - 1] };
        }

        private static float[] RowMajor(Matrix4x4 matrix)
        {
            var values = new float[16];
            for (var row = 0; row < 4; row++)
                for (var column = 0; column < 4; column++)
                    values[row * 4 + column] = matrix[row, column];
            return values;
        }

        private static float MaxAbsDeviationFromIdentity(Matrix4x4 matrix)
        {
            var max = 0f;
            for (var row = 0; row < 4; row++)
                for (var column = 0; column < 4; column++)
                    max = Mathf.Max(max, Mathf.Abs(matrix[row, column] - (row == column ? 1f : 0f)));
            return max;
        }

        public static object HandleCommand(JObject @params)
        {
            var p = (@params ?? new JObject()).ToObject<InspectSkinnedMeshDeformationParameters>()
                ?? new InspectSkinnedMeshDeformationParameters();
            Mesh baked = null;
            try
            {
                var go = ComponentCrudCore.ResolveGameObject(p.gameObjectPath);
                var componentIndex = p.componentIndex ?? 0;
                var renderer = ComponentCrudCore.ResolveComponent(go, typeof(SkinnedMeshRenderer), componentIndex) as SkinnedMeshRenderer;
                if (renderer == null) throw new InvalidOperationException("The requested component is not a SkinnedMeshRenderer.");
                if (renderer.sharedMesh == null) throw new InvalidOperationException("The SkinnedMeshRenderer has no shared mesh.");
                baked = new Mesh { name = "VRCForge_DeformationReadback_Temporary" };
                renderer.BakeMesh(baked, false);
                var restVertices = SkinnedMeshRegionInspection.SourceVectors(renderer.sharedMesh);
                var playVertices = baked.vertices ?? new Vector3[0];
                var chestOptions = p.chestBlendshapeNames != null || p.exclusiveChestBlendshapeNames != null || !p.measureChestShape;
                if (!string.IsNullOrWhiteSpace(p.boneRegion))
                    return SkinnedMeshRegionInspection.Measure(renderer, componentIndex, p, restVertices, playVertices, baked.normals);
                if (chestOptions || p.orderedLayerRendererPaths != null || p.referenceGameObjectPath != null || p.clothingRendererPaths != null || p.footwearRendererPaths != null || p.referencePlane != null)
                    throw new ArgumentException("Reference, layer and plane measurements require boneRegion.");
                var failure = SkinnedMeshRegionInspection.AlignmentFailure(renderer.sharedMesh, restVertices,
                    playVertices, renderer.sharedMesh.GetBonesPerVertex().Length);
                if (failure != null) return failure;
                int restFiniteCount, playFiniteCount, worldFiniteCount;
                float[] restDistances, playDistances, worldDistances;
                var restAabb = Aabb(restVertices, Matrix4x4.identity, out restFiniteCount, out restDistances);
                var playAabb = Aabb(playVertices, Matrix4x4.identity, out playFiniteCount, out playDistances);
                var worldVertices = playVertices.Select(renderer.transform.localToWorldMatrix.MultiplyPoint3x4).ToArray();
                var worldAabb = Aabb(worldVertices, Matrix4x4.identity, out worldFiniteCount, out worldDistances);
                var rendererBones = renderer.bones ?? new Transform[0];
                var bindposes = renderer.sharedMesh.bindposes ?? new Matrix4x4[0];
                var translations = new List<float>();
                var deviations = new List<float>();
                var determinants = new List<float>();
                for (var i = 0; i < rendererBones.Length && i < bindposes.Length; i++)
                {
                    var bone = rendererBones[i];
                    if (bone == null) continue;
                    var reconstructed = renderer.transform.worldToLocalMatrix * bone.localToWorldMatrix * bindposes[i];
                    translations.Add(new Vector3(reconstructed.m03, reconstructed.m13, reconstructed.m23).magnitude);
                    deviations.Add(MaxAbsDeviationFromIdentity(reconstructed));
                    determinants.Add(reconstructed.determinant);
                }
                var metricCount = translations.Count;
                return VRCForgeToolResult.Completed(
                    $"Baked deformation metrics for '{renderer.sharedMesh.name}' without modifying assets.",
                    new
                    {
                        action = "inspect_skinned_mesh_deformation",
                        gameObjectPath = ComponentCrudCore.GetHierarchyPath(go.transform),
                        componentIndex,
                        meshName = renderer.sharedMesh.name,
                        currentPlayMode = Application.isPlaying,
                        blendshapeSyncCoverage = BlendshapeDriverScanner.InspectSameNamedShapeDriverCoverage(renderer),
                        blendshapeGroup = SkinnedMeshGeometryPrimitives.MeasureBlendshapeGroup(
                            renderer, p.blendshapeNames, p.exclusiveBlendshapeNames),
                        rest = new { vertexCount = restVertices.Length, finiteVertexCount = restFiniteCount, aabb = restAabb, distanceSummary = DistanceSummary(restDistances) },
                        play = new { vertexCount = playVertices.Length, finiteVertexCount = playFiniteCount, aabb = playAabb, distanceSummary = DistanceSummary(playDistances) },
                        world = new { finiteVertexCount = worldFiniteCount, aabb = worldAabb, distanceSummary = DistanceSummary(worldDistances) },
                        usedBoneReconstructedSkinMatrix = new
                        {
                            sampleCount = metricCount,
                            maxTranslationMagnitude = translations.Count == 0 ? 0f : translations.Max(),
                            maxAbsDeviation = deviations.Count == 0 ? 0f : deviations.Max(),
                            determinantMin = determinants.Count == 0 ? 1f : determinants.Min(),
                            determinantMax = determinants.Count == 0 ? 1f : determinants.Max()
                        }
                    });
            }
            catch (SkinnedMeshRegionInspection.VertexAlignmentException ex)
            {
                return ex.Failure;
            }
            catch (Exception ex)
            {
                return VRCForgeToolResult.FailedWithException("skinned_mesh_deformation_inspection_failed", $"Inspect skinned mesh deformation failed: {ex.Message}", ex);
            }
            finally
            {
                if (baked != null) UnityEngine.Object.DestroyImmediate(baked);
            }
        }
    }

    [VRCForgeCommand(
        toolId: "vrc_remap_skinned_mesh_bone",
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "Replace weighted slots of one SkinnedMeshRenderer with exact target Transforms in one Undo; preserves mesh, bindposes, and rootBone.")]
    public static class RemapSkinnedMeshBoneTool
    {
        public const string ToolName = "vrc_remap_skinned_mesh_bone";

        public class Parameters
        {
            [VRCForgeInput("Full hierarchy path of the GameObject with the SkinnedMeshRenderer.", IsRequired = true)] public string gameObjectPath { get; set; } = "";
            [VRCForgeInput("Renderer component index (default 0).", IsRequired = false)] public int? componentIndex { get; set; } = 0;
            [VRCForgeInput("Exact zero-based renderer bones[] index to replace.", IsRequired = false)] public int? boneIndex { get; set; }
            [VRCForgeInput("Exact sharedMesh.name expected on the renderer before replacement.", IsRequired = true)] public string expectedMeshName { get; set; } = "";
            [VRCForgeInput("Exact current bone hierarchy path required before replacement.", IsRequired = false)] public string expectedCurrentBonePath { get; set; } = "";
            [VRCForgeInput("Exact target Transform hierarchy path.", IsRequired = false)] public string targetBonePath { get; set; } = "";
            [VRCForgeInput("Array of exact boneIndex, expectedCurrentBonePath and targetBonePath mappings, instead of a single slot.", IsRequired = false)]
            public JArray items { get; set; }
            [VRCForgeInput("Only validate and return the planned replacement.", IsRequired = false)] public bool? preview { get; set; } = false;
        }

        private static HashSet<int> WeightedSlots(Mesh mesh)
        {
            var slots = new HashSet<int>();
            var weights = mesh.GetAllBoneWeights();
            try
            {
                foreach (var weight in weights)
                    if (weight.weight > 0f) slots.Add(weight.boneIndex);
                return slots;
            }
            finally
            {
                if (weights.IsCreated) weights.Dispose();
            }
        }

        private static bool MatricesExactlyEqual(Matrix4x4[] left, Matrix4x4[] right)
        {
            if (left == null || right == null || left.Length != right.Length) return left == right;
            for (var index = 0; index < left.Length; index++)
            {
                for (var row = 0; row < 4; row++)
                {
                    for (var column = 0; column < 4; column++)
                    {
                        if (left[index][row, column] != right[index][row, column]) return false;
                    }
                }
            }
            return true;
        }

        private static string ObjectId(UnityEngine.Object value)
        {
            return value == null ? string.Empty : GlobalObjectId.GetGlobalObjectIdSlow(value).ToString();
        }

        private static float[] RowMajor(Matrix4x4 matrix)
        {
            var values = new float[16];
            for (var row = 0; row < 4; row++)
            {
                for (var column = 0; column < 4; column++)
                {
                    values[row * 4 + column] = matrix[row, column];
                }
            }
            return values;
        }

        private static float MaxAbsDeviationFromIdentity(Matrix4x4 matrix)
        {
            var max = 0f;
            for (var row = 0; row < 4; row++)
            {
                for (var column = 0; column < 4; column++)
                {
                    max = Mathf.Max(max, Mathf.Abs(matrix[row, column] - (row == column ? 1f : 0f)));
                }
            }
            return max;
        }

        private static object SkinningMetrics(SkinnedMeshRenderer renderer, Transform bone, Matrix4x4 bindpose)
        {
            var reconstructed = renderer.transform.worldToLocalMatrix * bone.localToWorldMatrix * bindpose;
            var maxAbsDeviation = MaxAbsDeviationFromIdentity(reconstructed);
            return new
            {
                rendererWorldToLocal = RowMajor(renderer.transform.worldToLocalMatrix),
                boneLocalToWorld = RowMajor(bone.localToWorldMatrix),
                bindpose = RowMajor(bindpose),
                reconstructedSkinMatrix = RowMajor(reconstructed),
                translationMagnitude = new Vector3(reconstructed.m03, reconstructed.m13, reconstructed.m23).magnitude,
                maxAbsDeviation,
                determinant = reconstructed.determinant,
                nearIdentity = maxAbsDeviation <= 0.001f
            };
        }

        public static object HandleCommand(JObject @params)
        {
            var p = (@params ?? new JObject()).ToObject<Parameters>() ?? new Parameters();
            SavedSceneSnapshot beforeScene = null;
            var undoGroup = -1;
            var mutationStarted = false;
            var mutationApplied = false;
            var failureStage = "validation";
            var rendererPath = string.Empty;
            SkinnedMeshRenderer renderer = null;
            Transform[] bones = null;
            Matrix4x4[] originalBindposes = null;
            Transform originalRootBone = null;
            Mesh originalMesh = null;
            try
            {
                rendererPath = ComponentCrudCore.NormalizePath(p.gameObjectPath);
                if (string.IsNullOrWhiteSpace(rendererPath) || string.IsNullOrWhiteSpace(p.expectedMeshName))
                    throw new InvalidOperationException("gameObjectPath and expectedMeshName are required.");
                var componentIndex = p.componentIndex ?? 0;
                if (componentIndex < 0) throw new InvalidOperationException("componentIndex must be non-negative.");
                if (p.items != null && (p.items.Count == 0 || p.boneIndex.HasValue ||
                    !string.IsNullOrEmpty(p.expectedCurrentBonePath) || !string.IsNullOrEmpty(p.targetBonePath)))
                    throw new InvalidOperationException("Supply a single mapping or a non-empty items array, not both.");
                var go = ComponentCrudCore.ResolveGameObject(rendererPath);
                if (!string.Equals(ComponentCrudCore.GetHierarchyPath(go.transform), rendererPath, StringComparison.Ordinal))
                {
                    throw new InvalidOperationException("gameObjectPath must be the exact full hierarchy path; leaf-name fallback is not allowed.");
                }
                renderer = ComponentCrudCore.ResolveComponent(go, typeof(SkinnedMeshRenderer), componentIndex) as SkinnedMeshRenderer;
                if (renderer == null) throw new InvalidOperationException("The requested component is not a SkinnedMeshRenderer.");
                var mesh = renderer.sharedMesh;
                if (mesh == null) throw new InvalidOperationException("The SkinnedMeshRenderer has no shared mesh.");
                if (!string.Equals(mesh.name, p.expectedMeshName.Trim(), StringComparison.Ordinal))
                {
                    throw new InvalidOperationException($"expectedMeshName did not match the live sharedMesh.name ('{mesh.name}').");
                }
                bones = renderer.bones ?? Array.Empty<Transform>();
                beforeScene = ComponentCrudCore.ResolveSavedSceneFor(go);
                originalBindposes = mesh.bindposes;
                originalRootBone = renderer.rootBone;
                originalMesh = mesh;
                var weighted = WeightedSlots(mesh);
                var replacement = bones.ToArray();
                var planned = new JArray();
                var indices = new HashSet<int>();
                var rows = p.items ?? new JArray(new JObject {
                    ["boneIndex"] = p.boneIndex, ["expectedCurrentBonePath"] = p.expectedCurrentBonePath,
                    ["targetBonePath"] = p.targetBonePath });
                foreach (var row in rows)
                {
                    if (!(row is JObject item) || item["boneIndex"]?.Type != JTokenType.Integer ||
                        item["expectedCurrentBonePath"]?.Type != JTokenType.String || item["targetBonePath"]?.Type != JTokenType.String)
                        throw new InvalidOperationException("Each mapping requires an integer boneIndex and both exact paths.");
                    var index = (int)item["boneIndex"];
                    if (index < 0 || index >= bones.Length || index >= originalBindposes.Length || !indices.Add(index))
                        throw new InvalidOperationException($"boneIndex {index} is duplicated or lacks a renderer slot or bindpose.");
                    if (!weighted.Contains(index)) throw new InvalidOperationException($"boneIndex {index} has no positive mesh weight.");
                    var oldBone = bones[index];
                    var expectedPath = ComponentCrudCore.NormalizePath((string)item["expectedCurrentBonePath"]);
                    if (oldBone == null || ComponentCrudCore.GetHierarchyPath(oldBone) != expectedPath)
                        throw new InvalidOperationException($"expectedCurrentBonePath did not match the live bone at index {index}.");
                    var targetPath = ComponentCrudCore.NormalizePath((string)item["targetBonePath"]);
                    var targetBone = SceneObjectCopyCore.ResolveUniqueGameObject(beforeScene.Scene, targetPath, "target bone").transform;
                    if (targetBone == oldBone || ComponentCrudCore.GetHierarchyPath(targetBone) != targetPath)
                        throw new InvalidOperationException($"targetBonePath at {index} must identify a different exact Transform.");
                    replacement[index] = targetBone;
                    planned.Add(JObject.FromObject(new {
                        boneIndex = index, expectedCurrentBonePath = expectedPath, targetBonePath = targetPath,
                        currentSkinningMetrics = SkinningMetrics(renderer, oldBone, originalBindposes[index]),
                        targetSkinningMetrics = SkinningMetrics(renderer, targetBone, originalBindposes[index])
                    }));
                }
                var payload = JObject.FromObject(new {
                    action = "remap_skinned_mesh_bone", preview = p.preview ?? false, gameObjectPath = rendererPath, componentIndex,
                    expectedMeshName = mesh.name, meshName = mesh.name, bindposeCount = originalBindposes.Length,
                    rendererBoneCount = bones.Length, preservesMesh = true, preservesBindposes = true, preservesRootBone = true
                });
                if (p.items == null) payload.Merge(planned[0]);
                else payload["items"] = planned;
                if (p.preview ?? false)
                    return VRCForgeToolResult.Completed($"Preview: validated {planned.Count} weighted bone slots.", payload);

                Undo.IncrementCurrentGroup();
                undoGroup = Undo.GetCurrentGroup();
                Undo.SetCurrentGroupName("VRCForge: Remap SkinnedMeshRenderer Bone");
                Undo.RecordObject(renderer, "Remap SkinnedMeshRenderer bone");
                mutationStarted = true;
                failureStage = "unity_mutation";
                renderer.bones = replacement;
                mutationApplied = true;
                EditorUtility.SetDirty(renderer);
                EditorUtility.SetDirty(go);
                failureStage = "in_memory_readback";
                var afterScene = ComponentCrudCore.MarkSceneDirtyAndResolve(beforeScene);
                var readbackObject = SceneObjectCopyCore.ResolveUniqueGameObject(afterScene.Scene, rendererPath, "skinned mesh bone remap target");
                var readbackRenderer = ComponentCrudCore.ResolveComponent(readbackObject, typeof(SkinnedMeshRenderer), componentIndex) as SkinnedMeshRenderer;
                var readbackBones = readbackRenderer.bones ?? Array.Empty<Transform>();
                if (!readbackBones.SequenceEqual(replacement)
                    || ObjectId(readbackRenderer.rootBone) != ObjectId(originalRootBone)
                    || ObjectId(readbackRenderer.sharedMesh) != ObjectId(originalMesh)
                    || !MatricesExactlyEqual(readbackRenderer.sharedMesh.bindposes, originalBindposes))
                {
                    throw new InvalidOperationException("The remapped bone did not pass exact in-memory readback or an invariant changed.");
                }
                Undo.FlushUndoRecordObjects();
                Undo.CollapseUndoOperations(undoGroup);
                var journalEntryId = SceneMutationJournal.RecordSkinnedMeshBones(
                    ToolName, "Remap SkinnedMeshRenderer Bones", afterScene.Scene, readbackRenderer, bones, readbackBones);
                var readback = new JObject { ["persisted"] = false, ["inMemory"] = true, ["gameObjectPath"] = rendererPath };
                if (p.items == null) readback["targetBonePath"] = planned[0]["targetBonePath"];
                else readback["items"] = new JArray(indices.Select(i => new JObject {
                    ["boneIndex"] = i, ["targetBonePath"] = ComponentCrudCore.GetHierarchyPath(readbackBones[i]) }));
                payload.Merge(JObject.FromObject(new {
                    changed = true, scenePath = afterScene.Path, sceneMutationJournalId = journalEntryId,
                    coreInstanceId = SceneMutationJournal.EffectiveInstanceId,
                    sceneSaved = false, saved = false, sceneDirty = afterScene.Scene.isDirty,
                    inMemoryReadback = true, readbackVerified = true, persistedReadback = false,
                    verified = true, mutationStarted = true, committed = true, commitState = "committed",
                    persistenceState = "in_memory", readbackState = "verified",
                    checkpointRecoveryRequired = false,
                    sceneSaveNotice = SceneObjectCopyCore.SceneNotSavedNotice,
                    note = SceneObjectCopyCore.SceneNotSavedNotice,
                    readback
                }));
                return VRCForgeToolResult.Completed($"Remapped {planned.Count} weighted bone slots ({SceneObjectCopyCore.SceneNotSavedNotice}).", payload);
            }
            catch (Exception ex)
            {
                if (mutationStarted && beforeScene != null && undoGroup >= 0)
                {
                    var cleanup = ComponentCrudCore.RestoreFailedMutation(
                        undoGroup, beforeScene, rendererPath,
                        restoredObject =>
                        {
                            var restored = ComponentCrudCore.ResolveComponent(restoredObject, typeof(SkinnedMeshRenderer), p.componentIndex ?? 0) as SkinnedMeshRenderer;
                            var restoredBones = restored.bones ?? Array.Empty<Transform>();
                            return restoredBones.SequenceEqual(bones)
                                && ObjectId(restored.rootBone) == ObjectId(originalRootBone)
                                && ObjectId(restored.sharedMesh) == ObjectId(originalMesh)
                                && MatricesExactlyEqual(restored.sharedMesh.bindposes, originalBindposes);
                        });
                    return ComponentCrudCore.FailedMutationResult("skinned_bone_remap_failed_after_mutation", "remap_skinned_mesh_bone", failureStage, ex, beforeScene, cleanup, mutationApplied);
                }
                return VRCForgeToolResult.RejectedBeforeMutation("skinned_bone_remap_rejected_before_mutation", $"Skinned mesh bone remap failed: {ex.Message}", "unity_editor_tool", failureStage, exception: ex);
            }
        }
    }

    [VRCForgeCommand(
        toolId: "vrc_inspect_skinned_mesh_bone_usage",
        Summary = "Inspect which SkinnedMeshRenderer bone-array indices are referenced by non-zero mesh weights (read-only).",
        Access = VRCForgeCommandAccess.ReadOnly
    )]
    public static class InspectSkinnedMeshBoneUsageTool
    {
        public const string ToolName = "vrc_inspect_skinned_mesh_bone_usage";

        public class InspectSkinnedMeshBoneUsageParameters
        {
            [VRCForgeInput("Full hierarchy path or unique name of the GameObject with a SkinnedMeshRenderer.", IsRequired = true)]
            public string gameObjectPath { get; set; } = "";

            [VRCForgeInput("Which SkinnedMeshRenderer instance to inspect when several exist (default 0).", IsRequired = false)]
            public int? componentIndex { get; set; } = 0;

            [VRCForgeInput("Minimum positive bone weight to count as used (0 to 1, default 0.000001).", IsRequired = false)]
            public float? minimumWeight { get; set; } = 0.000001f;
        }

        private sealed class BoneUsageAccumulator
        {
            public int InfluenceCount;
            public double TotalWeight;
            public float MaxWeight;
        }

        private static float[] RowMajor(Matrix4x4 matrix)
        {
            var values = new float[16];
            for (var row = 0; row < 4; row++)
            {
                for (var column = 0; column < 4; column++)
                {
                    values[row * 4 + column] = matrix[row, column];
                }
            }
            return values;
        }

        private static float MaxAbsDeviationFromIdentity(Matrix4x4 matrix)
        {
            var max = 0f;
            for (var row = 0; row < 4; row++)
            {
                for (var column = 0; column < 4; column++)
                {
                    max = Mathf.Max(max, Mathf.Abs(matrix[row, column] - (row == column ? 1f : 0f)));
                }
            }
            return max;
        }

        public static object HandleCommand(JObject @params)
        {
            var p = (@params ?? new JObject()).ToObject<InspectSkinnedMeshBoneUsageParameters>()
                ?? new InspectSkinnedMeshBoneUsageParameters();
            try
            {
                var go = ComponentCrudCore.ResolveGameObject(p.gameObjectPath);
                var componentIndex = p.componentIndex ?? 0;
                var renderer = ComponentCrudCore.ResolveComponent(
                    go,
                    typeof(SkinnedMeshRenderer),
                    componentIndex) as SkinnedMeshRenderer;
                if (renderer == null)
                {
                    throw new InvalidOperationException("The requested component is not a SkinnedMeshRenderer.");
                }
                var mesh = renderer.sharedMesh;
                if (mesh == null)
                {
                    throw new InvalidOperationException("The SkinnedMeshRenderer has no shared mesh.");
                }
                var minimumWeight = p.minimumWeight ?? 0.000001f;
                if (float.IsNaN(minimumWeight)
                    || float.IsInfinity(minimumWeight)
                    || minimumWeight < 0.0f
                    || minimumWeight > 1.0f)
                {
                    throw new InvalidOperationException("minimumWeight must be between 0 and 1.");
                }

                var rendererBones = renderer.bones ?? new Transform[0];
                var usage = new Dictionary<int, BoneUsageAccumulator>();
                var outOfRangeWeightCount = 0;
                var bonesPerVertex = mesh.GetBonesPerVertex();
                var allWeights = mesh.GetAllBoneWeights();
                try
                {
                    var weightIndex = 0;
                    for (var vertexIndex = 0; vertexIndex < bonesPerVertex.Length; vertexIndex++)
                    {
                        var influenceCount = bonesPerVertex[vertexIndex];
                        for (var influenceIndex = 0; influenceIndex < influenceCount; influenceIndex++)
                        {
                            var weight = allWeights[weightIndex++];
                            if (weight.weight <= minimumWeight)
                            {
                                continue;
                            }
                            if (weight.boneIndex < 0 || weight.boneIndex >= rendererBones.Length)
                            {
                                outOfRangeWeightCount++;
                                continue;
                            }
                            BoneUsageAccumulator accumulator;
                            if (!usage.TryGetValue(weight.boneIndex, out accumulator))
                            {
                                accumulator = new BoneUsageAccumulator();
                                usage.Add(weight.boneIndex, accumulator);
                            }
                            accumulator.InfluenceCount++;
                            accumulator.TotalWeight += weight.weight;
                            accumulator.MaxWeight = Mathf.Max(accumulator.MaxWeight, weight.weight);
                        }
                    }
                    if (weightIndex != allWeights.Length)
                    {
                        throw new InvalidOperationException(
                            $"Mesh bone-weight traversal consumed {weightIndex} of {allWeights.Length} entries.");
                    }
                }
                finally
                {
                    if (bonesPerVertex.IsCreated)
                    {
                        bonesPerVertex.Dispose();
                    }
                    if (allWeights.IsCreated)
                    {
                        allWeights.Dispose();
                    }
                }

                var usedBones = usage
                    .OrderBy(item => item.Key)
                    .Select(item =>
                    {
                        var bone = rendererBones[item.Key];
                        var bindposes = mesh.bindposes ?? new Matrix4x4[0];
                        var bindposeExists = item.Key < bindposes.Length;
                        var bindpose = bindposeExists ? bindposes[item.Key] : Matrix4x4.identity;
                        var rendererWorldToLocal = renderer.transform.worldToLocalMatrix;
                        var boneLocalToWorld = bone != null ? bone.localToWorldMatrix : Matrix4x4.identity;
                        var reconstructed = rendererWorldToLocal * boneLocalToWorld * bindpose;
                        return new
                        {
                            index = item.Key,
                            name = bone != null ? bone.name : null,
                            gameObjectPath = bone != null ? ComponentCrudCore.GetHierarchyPath(bone) : null,
                            instanceId = bone != null ? bone.GetInstanceID() : 0,
                            missingTransform = bone == null,
                            influenceCount = item.Value.InfluenceCount,
                            totalWeight = item.Value.TotalWeight,
                            maxWeight = item.Value.MaxWeight
                            ,bindposeExists
                            ,bindpose = RowMajor(bindpose)
                            ,rendererLocalToWorld = RowMajor(renderer.transform.localToWorldMatrix)
                            ,rendererWorldToLocal = RowMajor(rendererWorldToLocal)
                            ,boneLocalToWorld = RowMajor(boneLocalToWorld)
                            ,reconstructedSkinMatrix = RowMajor(reconstructed)
                            ,translationMagnitude = new Vector3(reconstructed.m03, reconstructed.m13, reconstructed.m23).magnitude
                            ,maxAbsDeviation = MaxAbsDeviationFromIdentity(reconstructed)
                            ,determinant = reconstructed.determinant
                            ,nearIdentity = bindposeExists && bone != null && MaxAbsDeviationFromIdentity(reconstructed) <= 0.001f
                        };
                    })
                    .ToArray();
                var usedIndices = new HashSet<int>(usage.Keys);
                var unusedBoundBoneCount = rendererBones
                    .Select((bone, index) => new { bone, index })
                    .Count(item => item.bone != null && !usedIndices.Contains(item.index));
                var nullBoneCount = rendererBones.Count(bone => bone == null);
                var rootBone = renderer.rootBone;
                var bindposeCount = mesh.bindposes != null ? mesh.bindposes.Length : 0;
                var usedNullBoneCount = usedBones.Count(item => item.missingTransform);
                var allUsedBonesResolved = usedNullBoneCount == 0;
                var allUsedBindposesResolved = usage.Keys.All(index => index >= 0 && index < bindposeCount);
                // Unity moves the renderer bounds with rootBone, so a root bone in
                // another hierarchy keeps this mesh driven by that other skeleton.
                var rootBoneInRendererHierarchy = rootBone != null && rootBone.root == renderer.transform.root;
                var payload = new
                {
                    action = "inspect_skinned_mesh_bone_usage",
                    gameObjectPath = ComponentCrudCore.GetHierarchyPath(go.transform),
                    componentIndex,
                    meshName = mesh.name,
                    vertexCount = mesh.vertexCount,
                    rendererBoneCount = rendererBones.Length,
                    bindposeCount,
                    rendererLocalToWorld = RowMajor(renderer.transform.localToWorldMatrix),
                    rendererWorldToLocal = RowMajor(renderer.transform.worldToLocalMatrix),
                    capability = new
                    {
                        complete = rendererBones.Length == bindposeCount
                            && rendererBones.All(bone => bone != null)
                            && outOfRangeWeightCount == 0,
                        bonesPresent = rendererBones.Length > 0,
                        bindposesPresent = bindposeCount > 0,
                        boneBindposeCountParity = rendererBones.Length == bindposeCount,
                        allRendererBonesResolved = rendererBones.All(bone => bone != null),
                        noOutOfRangeWeights = outOfRangeWeightCount == 0,
                        usedNullBoneCount,
                        allUsedBonesResolved,
                        allUsedBindposesResolved,
                        rootBoneInRendererHierarchy,
                        mixedChainClosure = rootBone != null
                            && usedBones.All(item => !item.missingTransform
                                && rendererBones[item.index] != null
                                && (rendererBones[item.index] == rootBone || rendererBones[item.index].IsChildOf(rootBone)))
                        ,safeForWeightedRemap = rendererBones.Length == bindposeCount
                            && bindposeCount > 0
                            && allUsedBonesResolved
                            && allUsedBindposesResolved
                            && outOfRangeWeightCount == 0
                            && rootBone != null
                            && rootBoneInRendererHierarchy
                            && usedBones.All(item => !item.missingTransform
                                && (rendererBones[item.index] == rootBone || rendererBones[item.index].IsChildOf(rootBone)))
                    },
                    usedBoneCount = usedBones.Length,
                    usedNullBoneCount,
                    allUsedBonesResolved,
                    allUsedBindposesResolved,
                    unusedBoundBoneCount,
                    nullBoneCount,
                    outOfRangeWeightCount,
                    minimumWeight,
                    rootBonePath = rootBone != null ? ComponentCrudCore.GetHierarchyPath(rootBone) : null,
                    usedBones
                };
                return VRCForgeToolResult.Completed(
                    $"Skinned mesh '{mesh.name}' uses {usedBones.Length} of {rendererBones.Length} renderer bone slots.",
                    payload);
            }
            catch (Exception ex)
            {
                return VRCForgeToolResult.FailedWithException("skinned_mesh_bone_usage_inspection_failed",
                    $"Inspect skinned mesh bone usage failed: {ex.Message}",
                    ex);
            }
        }
    }

    [VRCForgeCommand(
        toolId: "vrc_add_component",
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "when-to-use: for MA configuration prefer vrc_inspect_modular_avatar_component and vrc_add_modular_avatar_component (action=update for existing); for VRCFury prefer the scan/preview entry and vrc_create_component_feature (new Toggle/Armature Link only; existing-feature edits are unsupported). For ordinary Unity components, preview or add one exact resolved Unity Component type to a scene GameObject through approval and checkpoint; the gateway uses a full-project checkpoint for types whose callbacks may affect assets. when-NOT-to-use: do not guess an ambiguous short type name or bypass approval/checkpoint. Negative example: do not treat a custom plugin MonoBehaviour add as a scene-only change."
    )]
    public static class AddComponentTool
    {
        public const string ToolName = "vrc_add_component";

        public class AddComponentParameters
        {
            [VRCForgeInput("Full hierarchy path or unique name of the target GameObject.", IsRequired = false)]
            public string gameObjectPath { get; set; } = "";

            [VRCForgeInput("Exact loaded scene asset path, for disambiguating hierarchy paths.", IsRequired = false)]
            public string scenePath { get; set; } = "";

            [VRCForgeInput("Exact loaded scene GlobalObjectId. The hierarchy path may be omitted.", IsRequired = false)]
            public string globalObjectId { get; set; } = "";

            [VRCForgeInput("Component type to add. Fully-qualified or unique short name.", IsRequired = true)]
            public string componentType { get; set; } = "";

            [VRCForgeInput("If true, only report what would happen without mutating the scene (default false).", IsRequired = false)]
            public bool? preview { get; set; } = false;
        }

        public static object HandleCommand(JObject @params)
        {
            var p = (@params ?? new JObject()).ToObject<AddComponentParameters>() ?? new AddComponentParameters();
            SavedSceneSnapshot beforeScene = null;
            var undoGroup = -1;
            var mutationStarted = false;
            var goPath = string.Empty;
            var objectInstanceId = 0;
            Type type = null;
            var existing = 0;
            var failureStage = "validation";
            bool? mutationApplied = null;
            try
            {
                var go = ComponentCrudCore.ResolveGameObject(p.gameObjectPath, p.scenePath, p.globalObjectId);
                objectInstanceId = go.GetInstanceID();
                type = ComponentCrudCore.ResolveComponentType(p.componentType);
                goPath = ComponentCrudCore.GetHierarchyPath(go.transform);
                existing = go.GetComponents(type).Length;
                beforeScene = ComponentCrudCore.ResolveSavedSceneFor(go);
                var objectId = GlobalObjectId.GetGlobalObjectIdSlow(go).ToString();

                if (p.preview ?? false)
                {
                    var previewPayload = new
                    {
                        action = "add_component",
                        preview = true,
                        gameObjectPath = goPath,
                        componentType = type.FullName,
                        existingCount = existing
                    };
                    return VRCForgeToolResult.Completed(
                        $"Preview: would add '{type.Name}' to '{goPath}' (currently {existing} of this type).",
                        previewPayload);
                }

                Undo.IncrementCurrentGroup();
                undoGroup = Undo.GetCurrentGroup();
                Undo.SetCurrentGroupName("VRCForge: Add Component");
                mutationStarted = true;
                failureStage = "unity_mutation";
                var added = Undo.AddComponent(go, type);
                if (added == null)
                {
                    throw new InvalidOperationException(
                        $"Unity refused to add '{type.Name}' (missing dependency or disallowed type).");
                }
                mutationApplied = true;
                EditorUtility.SetDirty(go);
                EditorUtility.SetDirty(added);
                failureStage = "in_memory_readback";
                var afterScene = ComponentCrudCore.MarkSceneDirtyAndResolve(beforeScene);
                var readback = ComponentCrudCore.ResolveLiveGameObject(objectInstanceId, afterScene);
                var readbackComponents = readback.GetComponents(type);
                if (GlobalObjectId.GetGlobalObjectIdSlow(readback).ToString() != objectId
                    || readbackComponents.Length != existing + 1)
                {
                    throw new InvalidOperationException("The added component in-memory readback was not exact.");
                }
                Undo.CollapseUndoOperations(undoGroup);
                var journalEntryId = SceneMutationJournal.RecordCreatedComponent(
                    ToolName,
                    "Add Component",
                    afterScene.Scene,
                    readback,
                    added);

                var payload = new
                {
                    action = "add_component",
                    preview = false,
                    gameObjectPath = goPath,
                    componentType = type.FullName,
                    componentIndex = readbackComponents.Length - 1,
                    instanceId = added.GetInstanceID(),
                    scenePath = afterScene.Path,
                    sceneMutationJournalId = journalEntryId,
                    coreInstanceId = SceneMutationJournal.EffectiveInstanceId,
                    sceneSaved = false,
                    saved = false,
                    sceneDirty = afterScene.Scene.isDirty,
                    inMemoryReadback = true,
                    readbackVerified = true,
                    persistedReadback = false,
                    verified = true,
                    mutationStarted = true,
                    committed = true,
                    commitState = "committed",
                    persistenceState = "in_memory",
                    readbackState = "verified",
                    checkpointRecoveryRequired = false,
                    sceneSaveNotice = SceneObjectCopyCore.SceneNotSavedNotice,
                    note = SceneObjectCopyCore.SceneNotSavedNotice,
                    readback = new { persisted = false, inMemory = true, gameObjectPath = goPath, componentType = type.FullName, componentIndex = readbackComponents.Length - 1 }
                };
                return VRCForgeToolResult.Completed($"Added '{type.Name}' to '{goPath}'（{SceneObjectCopyCore.SceneNotSavedNotice}）.", payload);
            }
            catch (ComponentCrudCore.GameObjectAmbiguousException ex)
            {
                return ComponentCrudCore.TargetLookupFailureResult(ex, true, "add_component", p.gameObjectPath, p.scenePath, p.globalObjectId);
            }
            catch (ComponentCrudCore.GameObjectNotFoundException ex)
            {
                return ComponentCrudCore.TargetLookupFailureResult(ex, true, "add_component", p.gameObjectPath, p.scenePath, p.globalObjectId);
            }
            catch (Exception ex)
            {
                if (mutationStarted && beforeScene != null && undoGroup >= 0)
                {
                    var cleanup = ComponentCrudCore.RestoreFailedMutation(
                        undoGroup,
                        beforeScene,
                        goPath,
                        restoredObject => restoredObject.GetComponents(type).Length == existing, objectInstanceId);
                    return ComponentCrudCore.FailedMutationResult(
                        "component_add_failed_after_mutation",
                        "add_component",
                        failureStage,
                        ex,
                        beforeScene,
                        cleanup,
                        mutationApplied);
                }
                return VRCForgeToolResult.FailedWithException($"Add component failed: {ex.Message}", ex);
            }
        }
    }

    [VRCForgeCommand(
        toolId: "vrc_remove_component",
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "when-to-use: preview or remove one exact resolved component instance from its scene GameObject through approval and checkpoint; the gateway uses a full-project checkpoint for types whose callbacks may affect assets. when-NOT-to-use: do not guess an ambiguous short type name or remove an unapproved instance. Negative example: do not substitute another component of the same type when the bound GlobalObjectId no longer resolves."
    )]
    public static class RemoveComponentTool
    {
        public const string ToolName = "vrc_remove_component";

        public class RemoveComponentParameters
        {
            [VRCForgeInput("Full hierarchy path or unique name of the target GameObject.", IsRequired = false)]
            public string gameObjectPath { get; set; } = "";

            [VRCForgeInput("Exact loaded scene asset path, for disambiguating hierarchy paths.", IsRequired = false)]
            public string scenePath { get; set; } = "";

            [VRCForgeInput("Exact loaded scene GlobalObjectId. The hierarchy path may be omitted.", IsRequired = false)]
            public string globalObjectId { get; set; } = "";

            [VRCForgeInput("Component type to remove. Fully-qualified or unique short name.", IsRequired = true)]
            public string componentType { get; set; } = "";

            [VRCForgeInput("Which component instance to remove when several of the same type exist (default 0).", IsRequired = false)]
            public int? componentIndex { get; set; } = 0;

            [VRCForgeInput("If true, only report what would happen without mutating the scene (default false).", IsRequired = false)]
            public bool? preview { get; set; } = false;
        }

        public static object HandleCommand(JObject @params)
        {
            var p = (@params ?? new JObject()).ToObject<RemoveComponentParameters>() ?? new RemoveComponentParameters();
            SavedSceneSnapshot beforeScene = null;
            var undoGroup = -1;
            var mutationStarted = false;
            var goPath = string.Empty;
            var objectInstanceId = 0;
            Type type = null;
            var existing = 0;
            var failureStage = "validation";
            bool? mutationApplied = null;
            try
            {
                var go = ComponentCrudCore.ResolveGameObject(p.gameObjectPath, p.scenePath, p.globalObjectId);
                objectInstanceId = go.GetInstanceID();
                type = ComponentCrudCore.ResolveComponentType(p.componentType);
                goPath = ComponentCrudCore.GetHierarchyPath(go.transform);
                var index = p.componentIndex ?? 0;
                var component = ComponentCrudCore.ResolveComponent(go, type, index);
                existing = go.GetComponents(type).Length;
                beforeScene = ComponentCrudCore.ResolveSavedSceneFor(go);
                var objectId = GlobalObjectId.GetGlobalObjectIdSlow(go).ToString();

                if (component is Transform)
                {
                    return VRCForgeToolResult.Failed("Refusing to remove a Transform component; every GameObject requires one.");
                }

                if (p.preview ?? false)
                {
                    var previewPayload = new
                    {
                        action = "remove_component",
                        preview = true,
                        gameObjectPath = goPath,
                        componentType = component.GetType().FullName,
                        componentIndex = index
                    };
                    return VRCForgeToolResult.Completed(
                        $"Preview: would remove '{component.GetType().Name}' (index {index}) from '{goPath}'.",
                        previewPayload);
                }

                var siblings = go.GetComponents<Component>();
                var slot = Array.IndexOf(siblings, component);
                var previewOrder = new JObject
                {
                    ["previewIndex"] = slot,
                    ["previewPreviousId"] = slot > 0 ? siblings[slot - 1]?.GetInstanceID() : null,
                    ["previewNextId"] = slot + 1 < siblings.Length ? siblings[slot + 1]?.GetInstanceID() : null
                };
                using (var journalSnapshot = SceneMutationJournal.CaptureComponentSnapshot(component))
                {
                    Undo.IncrementCurrentGroup();
                    undoGroup = Undo.GetCurrentGroup();
                    Undo.SetCurrentGroupName("VRCForge: Remove Component");
                    var removedType = component.GetType().FullName;
                    mutationStarted = true;
                    failureStage = "unity_mutation";
                    Undo.DestroyObjectImmediate(component);
                    mutationApplied = true;
                    EditorUtility.SetDirty(go);
                    failureStage = "in_memory_readback";
                    var afterScene = ComponentCrudCore.MarkSceneDirtyAndResolve(beforeScene);
                    var readback = ComponentCrudCore.ResolveLiveGameObject(objectInstanceId, afterScene);
                    var remainingTypeComponents = readback.GetComponents(type);
                    if (GlobalObjectId.GetGlobalObjectIdSlow(readback).ToString() != objectId
                        || remainingTypeComponents.Length != existing - 1)
                    {
                        throw new InvalidOperationException("The removed component in-memory readback was not exact.");
                    }
                    Undo.CollapseUndoOperations(undoGroup);
                    var journalEntryId = SceneMutationJournal.RecordRemovedComponent(
                        ToolName,
                        "Remove Component",
                        afterScene.Scene,
                        readback,
                        journalSnapshot,
                        type,
                        remainingTypeComponents.Length, previewOrder);

                    var payload = new
                    {
                        action = "remove_component",
                        preview = false,
                        gameObjectPath = goPath,
                        componentType = removedType,
                        componentIndex = index,
                        scenePath = afterScene.Path,
                        sceneMutationJournalId = journalEntryId,
                        coreInstanceId = SceneMutationJournal.EffectiveInstanceId,
                        sceneSaved = false,
                        saved = false,
                        sceneDirty = afterScene.Scene.isDirty,
                        inMemoryReadback = true,
                        readbackVerified = true,
                        persistedReadback = false,
                        verified = true,
                        mutationStarted = true,
                        committed = true,
                        commitState = "committed",
                        persistenceState = "in_memory",
                        readbackState = "verified",
                        checkpointRecoveryRequired = false,
                        sceneSaveNotice = SceneObjectCopyCore.SceneNotSavedNotice,
                        note = SceneObjectCopyCore.SceneNotSavedNotice,
                        readback = new { persisted = false, inMemory = true, gameObjectPath = goPath, componentType = removedType, removed = true }
                    };
                    return VRCForgeToolResult.Completed($"Removed '{type.Name}' (index {index}) from '{goPath}'（{SceneObjectCopyCore.SceneNotSavedNotice}）.", payload);
                }
            }
            catch (ComponentCrudCore.GameObjectAmbiguousException ex)
            {
                return ComponentCrudCore.TargetLookupFailureResult(ex, true, "remove_component", p.gameObjectPath, p.scenePath, p.globalObjectId);
            }
            catch (ComponentCrudCore.GameObjectNotFoundException ex)
            {
                return ComponentCrudCore.TargetLookupFailureResult(ex, true, "remove_component", p.gameObjectPath, p.scenePath, p.globalObjectId);
            }
            catch (Exception ex)
            {
                if (mutationStarted && beforeScene != null && undoGroup >= 0)
                {
                    var cleanup = ComponentCrudCore.RestoreFailedMutation(
                        undoGroup,
                        beforeScene,
                        goPath,
                        restoredObject => restoredObject.GetComponents(type).Length == existing, objectInstanceId);
                    return ComponentCrudCore.FailedMutationResult(
                        "component_remove_failed_after_mutation",
                        "remove_component",
                        failureStage,
                        ex,
                        beforeScene,
                        cleanup,
                        mutationApplied);
                }
                return VRCForgeToolResult.FailedWithException($"Remove component failed: {ex.Message}", ex);
            }
        }
    }

    [VRCForgeCommand(
        toolId: "vrc_set_property",
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "when-to-use: for MA configuration prefer vrc_inspect_modular_avatar_component and vrc_add_modular_avatar_component (action=update for existing); for VRCFury prefer the scan/preview entry and vrc_create_component_feature (new Toggle/Armature Link only; existing-feature edits are unsupported). For ordinary Unity components, preview or assign one direct property, a serialized leaf, or atomic changes to direct fields on one MonoBehaviour through approval and checkpoint. when-NOT-to-use: do not invoke methods or mix direct and serialized paths. Negative example: trigger plugin setup through its discovered menu instead of guessing a field."
    )]
    public static class SetPropertyTool
    {
        public const string ToolName = "vrc_set_property";

        public class SetPropertyParameters
        {
            [VRCForgeInput("Full hierarchy path or unique name of the target GameObject (optional if globalObjectId is provided).", IsRequired = false)]
            public string gameObjectPath { get; set; } = "";

            [VRCForgeInput("Optional loaded scene asset path (e.g. 'Assets/Scenes/Main.unity') to scope lookup.", IsRequired = false)]
            public string scenePath { get; set; } = "";

            [VRCForgeInput("Optional Unity GlobalObjectId string to resolve the target directly without hierarchy path.", IsRequired = false)]
            public string globalObjectId { get; set; } = "";

            [VRCForgeInput("Component type. Fully-qualified or unique short name.", IsRequired = true)]
            public string componentType { get; set; } = "";

            [VRCForgeInput("Field/property name or serialized leaf path alternative; provide exactly one of this and serializedPropertyPath.", IsRequired = false)]
            public string propertyPath { get; set; }

            [VRCForgeInput("Serialized leaf path alternative for private/public serialized fields, nested values, and array elements. Mutually exclusive with propertyPath.", IsRequired = false)]
            public string serializedPropertyPath { get; set; }

            [VRCForgeInput("JSON value to assign for a scalar edit. Omit for changes.", IsRequired = false)]
            public object value { get; set; }

            [VRCForgeInput("Atomic edits to distinct direct serialized fields of this MonoBehaviour. Each item has propertyPath and value. Do not mix with a scalar edit.", IsRequired = false)]
            public JArray changes { get; set; }

            [VRCForgeInput("Which component instance to target when several of the same type exist (default 0).", IsRequired = false)]
            public int? componentIndex { get; set; } = 0;

            [VRCForgeInput("If true, only report what would happen without mutating the scene (default false).", IsRequired = false)]
            public bool? preview { get; set; } = false;
        }

        private static VRCForgeToolResult ApplyChanges(SetPropertyParameters p, JObject request)
        {
            if (p.changes == null || p.changes.Count == 0 || request.ContainsKey("value")
                || request.ContainsKey("propertyPath") || request.ContainsKey("serializedPropertyPath"))
                throw new InvalidOperationException("Use a non-empty changes array without scalar arguments.");
            var go = ComponentCrudCore.ResolveGameObject(p.gameObjectPath, p.scenePath, p.globalObjectId);
            var type = ComponentCrudCore.ResolveComponentType(p.componentType);
            var index = p.componentIndex ?? 0;
            var component = ComponentCrudCore.ResolveComponent(go, type, index);
            if (!(component is MonoBehaviour))
                throw new InvalidOperationException("Batch edits require direct serialized MonoBehaviour fields.");
            var scene = ComponentCrudCore.ResolveSavedSceneFor(go);
            var path = ComponentCrudCore.GetHierarchyPath(go.transform);
            var instance = go.GetInstanceID();
            var edits = new List<(FieldInfo field, object before, object after)>();
            var unchanged = new List<(FieldInfo field, object value)>();
            var seen = new HashSet<string>(StringComparer.Ordinal);
            var rows = new JArray();
            object scope = null;
            foreach (var token in p.changes)
            {
                if (!(token is JObject row) || row.Count != 2 || row["value"] == null
                    || row["propertyPath"]?.Type != JTokenType.String)
                    throw new InvalidOperationException("Each change requires propertyPath and value.");
                var name = row.Value<string>("propertyPath");
                if (!(ComponentCrudCore.ResolveMember(component.GetType(), name) is FieldInfo field)
                    || field.Name != name || !seen.Add(name))
                    throw new InvalidOperationException($"Expected a distinct direct field: {name}.");
                scope = ComponentCrudCore.BuildPropertyCheckpointScope(component, field, index, name, scene);
                var before = field.GetValue(component);
                var after = ComponentCrudCore.ConvertValue(row["value"], field.FieldType);
                var changed = !ComponentCrudCore.ValuesExactlyEqual(before, after);
                if (changed) edits.Add((field, before, after));
                else unchanged.Add((field, before));
                rows.Add(JObject.FromObject(new { propertyPath = name, changed,
                    before = ComponentCrudCore.DescribePropertyValue(before), after = ComponentCrudCore.DescribePropertyValue(after) }));
            }
            var preview = p.preview == true;
            var group = -1;
            var journalId = string.Empty;
            var stage = "unity_mutation";
            try
            {
                if (!preview && edits.Count > 0)
                {
                    const string label = "VRCForge: Set Component Fields";
                    Undo.IncrementCurrentGroup();
                    group = Undo.GetCurrentGroup();
                    Undo.SetCurrentGroupName(label);
                    Undo.RecordObject(component, label);
                    foreach (var edit in edits) edit.field.SetValue(component, edit.after);
                    ComponentCrudCore.RecordPropertyPrefabOverride(component);
                    EditorUtility.SetDirty(component);
                    stage = "in_memory_readback";
                    var liveScene = ComponentCrudCore.MarkSceneDirtyAndResolve(scene);
                    var live = ComponentCrudCore.ResolveLiveGameObject(instance, liveScene);
                    if (ComponentCrudCore.ResolveComponent(live, type, index) != component)
                        throw new InvalidOperationException("The batch component identity changed.");
                    foreach (var edit in edits)
                        if (!ComponentCrudCore.ValuesExactlyEqual(edit.field.GetValue(component), edit.after))
                            throw new InvalidOperationException($"Readback failed for {edit.field.Name}.");
                    foreach (var item in unchanged)
                        if (!ComponentCrudCore.ValuesExactlyEqual(item.field.GetValue(component), item.value))
                            throw new InvalidOperationException($"Readback failed for {item.field.Name}.");
                    Undo.CollapseUndoOperations(group);
                    journalId = SceneMutationJournal.RecordComponentFields(ToolName, label, component, edits);
                }
                return VRCForgeToolResult.Completed(preview ? "Previewed component fields." : "Verified component fields in memory.", new
                {
                    action = "set_property", preview, gameObjectPath = path, componentType = component.GetType().FullName,
                    componentIndex = index, changes = rows, changed = group >= 0, changedCount = edits.Count,
                    checkpointScope = preview ? scope : null, scenePath = scene.Path, sceneMutationJournalId = journalId,
                    coreInstanceId = SceneMutationJournal.EffectiveInstanceId, sceneSaved = false, saved = false,
                    sceneDirty = scene.Scene.isDirty, inMemoryReadback = !preview, readbackVerified = !preview,
                    persistedReadback = false, verified = !preview, mutationStarted = group >= 0, committed = !preview,
                    commitState = preview ? "not_started" : "committed", persistenceState = "in_memory",
                    readbackState = preview ? "not_started" : "verified", checkpointRecoveryRequired = false,
                    sceneSaveNotice = SceneObjectCopyCore.SceneNotSavedNotice
                });
            }
            catch (Exception ex) when (group >= 0)
            {
                var cleanup = ComponentCrudCore.RestoreFailedMutation(group, scene, path, restored =>
                    ComponentCrudCore.ResolveComponent(restored, type, index) == component
                    && edits.All(edit => ComponentCrudCore.ValuesExactlyEqual(edit.field.GetValue(component), edit.before))
                    && unchanged.All(item => ComponentCrudCore.ValuesExactlyEqual(item.field.GetValue(component), item.value)), instance);
                return ComponentCrudCore.FailedMutationResult("component_property_failed_after_mutation",
                    "set_property", stage, ex, scene, cleanup, null);
            }
        }

        public static object HandleCommand(JObject @params)
        {
            var p = (@params ?? new JObject()).ToObject<SetPropertyParameters>() ?? new SetPropertyParameters();
            SavedSceneSnapshot beforeScene = null;
            var undoGroup = -1;
            var mutationStarted = false;
            var goPath = string.Empty;
            var objectInstanceId = 0;
            Type type = null;
            MemberInfo member = null;
            object oldValue = null;
            string propertyPath = null;
            bool serializedPath = false;
            var componentIndex = p.componentIndex ?? 0;
            var failureStage = "validation";
            bool? mutationApplied = null;
            try
            {
                var rawParams = @params ?? new JObject();
                if (rawParams.ContainsKey("changes"))
                    return ApplyChanges(p, rawParams);
                if (rawParams["value"] == null)
                {
                    return VRCForgeToolResult.RejectedBeforeMutation(
                        "component_property_value_missing",
                        "Set property requires a 'value' argument.",
                        "unity_editor_tool",
                        "validation",
                        details: new
                        {
                            action = "set_property",
                            requiredArgument = "value"
                        });
                }
                var valueToken = rawParams["value"];

                var go = ComponentCrudCore.ResolveGameObject(p.gameObjectPath, p.scenePath, p.globalObjectId);
                objectInstanceId = go.GetInstanceID();
                type = ComponentCrudCore.ResolveComponentType(p.componentType);
                var component = ComponentCrudCore.ResolveComponent(go, type, componentIndex);
                propertyPath = ComponentCrudCore.ResolvePropertyPath(p.propertyPath, p.serializedPropertyPath);
                serializedPath = !string.IsNullOrWhiteSpace(p.serializedPropertyPath);
                member = serializedPath
                    ? (MemberInfo)ComponentCrudCore.ResolveSerializedRootField(component.GetType(), propertyPath)
                    : ComponentCrudCore.ResolveMember(component.GetType(), propertyPath);
                var memberType = serializedPath ? null : ComponentCrudCore.GetMemberType(member);
                var valueType = serializedPath ? string.Empty : memberType.FullName;
                goPath = ComponentCrudCore.GetHierarchyPath(go.transform);
                beforeScene = ComponentCrudCore.ResolveSavedSceneFor(go);
                var objectId = GlobalObjectId.GetGlobalObjectIdSlow(go).ToString();
                object checkpointScope;
                object newValue;
                if (serializedPath)
                {
                    using (var serialized = new SerializedObject(component))
                    {
                        var serializedProperty = ComponentCrudCore.ResolveSerializedProperty(serialized, propertyPath);
                        oldValue = ComponentCrudCore.ReadSerializedPropertyValue(serializedProperty);
                        newValue = ComponentCrudCore.ConvertSerializedPropertyValue(valueToken, serializedProperty);
                        valueType = serializedProperty.type;
                        checkpointScope = ComponentCrudCore.BuildPropertyCheckpointScope(
                            component, member, componentIndex, propertyPath, beforeScene, serializedProperty);
                    }
                }
                else
                {
                    checkpointScope = ComponentCrudCore.BuildPropertyCheckpointScope(
                        component, member, componentIndex, propertyPath, beforeScene);
                    oldValue = ComponentCrudCore.GetMemberValue(component, member);
                    newValue = ComponentCrudCore.ConvertValue(valueToken, memberType);
                }

                if (p.preview ?? false)
                {
                    var previewPayload = new
                    {
                        action = "set_property",
                        preview = true,
                        gameObjectPath = goPath,
                        componentType = component.GetType().FullName,
                        componentIndex = p.componentIndex ?? 0,
                        propertyPath,
                        serializedPropertyPath = serializedPath ? propertyPath : null,
                        checkpointScope,
                        valueType,
                        oldValue = ComponentCrudCore.DescribePropertyValue(oldValue),
                        newValue = ComponentCrudCore.DescribePropertyValue(newValue)
                    };
                    return VRCForgeToolResult.Completed(
                        $"Preview: would set {component.GetType().Name}.{propertyPath} to {previewPayload.newValue ?? "null"}.",
                        previewPayload);
                }

                if (ComponentCrudCore.ValuesExactlyEqual(oldValue, newValue))
                {
                    var unchangedScene = SceneObjectCopyCore.ResolveLoadedSceneSnapshot(
                        beforeScene.Scene,
                        "unchanged component property readback");
                    var unchangedObject = ComponentCrudCore.ResolveLiveGameObject(objectInstanceId, unchangedScene);
                    var unchangedComponent = ComponentCrudCore.ResolveComponent(
                        unchangedObject,
                        type,
                        componentIndex);
                    var unchangedMember = serializedPath
                        ? null
                        : ComponentCrudCore.ResolveMember(unchangedComponent.GetType(), propertyPath);
                    object unchangedReadbackValue;
                    if (serializedPath)
                    {
                        using (var serialized = new SerializedObject(unchangedComponent))
                            unchangedReadbackValue = ComponentCrudCore.ReadSerializedPropertyValue(
                                ComponentCrudCore.ResolveSerializedProperty(serialized, propertyPath));
                    }
                    else
                    {
                        unchangedReadbackValue = ComponentCrudCore.GetMemberValue(unchangedComponent, unchangedMember);
                    }
                    return VRCForgeToolResult.Completed(
                        $"{component.GetType().Name}.{propertyPath} already has the requested value on '{goPath}'.",
                        new
                        {
                            action = "set_property",
                            preview = false,
                            changed = false,
                            gameObjectPath = goPath,
                            componentType = component.GetType().FullName,
                            componentIndex,
                            propertyPath,
                            serializedPropertyPath = serializedPath ? propertyPath : null,
                            valueType,
                            oldValue = ComponentCrudCore.DescribePropertyValue(oldValue),
                            newValue = ComponentCrudCore.DescribePropertyValue(unchangedReadbackValue),
                            before = ComponentCrudCore.DescribePropertyValue(oldValue),
                            after = ComponentCrudCore.DescribePropertyValue(unchangedReadbackValue),
                            affected = new
                            {
                                count = 1,
                                items = new[] { goPath },
                                handle = objectId
                            },
                            scenePath = unchangedScene.Path,
                            sceneMutationJournalId = string.Empty,
                            coreInstanceId = SceneMutationJournal.EffectiveInstanceId,
                            sceneSaved = false,
                            saved = false,
                            sceneDirty = unchangedScene.Scene.isDirty,
                            inMemoryReadback = true,
                            readbackVerified = true,
                            persistedReadback = false,
                            verified = true,
                            mutationStarted = false,
                            committed = true,
                            commitState = "committed",
                            persistenceState = "in_memory",
                            readbackState = "verified",
                            checkpointRecoveryRequired = false,
                            sceneSaveNotice = SceneObjectCopyCore.SceneNotSavedNotice
                        });
                }

                Undo.IncrementCurrentGroup();
                undoGroup = Undo.GetCurrentGroup();
                Undo.SetCurrentGroupName("VRCForge: Set Component Property");
                Undo.RecordObject(component, $"Set {component.GetType().Name}.{propertyPath}");
                mutationStarted = true;
                failureStage = "unity_mutation";
                if (serializedPath)
                {
                    using (var serialized = new SerializedObject(component))
                    {
                        var serializedProperty = ComponentCrudCore.ResolveSerializedProperty(serialized, propertyPath);
                        ComponentCrudCore.WriteSerializedPropertyValue(serializedProperty, newValue);
                        if (!serialized.ApplyModifiedProperties())
                            throw new InvalidOperationException("SerializedProperty changes were not applied.");
                        serialized.Update();
                        var appliedProperty = ComponentCrudCore.ResolveSerializedProperty(serialized, propertyPath);
                        var appliedReadback = ComponentCrudCore.ReadSerializedPropertyValue(appliedProperty);
                        if (!ComponentCrudCore.ValuesEqual(appliedReadback, newValue))
                            throw new InvalidOperationException("SerializedProperty in-memory readback was not exact.");
                    }
                }
                else
                {
                    ComponentCrudCore.SetMemberValue(component, member, newValue);
                }
                ComponentCrudCore.RecordPropertyPrefabOverride(component);
                mutationApplied = true;
                EditorUtility.SetDirty(component);
                EditorUtility.SetDirty(go);
                failureStage = "in_memory_readback";
                var afterScene = ComponentCrudCore.MarkSceneDirtyAndResolve(beforeScene);
                var readbackObject = ComponentCrudCore.ResolveLiveGameObject(objectInstanceId, afterScene);
                var readbackComponent = ComponentCrudCore.ResolveComponent(
                    readbackObject,
                    type,
                    componentIndex);
                object readbackValue;
                if (serializedPath)
                {
                    using (var serialized = new SerializedObject(readbackComponent))
                        readbackValue = ComponentCrudCore.ReadSerializedPropertyValue(
                            ComponentCrudCore.ResolveSerializedProperty(serialized, propertyPath));
                }
                else
                {
                    var readbackMember = ComponentCrudCore.ResolveMember(readbackComponent.GetType(), propertyPath);
                    readbackValue = ComponentCrudCore.GetMemberValue(readbackComponent, readbackMember);
                }
                if (GlobalObjectId.GetGlobalObjectIdSlow(readbackObject).ToString() != objectId
                    || !ComponentCrudCore.ValuesEqual(readbackValue, newValue))
                {
                    throw new InvalidOperationException("The component property in-memory readback was not exact.");
                }
                Undo.CollapseUndoOperations(undoGroup);
                var journalEntryId = SceneMutationJournal.RecordComponentProperty(
                    ToolName,
                    $"Set {component.GetType().Name}.{propertyPath}",
                    afterScene.Scene,
                    readbackComponent,
                    serializedPath,
                    propertyPath,
                    oldValue,
                    readbackValue);

                var payload = new
                {
                    action = "set_property",
                    preview = false,
                    changed = true,
                    gameObjectPath = goPath,
                    componentType = component.GetType().FullName,
                    componentIndex,
                    propertyPath,
                    serializedPropertyPath = serializedPath ? propertyPath : null,
                    valueType,
                    oldValue = ComponentCrudCore.DescribePropertyValue(oldValue),
                    newValue = ComponentCrudCore.DescribePropertyValue(readbackValue),
                    before = ComponentCrudCore.DescribePropertyValue(oldValue),
                    after = ComponentCrudCore.DescribePropertyValue(readbackValue),
                    affected = new
                    {
                        count = 1,
                        items = new[] { goPath },
                        handle = objectId
                    },
                    scenePath = afterScene.Path,
                    sceneMutationJournalId = journalEntryId,
                    coreInstanceId = SceneMutationJournal.EffectiveInstanceId,
                    sceneSaved = false,
                    saved = false,
                    sceneDirty = afterScene.Scene.isDirty,
                    inMemoryReadback = true,
                    readbackVerified = true,
                    persistedReadback = false,
                    verified = true,
                    mutationStarted = true,
                    committed = true,
                    commitState = "committed",
                    persistenceState = "in_memory",
                    readbackState = "verified",
                    checkpointRecoveryRequired = false,
                    sceneSaveNotice = SceneObjectCopyCore.SceneNotSavedNotice,
                    note = SceneObjectCopyCore.SceneNotSavedNotice
                };
                return VRCForgeToolResult.Completed(
                    $"Set {component.GetType().Name}.{propertyPath} on '{goPath}'（{SceneObjectCopyCore.SceneNotSavedNotice}）.",
                    payload);
            }
            catch (ComponentCrudCore.GameObjectAmbiguousException ex) when (!mutationStarted)
            {
                return ComponentCrudCore.TargetLookupFailureResult(ex, true, "set_property", p.gameObjectPath, p.scenePath, p.globalObjectId);
            }
            catch (ComponentCrudCore.GameObjectNotFoundException ex) when (!mutationStarted)
            {
                return ComponentCrudCore.TargetLookupFailureResult(ex, true, "set_property", p.gameObjectPath, p.scenePath, p.globalObjectId);
            }
            catch (Exception ex)
            {
                if (mutationStarted && beforeScene != null && undoGroup >= 0)
                {
                    var cleanup = ComponentCrudCore.RestoreFailedMutation(
                        undoGroup,
                        beforeScene,
                        goPath,
                        restoredObject =>
                        {
                            var restoredComponent = ComponentCrudCore.ResolveComponent(
                                restoredObject,
                                type,
                                componentIndex);
                            if (serializedPath)
                            {
                                using (var serialized = new SerializedObject(restoredComponent))
                                    return ComponentCrudCore.ValuesEqual(
                                        ComponentCrudCore.ReadSerializedPropertyValue(
                                            ComponentCrudCore.ResolveSerializedProperty(serialized, propertyPath)),
                                        oldValue);
                            }
                            var restoredMember = ComponentCrudCore.ResolveMember(restoredComponent.GetType(), propertyPath);
                            return ComponentCrudCore.ValuesEqual(ComponentCrudCore.GetMemberValue(restoredComponent, restoredMember), oldValue);
                        }, objectInstanceId);
                    return ComponentCrudCore.FailedMutationResult(
                        "component_property_failed_after_mutation",
                        "set_property",
                        failureStage,
                        ex,
                        beforeScene,
                        cleanup,
                        mutationApplied);
                }
                return VRCForgeToolResult.RejectedBeforeMutation(
                    "component_property_rejected_before_mutation",
                    $"Set property failed: {ex.Message}",
                    "unity_editor_tool",
                    failureStage,
                    retryable: false,
                    details: new
                    {
                        action = "set_property",
                        gameObjectPath = p.gameObjectPath,
                        componentType = p.componentType,
                        componentIndex,
                        propertyPath,
                        serializedPropertyPath = serializedPath ? propertyPath : null,
                        exceptionType = ex.GetType().FullName,
                        reason = ex.Message,
                        next = ComponentCrudCore.InspectFailedPropertyTarget(p.gameObjectPath)
                    },
                    exception: ex);
            }
        }
    }
}
