using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Security.Cryptography;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;
using UnityEngine.SceneManagement;
using VRCForge.Core.MCP;
using Object = UnityEngine.Object;

namespace VRCForge.Editor
{
    internal sealed partial class UnityEditPlan
    {
        readonly SortedSet<string> existing = new(StringComparer.Ordinal);
        readonly SortedSet<string> absent = new(StringComparer.Ordinal);
        readonly SortedSet<string> directories = new(StringComparer.Ordinal);
        readonly HashSet<string> paths = new(StringComparer.OrdinalIgnoreCase);
        readonly JObject witnesses = new();
        readonly Dictionary<string, byte[]> original = new();
        readonly Dictionary<string, StableAssetEvidence> baseline = new();
        readonly List<(string path, StableAssetEvidence evidence)> owned = new();
        readonly List<StagingFolderLease> folders = new();
        bool editingPending;
        bool sceneSaveAttempted;
        bool saveCallbacks;
        readonly List<string> createdAssetPaths = new();
        readonly List<Object> transient = new();
        readonly List<(string id, string path, Action save)> create = new();
        readonly List<(string id, string path, Action save)> prefabs = new();
        readonly JObject prefabActiveSelf = new();
        readonly Dictionary<string, Object> saveAssets = new();
        readonly bool applying;

        JObject Scope() => new JObject { ["existing"] = new JArray(existing), ["absent"] = new JArray(absent),
            ["directories"] = new JArray(directories), ["files"] = witnesses };

        JObject CaptureMemory()
        {
            var assets = new JObject();
            var state = new JObject { ["assets"] = assets, ["packages"] = PackageDigest() };
            // Only an independently confirmed scene reload may replace the live identity layer.
            state["live"] = Digest(live =>
            {
                foreach (var path in baseline.Keys.OrderBy(p => p, StringComparer.Ordinal))
                {
                    if (sceneChanged && path == Scene.path) continue;
                    var objects = AssetDatabase.LoadAllAssetsAtPath(path);
                    Need(objects.Length != 0, "Cannot inspect asset objects: " + path);
                    assets[path] = MemoryDigest(objects, live, null);
                }
                if (!sceneChanged) return;
                Need(Scene.IsValid() && Scene.isLoaded && Scene == SceneManager.GetActiveScene(), "Active scene changed.");
                var hierarchy = new List<Object>();
                var missing = new List<(int owner, int slot)>();
                foreach (var root in Scene.GetRootGameObjects().OrderBy(go => go.transform.GetSiblingIndex()))
                foreach (var transform in root.GetComponentsInChildren<Transform>(true))
                {
                    if (ExcludedFromScene(transform)) continue;
                    int owner = hierarchy.Count;
                    hierarchy.Add(transform.gameObject);
                    var components = transform.GetComponents<Component>();
                    for (var slot = 0; slot < components.Length; ++slot)
                    {
                        var component = components[slot];
                        if (!component) missing.Add((owner, slot));
                        else if (!DontSaveInEditor(component)) hierarchy.Add(component);
                    }
                }
                using var buffer = new MemoryStream();
                using var transforms = new BinaryWriter(buffer);
                var digest = MemoryDigest(hierarchy.ToArray(), live, transforms, missing);
                var transformState = buffer.ToArray();
                live.Write(digest);
                live.Write(transformState);
                state["scene"] = new JObject
                {
                    ["path"] = Scene.path, ["handle"] = Scene.handle, ["dirty"] = Scene.isDirty,
                    ["digest"] = digest, ["transformState"] = Convert.ToBase64String(transformState)
                };
            });
            return state;
        }

        static string Digest(Action<BinaryWriter> write)
        {
            using var hash = SHA256.Create();
            using var stream = new CryptoStream(Stream.Null, hash, CryptoStreamMode.Write);
            using var writer = new BinaryWriter(stream);
            write(writer);
            writer.Flush();
            stream.FlushFinalBlock();
            return BitConverter.ToString(hash.Hash).Replace("-", "").ToLowerInvariant();
        }

        static string PackageDigest() => Digest(writer =>
        {
            foreach (var path in new[] { "Packages/manifest.json", "Packages/packages-lock.json" })
            {
                writer.Write(path);
                try
                {
                    using var file = File.OpenRead(path);
                    using var hash = SHA256.Create();
                    writer.Write(true);
                    writer.Write(hash.ComputeHash(file));
                }
                catch (FileNotFoundException) when (path == "Packages/packages-lock.json") { writer.Write(false); }
            }
            var packages = UnityEditor.PackageManager.PackageInfo.GetAllRegisteredPackages();
            Need(packages != null, "Registered packages unavailable.");
            foreach (var package in packages.OrderBy(p => p.name, StringComparer.Ordinal))
            {
                writer.Write(package.name);
                writer.Write(package.version);
                writer.Write(package.packageId);
                writer.Write(package.source.ToString());
            }
        });

        static bool DontSaveInEditor(Object item) => (item.hideFlags & HideFlags.DontSaveInEditor) != 0;

        static bool ExcludedFromScene(Transform transform)
        {
            for (var current = transform; current; current = current.parent)
                if (DontSaveInEditor(current) || DontSaveInEditor(current.gameObject)) return true;
            return false;
        }

        static string TransactionId(Object item)
        {
            var transform = item is Component component ? component.transform : (item as GameObject)?.transform;
            if (transform && !EditorUtility.IsPersistent(item))
                Need(!DontSaveInEditor(item) && !ExcludedFromScene(transform), "Transient scene object cannot be a transaction target or output.");
            return DurableId(GlobalObjectId.GetGlobalObjectIdSlow(item), item.GetType().FullName);
        }

        static bool HasIdentity(GlobalObjectId id) =>
            id.identifierType != 0 && id.targetObjectId != 0 && !id.assetGUID.Empty();

        static string DurableId(GlobalObjectId id, string context)
        {
            Need(HasIdentity(id),
                "Transaction object or reference has no persistent identity: " + context);
            return id.ToString();
        }

        static string MemoryDigest(Object[] objects, BinaryWriter live, BinaryWriter transforms,
            List<(int owner, int slot)> missing = null)
        {
            Need(objects.All(item => item), "Missing object in transaction memory scope.");
            var ids = new GlobalObjectId[objects.Length];
            GlobalObjectId.GetGlobalObjectIdsSlow(objects, ids);
            // Unresolved scene components retain their position, type, fields and live identity.
            // These markers never participate in target or output resolution.
            var unresolved = new Dictionary<int, string>();
            var keys = new string[objects.Length];
            for (var i = 0; i < objects.Length; ++i)
            {
                var item = objects[i];
                if (transforms != null && item is Component && ids[i].identifierType == 0)
                {
                    keys[i] = "unresolved-component:" + i + ":" + ids[i];
                    unresolved.Add(item.GetInstanceID(), keys[i]);
                }
                else keys[i] = DurableId(ids[i], item.GetType().FullName + " #" + item.GetInstanceID());
            }
            Need(keys.Distinct(StringComparer.Ordinal).Count() == objects.Length, "Duplicate persistent object identity.");
            IEnumerable<int> order = Enumerable.Range(0, objects.Length);
            if (transforms == null) order = order.OrderBy(index => keys[index], StringComparer.Ordinal);
            var references = new List<(int id, int owner, string field)>();
            return Digest(writer =>
            {
                writer.Write(objects.Length);
                foreach (int index in order)
                {
                    var item = objects[index];
                    live.Write(item.GetInstanceID());
                    live.Write(EditorJsonUtility.ToJson(item));
                    writer.Write(keys[index]);
                    writer.Write(item.GetType().FullName);
                    // Undo can leave every object marked dirty even when the scene and all
                    // serialized values are restored. Asset dirty state is independent of scenes.
                    bool transform = transforms != null && item is Transform;
                    if (transforms == null) writer.Write(EditorUtility.IsDirty(item));
                    else if (transform)
                        transforms.Write(((Transform)item).gameObject.scene.isDirty && EditorUtility.IsDirty(item));
                    bool wroteRotation = false;
                    using var serialized = new SerializedObject(item);
                    var property = serialized.GetIterator();
                    var managed = new HashSet<long>();
                    var visit = true;
                    while (property.Next(visit))
                    {
                        var kind = property.propertyType;
                        visit = kind == SerializedPropertyType.Generic || kind == SerializedPropertyType.ExposedReference ||
                            (kind == SerializedPropertyType.ManagedReference && managed.Add(property.managedReferenceId));
                        writer.Write(property.propertyPath);
                        writer.Write((int)kind);
                        writer.Write(property.type);
                        if (kind == SerializedPropertyType.ObjectReference || kind == SerializedPropertyType.ExposedReference)
                        {
                            int id = kind == SerializedPropertyType.ObjectReference ? property.objectReferenceInstanceIDValue
                                : property.exposedReferenceValue ? property.exposedReferenceValue.GetInstanceID() : 0;
                            live.Write(id);
                            writer.Write(id != 0);
                            if (id != 0) references.Add((id, index, property.propertyPath));
                        }
                        else if (transform && kind == SerializedPropertyType.Quaternion && property.propertyPath == "m_LocalRotation")
                        {
                            Need(!wroteRotation, "Duplicate local rotation: " + keys[index]);
                            WriteProperty(transforms, property);
                            wroteRotation = true;
                        }
                        else WriteProperty(writer, property);
                    }
                    Need(!transform || wroteRotation, "Missing local rotation: " + keys[index]);
                    writer.Write(string.Empty);
                }
                // Preserve property order, including repeated references, without per-field native lookups.
                var targets = new GlobalObjectId[references.Count];
                if (targets.Length != 0) GlobalObjectId.GetGlobalObjectIdsSlow(references.Select(r => r.id).ToArray(), targets);
                for (var i = 0; i < targets.Length; ++i)
                {
                    var reference = references[i];
                    if (transforms != null && !HasIdentity(targets[i]))
                    {
                        if (unresolved.TryGetValue(reference.id, out var key)) writer.Write(key);
                        else
                        {
                            var target = EditorUtility.InstanceIDToObject(reference.id);
                            writer.Write(target ? "unresolved-reference:" + target.GetType().FullName : "missing-reference");
                            writer.Write(targets[i].ToString());
                        }
                    }
                    else writer.Write(DurableId(targets[i], keys[reference.owner] + "." + reference.field + " #" + reference.id));
                }
                if (missing != null)
                    foreach (var entry in missing)
                    {
                        writer.Write("missing-component");
                        writer.Write(keys[entry.owner]);
                        writer.Write(entry.slot);
                    }
            });
        }

        static void WriteProperty(BinaryWriter writer, SerializedProperty property)
        {
            switch (property.propertyType)
            {
                case SerializedPropertyType.Generic: break;
                case SerializedPropertyType.ManagedReference:
                    writer.Write(property.managedReferenceId);
                    writer.Write(property.managedReferenceFullTypename ?? "");
                    break;
                case SerializedPropertyType.Integer: writer.Write(property.ulongValue); break;
                case SerializedPropertyType.Boolean: writer.Write(property.boolValue); break;
                case SerializedPropertyType.Float: writer.Write(property.doubleValue); break;
                case SerializedPropertyType.String: writer.Write(property.stringValue ?? ""); break;
                case SerializedPropertyType.FixedBufferSize: writer.Write(property.fixedBufferSize); break;
                case SerializedPropertyType.Enum: case SerializedPropertyType.Character:
                case SerializedPropertyType.LayerMask: case SerializedPropertyType.ArraySize:
                    writer.Write(property.intValue);
                    break;
                case SerializedPropertyType.Hash128: writer.Write(property.hash128Value.ToString()); break;
                case SerializedPropertyType.AnimationCurve:
                    var curve = property.animationCurveValue;
                    writer.Write((int)curve.preWrapMode);
                    writer.Write((int)curve.postWrapMode);
                    var keys = curve.keys;
                    writer.Write(keys.Length);
                    for (int i = 0; i < keys.Length; ++i)
                    {
                        var key = keys[i];
                        writer.Write(key.time); writer.Write(key.value);
                        writer.Write(key.inTangent); writer.Write(key.outTangent);
                        writer.Write(key.inWeight); writer.Write(key.outWeight);
                        writer.Write((int)key.weightedMode);
                        writer.Write((int)AnimationUtility.GetKeyLeftTangentMode(curve, i));
                        writer.Write((int)AnimationUtility.GetKeyRightTangentMode(curve, i));
                        writer.Write(AnimationUtility.GetKeyBroken(curve, i));
                    }
                    break;
                case SerializedPropertyType.Gradient:
                    var gradient = property.gradientValue;
                    writer.Write((int)gradient.mode);
                    writer.Write((int)gradient.colorSpace);
                    var colors = gradient.colorKeys;
                    writer.Write(colors.Length);
                    foreach (var key in colors)
                    {
                        writer.Write(key.time); writer.Write(key.color.r); writer.Write(key.color.g);
                        writer.Write(key.color.b); writer.Write(key.color.a);
                    }
                    var alphas = gradient.alphaKeys;
                    writer.Write(alphas.Length);
                    foreach (var key in alphas) { writer.Write(key.time); writer.Write(key.alpha); }
                    break;
                default:
                    try { WriteStructure(writer, property.boxedValue); }
                    catch (NotSupportedException) { writer.Write("unprojected:" + property.type); }
                    break;
            }
        }

        // Unity's native structs can have only private backing fields. Record the actual
        // components, including signed sizes and Bounds extents, without JSON projection.
        static void WriteStructure(BinaryWriter writer, object value)
        {
            switch (value)
            {
                case Color c: writer.Write(c.r); writer.Write(c.g); writer.Write(c.b); writer.Write(c.a); break;
                case Vector2 v: writer.Write(v.x); writer.Write(v.y); break;
                case Vector3 v: writer.Write(v.x); writer.Write(v.y); writer.Write(v.z); break;
                case Vector4 v: writer.Write(v.x); writer.Write(v.y); writer.Write(v.z); writer.Write(v.w); break;
                case Quaternion q: writer.Write(q.x); writer.Write(q.y); writer.Write(q.z); writer.Write(q.w); break;
                case Rect r: writer.Write(r.x); writer.Write(r.y); writer.Write(r.width); writer.Write(r.height); break;
                case Bounds b: WriteStructure(writer, b.center); WriteStructure(writer, b.extents); break;
                case Vector2Int v: writer.Write(v.x); writer.Write(v.y); break;
                case Vector3Int v: writer.Write(v.x); writer.Write(v.y); writer.Write(v.z); break;
                case RectInt r: writer.Write(r.x); writer.Write(r.y); writer.Write(r.width); writer.Write(r.height); break;
                case BoundsInt b: WriteStructure(writer, b.position); WriteStructure(writer, b.size); break;
                default:
                    writer.Write("unprojected:" + (value?.GetType().FullName ?? "null"));
                    break;
            }
        }

        void Track(string path, bool isNew)
        {
            Need(GeneratedAssetPaths.ValidateNewAssetPath(path) == path && paths.Add(path), "Repeated or invalid asset path: " + path);
            if (!isNew)
            {
                var evidence = SceneObjectCopyCore.ReadStableAssetEvidence(path, "transaction input",
                    maxFileBytes: int.MaxValue, captureFileBytes: applying ? bytes => original.Add(path, bytes) : (Action<byte[]>)null);
                baseline.Add(path, evidence);
                witnesses[path] = new JArray(evidence.Guid, evidence.File.Digest, evidence.Meta.Digest);
                existing.Add(path);
                existing.Add(path + ".meta");
                return;
            }
            SceneObjectCopyCore.ValidateRecoveryDiskPath(Path.GetFullPath(path), Application.dataPath, allowAbsent: true);
            Need(!SceneObjectCopyCore.AssetOrMetaExists(path) && !Directory.Exists(path), "Destination occupied: " + path);
            absent.Add(path);
            absent.Add(path + ".meta");
            for (string dir = Path.GetDirectoryName(path).Replace('\\', '/'); dir != "Assets" && !Directory.Exists(dir);
                dir = Path.GetDirectoryName(dir).Replace('\\', '/'))
            {
                Need(!File.Exists(dir + ".meta") && !File.Exists(dir), "Parent occupied: " + dir);
                directories.Add(dir);
                absent.Add(dir + ".meta");
            }
        }

        void Save(string path, Object obj, bool isNew)
        {
            if (isNew)
            {
                transient.Add(obj);
                create.Add((step, path, () =>
                {
                    AssetDatabase.CreateAsset(obj, path);
                    Need(AssetDatabase.GetAssetPath(obj) == path, "Asset creation unconfirmed: " + path);
                }));
            }
            else saveAssets.Add(path, obj);
        }

        void RequireOriginal(string path)
        {
            var current = SceneObjectCopyCore.ReadStableAssetEvidence(path, "before transaction save");
            Need(SceneObjectCopyCore.StableAssetEvidenceMatches(baseline[path], current, true),
                "File or metadata changed before save: " + path);
        }

        void RecordSave(string path)
        {
            var after = SceneObjectCopyCore.ReadStableAssetEvidence(path, "transaction save");
            Need(after.Guid == baseline[path].Guid && SceneObjectCopyCore.StableFileEvidenceMatches(baseline[path].Meta, after.Meta),
                "Preserved changed identity or metadata: " + path);
            owned.Add((path, after));
        }

        void Persist()
        {
            Stopped();
            foreach (var directory in directories)
            {
                Stopped();
                var absolute = SceneObjectCopyCore.ToAbsoluteAssetPath(directory);
                Need(!Directory.Exists(absolute) && !File.Exists(absolute) && !SceneObjectCopyCore.SafeSiblingFileExists(directory, ".meta"),
                    "Directory appeared: " + directory);
                string guid = AssetDatabase.CreateFolder(Path.GetDirectoryName(directory).Replace('\\', '/'), Path.GetFileName(directory));
                Need(AssetDatabase.GUIDToAssetPath(guid) == directory, "Could not create " + directory);
                folders.Add(new StagingFolderLease
                {
                    FolderPath = directory, FolderGuid = guid,
                    FolderIdentity = SceneObjectCopyCore.ReadDirectoryIdentity(directory, "transaction directory"),
                    FolderMetaDigest = SceneObjectCopyCore.ReadOwnedFolderMetaDigest(absolute, guid)
                });
                createdAssetPaths.Add(directory + ".meta");
            }
            foreach (var batch in new[] { create, prefabs })
            {
                if (batch.Count == 0) continue;
                var saved = new List<(string path, StableFileEvidence file, StableFileEvidence meta)>();
                AssetDatabase.StartAssetEditing();
                editingPending = true;
                Exception failure = null;
                try
                {
                    foreach (var item in batch)
                    {
                        step = item.id;
                        Stopped();
                        Need(!SceneObjectCopyCore.AssetOrMetaExists(item.path) && !Directory.Exists(item.path),
                            "Destination changed: " + item.path);
                        item.save();
                        saved.Add((item.path, SceneObjectCopyCore.ReadPendingFile(item.path, false),
                            SceneObjectCopyCore.SafeSiblingFileExists(item.path, ".meta")
                                ? SceneObjectCopyCore.ReadPendingFile(item.path, true) : null));
                    }
                }
                catch (Exception error) { failure = error; }
                finally
                {
                    AssetDatabase.StopAssetEditing();
                    editingPending = false;
                }
                // Stop and exceptions still need proof for every earlier completed save.
                foreach (var item in saved)
                {
                    try
                    {
                        var after = SceneObjectCopyCore.ReadStableAssetEvidence(item.path, "transaction import");
                        var imported = AssetDatabase.LoadMainAssetAtPath(item.path);
                        Need(SceneObjectCopyCore.StableFileEvidenceMatches(item.file, after.File)
                            && (item.meta == null || SceneObjectCopyCore.StableFileEvidenceMatches(item.meta, after.Meta))
                            && imported, "Unconfirmed import: " + item.path);
                        owned.Add((item.path, after));
                        createdAssetPaths.Add(item.path);
                        createdAssetPaths.Add(item.path + ".meta");
                        if (prefabActiveSelf[item.path] != null)
                            Need(imported is GameObject root && root.activeSelf == (bool)prefabActiveSelf[item.path],
                                "Imported prefab does not match the final active state: " + item.path);
                    }
                    catch (Exception error) { failure ??= error; }
                }
                if (failure != null) throw failure;
            }
            foreach (var pair in saveAssets)
            {
                Stopped();
                RequireOriginal(pair.Key);
                EditorUtility.SetDirty(pair.Value);
                AssetDatabase.SaveAssetIfDirty(pair.Value);
                Need(!EditorUtility.IsDirty(pair.Value), "Asset still dirty: " + pair.Key);
                RecordSave(pair.Key);
            }
            if (sceneChanged)
            {
                Stopped();
                Need(Scene == SceneManager.GetActiveScene(), "Active scene changed.");
                RequireOriginal(Scene.path);
                sceneSaveAttempted = true;
                Need(NewSceneSaveAssets.SaveScene(Scene, Scene.path), "Scene save failed.");
                Need(!Scene.isDirty && Scene == SceneManager.GetActiveScene(), "Saved scene changed.");
                RecordSave(Scene.path);
            }
        }

        JObject PersistedFiles()
        {
            var files = new JObject();
            foreach (var pair in owned)
            {
                files[pair.path] = pair.evidence.File.Digest;
                files[pair.path + ".meta"] = pair.evidence.Meta.Digest;
            }
            foreach (var folder in folders) files[folder.FolderPath + ".meta"] = folder.FolderMetaDigest;
            return files;
        }

        void Restore(JArray errors)
        {
            foreach (var pair in owned.AsEnumerable().Reverse())
            {
                var path = pair.path;
                try
                {
                    var current = SceneObjectCopyCore.ReadStableAssetEvidence(path, "transaction recovery");
                    Need(SceneObjectCopyCore.StableAssetEvidenceMatches(pair.evidence, current, true),
                        "Preserved changed asset or metadata: " + path);
                    if (!original.TryGetValue(path, out var bytes))
                    {
                        Need(AssetDatabase.DeleteAsset(path), "Could not remove " + path);
                        continue;
                    }
                    if (current.File.Digest == baseline[path].File.Digest) continue;
                    var temp = path + "." + Guid.NewGuid().ToString("N") + "~";
                    try
                    {
                        using (var stream = new FileStream(temp, FileMode.CreateNew, FileAccess.Write, FileShare.None))
                            stream.Write(bytes, 0, bytes.Length);
                        File.Replace(temp, path, null);
                    }
                    catch
                    {
                        if (File.Exists(temp)) errors.Add("Unresolved recovery file: " + temp);
                        throw;
                    }
                    AssetDatabase.ImportAsset(path, ImportAssetOptions.ForceSynchronousImport);
                }
                catch (Exception error) { errors.Add(path + ": " + error.Message); }
            }
            foreach (var folder in folders.AsEnumerable().Reverse())
                if (!SceneObjectCopyCore.DeleteOwnedStagingFolder(folder))
                    errors.Add("Preserved changed or nonempty directory: " + folder.FolderPath);

            foreach (var path in absent.Concat(directories))
                if (File.Exists(path) || Directory.Exists(path) || (!path.EndsWith(".meta", StringComparison.Ordinal)
                    && !string.IsNullOrEmpty(AssetDatabase.AssetPathToGUID(path, AssetPathToGUIDOptions.OnlyExistingAssets))))
                    errors.Add("Residual: " + path);
            foreach (var pair in baseline)
            {
                try
                {
                    var after = SceneObjectCopyCore.ReadStableAssetEvidence(pair.Key, "transaction recovery readback");
                    Need(pair.Value.Guid == after.Guid && pair.Value.File.Digest == after.File.Digest
                        && SceneObjectCopyCore.StableFileEvidenceMatches(pair.Value.Meta, after.Meta),
                        "Original content, GUID or metadata not restored.");
                }
                catch (Exception error) { errors.Add(pair.Key + ": " + error.Message); }
            }
            if (sceneSaveAttempted && saveCallbacks)
                errors.Add("Scene save callbacks require full checkpoint reconciliation.");
        }
    }
}
