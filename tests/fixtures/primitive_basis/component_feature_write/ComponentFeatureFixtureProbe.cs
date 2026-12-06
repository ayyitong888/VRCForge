using VRCForge.Core.MCP;
using System;
using System.IO;
using System.Linq;
using System.Reflection;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;
using UnityEngine.SceneManagement;
using VRCForge.Editor;

public static class ComponentFeatureFixtureProbe
{
    private const string ProbeFolder = "Assets/VRCForge/Generated/ComponentFeatureProbe";
    private const string ScenePath = ProbeFolder + "/ComponentFeatureProbe.unity";
    private const string ToggleHostPath = "Avatar/FeatureHost";
    private const string ArmatureHostPath = "Avatar/ArmatureFeatureHost";
    private const string EmbeddedPackageFolder = "com.vrcfury.vrcfury";
    private static byte[] BaselineSceneBytes = Array.Empty<byte>();
    private static readonly JObject Evidence = new JObject();

    public static void Run()
    {
        try
        {
            CleanupBestEffort();
            VerifyMutationFailureSignals();
            PrepareScene();
            var baselineDigest = FileDigest(AbsoluteAssetPath(ScenePath));
            var baselineMetaDigest = FileDigest(AbsoluteAssetPath(ScenePath) + ".meta");
            BaselineSceneBytes = File.ReadAllBytes(AbsoluteAssetPath(ScenePath));

            VerifyMissingPackageFailsClosed();
            VerifyMethodSignatureDriftFailsClosed();
            ComponentFeatureWriteCore.ValidateCompatibility();
            VerifyUnknownFieldFailsClosed(baselineDigest, baselineMetaDigest);
            VerifyPreviewZeroWrite(baselineDigest, baselineMetaDigest);
            VerifyStaleExpectedBeforeFailsClosed(baselineDigest, baselineMetaDigest);
            VerifyPartialFailureRestore(baselineDigest, baselineMetaDigest);
            VerifyBenignSceneReserializationAccepted(baselineDigest, baselineMetaDigest);
            RunToggleLifecycle(baselineDigest, baselineMetaDigest);
            RunArmatureLinkLifecycle(baselineDigest, baselineMetaDigest);

            EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            Require(AssetDatabase.DeleteAsset(ProbeFolder), "fixture cleanup");
            AssetDatabase.SaveAssets();
            AssetDatabase.Refresh(ImportAssetOptions.ForceSynchronousImport);
            Require(!File.Exists(AbsoluteAssetPath(ScenePath)), "scene residue");
            Require(!File.Exists(AbsoluteAssetPath(ScenePath) + ".meta"), "scene metadata residue");

            Evidence["schema"] = "vrcforge.component_feature_fixture_evidence.v1";
            Evidence["projectPath"] = CurrentProjectPath();
            Evidence["cleanupVerified"] = true;
            File.WriteAllText(
                EvidencePath(),
                Evidence.ToString(Newtonsoft.Json.Formatting.Indented)
            );

            Debug.Log("VRCFORGE_COMPONENT_FEATURE_PROBE_OK");
            EditorApplication.Exit(0);
        }
        catch (Exception exception)
        {
            Debug.LogException(exception);
            CleanupBestEffort();
            EditorApplication.Exit(1);
        }
    }

    private static void PrepareScene()
    {
        EnsureFolder("Assets/VRCForge", "Generated");
        if (AssetDatabase.IsValidFolder(ProbeFolder))
        {
            AssetDatabase.DeleteAsset(ProbeFolder);
        }
        AssetDatabase.CreateFolder("Assets/VRCForge/Generated", "ComponentFeatureProbe");
        var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
        var avatar = new GameObject("Avatar");
        AddChild(avatar, "FeatureHost");
        var hat = AddChild(avatar, "Hat");
        AddChild(hat, "Charm");
        AddChild(avatar, "ArmatureFeatureHost");
        AddChild(avatar, "PropRoot");
        AddChild(avatar, "ChestTarget");
        var armature = AddChild(avatar, "Armature");
        var hips = AddChild(armature, "Hips");
        AddChild(hips, "Spine");
        Require(EditorSceneManager.SaveScene(scene, ScenePath), "fixture scene save");
        Require(!scene.isDirty, "fixture scene dirty after save");
        Undo.ClearAll();
    }

    private static void VerifyMissingPackageFailsClosed()
    {
        var packageJson = Path.Combine(PackageRoot(), "package.json");
        var backup = Path.Combine(
            CurrentProjectPath(),
            "Temp",
            "vrcforge-component-feature-package-" + Guid.NewGuid().ToString("N") + ".json"
        );
        Directory.CreateDirectory(Path.GetDirectoryName(backup));
        Require(File.Exists(packageJson), "package manifest precondition");
        try
        {
            File.Move(packageJson, backup);
            ExpectCompatibilityFailure("missing package accepted");
        }
        finally
        {
            if (!File.Exists(packageJson) && File.Exists(backup))
            {
                File.Move(backup, packageJson);
            }
        }
        Require(File.Exists(packageJson) && !File.Exists(backup), "package manifest restore");
    }

    private static void VerifyMethodSignatureDriftFailsClosed()
    {
        var failed = false;
        try
        {
            ComponentFeatureWriteCore.RunMethodSignatureDriftProbe();
        }
        catch (ComponentFeatureWriteException)
        {
            failed = true;
        }
        Require(failed, "method signature drift accepted");
    }

    private static void VerifyUnknownFieldFailsClosed(
        string baselineDigest,
        string baselineMetaDigest)
    {
        var request = ToggleRequest(true);
        request["typeName"] = "arbitrary.runtime.type";
        RequireFailure(request, "unknown field accepted");
        VerifyBaseline(baselineDigest, baselineMetaDigest, "unknown field");
    }

    private static void VerifyPreviewZeroWrite(
        string baselineDigest,
        string baselineMetaDigest)
    {
        var beforeBytes = File.ReadAllBytes(AbsoluteAssetPath(ScenePath));
        var beforeMetaBytes = File.ReadAllBytes(AbsoluteAssetPath(ScenePath) + ".meta");
        var beforeComponents = FeatureCount(ToggleHostPath, ComponentFeatureWriteCore.ToggleKind);
        var preview = RequireSuccess(ComponentFeatureWriterTool.HandleCommand(ToggleRequest(true)));
        Require(preview.Value<bool>("preview"), "preview flag");
        Require(!preview.Value<bool>("changed"), "preview changed");
        Require(!preview.Value<bool>("saved"), "preview saved");
        Require(preview.Value<int>("mutationCount") == 0, "preview mutation count");
        Require(preview.Value<bool>("wouldChange"), "preview wouldChange");
        Require(FeatureCount(ToggleHostPath, ComponentFeatureWriteCore.ToggleKind) == beforeComponents,
            "preview component count");
        Require(File.ReadAllBytes(AbsoluteAssetPath(ScenePath)).SequenceEqual(beforeBytes),
            "preview scene bytes");
        Require(File.ReadAllBytes(AbsoluteAssetPath(ScenePath) + ".meta").SequenceEqual(beforeMetaBytes),
            "preview metadata bytes");
        VerifyBaseline(baselineDigest, baselineMetaDigest, "preview zero write");
    }

    private static void VerifyStaleExpectedBeforeFailsClosed(
        string baselineDigest,
        string baselineMetaDigest)
    {
        var request = ToggleRequest(true);
        var preview = RequireSuccess(ComponentFeatureWriterTool.HandleCommand(request));
        var approved = ApprovedRequest(request, preview);
        approved["expectedHostObjectId"] = "wrong object";
        RequireFailure(approved, "stale expected-before accepted");
        Require(FeatureCount(ToggleHostPath, ComponentFeatureWriteCore.ToggleKind) == 0,
            "stale request created component");
        VerifyBaseline(baselineDigest, baselineMetaDigest, "stale restore");
    }

    private static void VerifyBenignSceneReserializationAccepted(string baselineDigest, string baselineMetaDigest)
    {
        var request = ToggleRequest(true);
        var preview = RequireSuccess(ComponentFeatureWriterTool.HandleCommand(request));
        var path = AbsoluteAssetPath(ScenePath);
        var original = File.ReadAllBytes(path);
        var timestamp = File.GetLastWriteTimeUtc(path);
        var updated = original.Concat(new[] { (byte)'\n' }).ToArray();
        try
        {
            File.WriteAllBytes(path, updated);
            File.SetLastWriteTimeUtc(path, timestamp);
            var actual = RequireSuccess(ComponentFeatureWriterTool.HandleCommand(ApprovedRequest(request, preview)));
            VerifyApplyPayload(actual, ComponentFeatureWriteCore.ToggleKind);
            Require(File.ReadAllBytes(path).SequenceEqual(updated), "in-memory write replaced the reserialized scene");
            Undo.PerformUndo();
            Require(FeatureCount(ToggleHostPath, ComponentFeatureWriteCore.ToggleKind) == 0, "reserialized scene Undo");
        }
        finally
        {
            File.WriteAllBytes(path, original);
            File.SetLastWriteTimeUtc(path, timestamp);
        }
        VerifyBaseline(baselineDigest, baselineMetaDigest, "scene reserialization");
    }

    private static void RunToggleLifecycle(string baselineDigest, string baselineMetaDigest)
    {
        var request = ToggleRequest(true);
        var preview = RequireSuccess(ComponentFeatureWriterTool.HandleCommand(request));
        var path = AbsoluteAssetPath(ScenePath);
        File.SetLastWriteTimeUtc(path, File.GetLastWriteTimeUtc(path).AddSeconds(-5));
        var apply = ApplyAfterUnrelatedPackageDocumentationChange(ApprovedRequest(request, preview));
        Evidence["toggle"] = new JObject
        {
            ["request"] = request.DeepClone(),
            ["preview"] = preview.DeepClone(),
            ["apply"] = apply.DeepClone()
        };
        VerifyApplyPayload(apply, ComponentFeatureWriteCore.ToggleKind);
        Require(FeatureCount(ToggleHostPath, ComponentFeatureWriteCore.ToggleKind) == 1,
            "toggle CreateNew count");
        Require(
            ComponentFeatureWriteCore.ResolveUniqueGameObject(
                SceneManager.GetActiveScene(),
                ToggleHostPath,
                "toggle host"
            ).activeSelf,
            "toggle apply changed host active state"
        );
        var appliedDigest = FileDigest(path);
        Require(appliedDigest == baselineDigest, "toggle writes in memory");
        VerifyDuplicateFeatureFailsClosed(request, appliedDigest);
        Undo.PerformUndo();
        Require(FeatureCount(ToggleHostPath, ComponentFeatureWriteCore.ToggleKind) == 0,
            "toggle undo component residue");
        VerifyBaseline(baselineDigest, baselineMetaDigest, "toggle undo restore");
        Undo.ClearAll();
    }

    private static JObject ApplyAfterUnrelatedPackageDocumentationChange(JObject request)
    {
        var readme = Path.Combine(PackageRoot(), "vrcforge-disposable-fixture-readme.txt");
        Require(!File.Exists(readme), "temporary package documentation already exists");
        try
        {
            File.WriteAllText(readme, "Unrelated documentation change");
            return RequireSuccess(ComponentFeatureWriterTool.HandleCommand(request));
        }
        finally
        {
            File.Delete(readme);
        }
    }

    private static void VerifyDuplicateFeatureFailsClosed(JObject request, string appliedDigest)
    {
        var duplicate = (JObject)request.DeepClone();
        duplicate["preview"] = true;
        duplicate["saveScene"] = false;
        RequireFailure(duplicate, "duplicate component accepted");
        Require(
            FileDigest(AbsoluteAssetPath(ScenePath)) == appliedDigest,
            "duplicate rejection changed scene"
        );
        Require(FeatureCount(ToggleHostPath, ComponentFeatureWriteCore.ToggleKind) == 1,
            "duplicate rejection changed component count");
    }

    private static void RunArmatureLinkLifecycle(
        string baselineDigest,
        string baselineMetaDigest)
    {
        var request = ArmatureRequest(true);
        var preview = RequireSuccess(ComponentFeatureWriterTool.HandleCommand(request));
        var apply = RequireSuccess(ComponentFeatureWriterTool.HandleCommand(
            ApprovedRequest(request, preview)
        ));
        Evidence["armatureLink"] = new JObject
        {
            ["request"] = request.DeepClone(),
            ["preview"] = preview.DeepClone(),
            ["apply"] = apply.DeepClone()
        };
        VerifyApplyPayload(apply, ComponentFeatureWriteCore.ArmatureLinkKind);
        Require(FeatureCount(ArmatureHostPath, ComponentFeatureWriteCore.ArmatureLinkKind) == 1,
            "armature CreateNew count");
        Require(
            FileDigest(AbsoluteAssetPath(ScenePath)) == baselineDigest,
            "armature writes in memory"
        );
        Undo.PerformUndo();
        Require(FeatureCount(ArmatureHostPath, ComponentFeatureWriteCore.ArmatureLinkKind) == 0,
            "armature undo component residue");
        VerifyBaseline(baselineDigest, baselineMetaDigest, "armature undo restore");
        Undo.ClearAll();
    }

    private static void VerifyPartialFailureRestore(
        string baselineDigest,
        string baselineMetaDigest)
    {
        var request = new ComponentFeatureRequest
        {
            ScenePath = ScenePath,
            GameObjectPath = ToggleHostPath,
            FeatureKind = ComponentFeatureWriteCore.ToggleKind,
            MenuPath = "Wardrobe/Hat",
            TargetObjectPaths = new System.Collections.Generic.List<string>
            {
                "Avatar/Hat",
                "Avatar/Hat/Charm"
            },
            Slider = false,
            DefaultOn = true,
            Saved = true,
            GlobalParameter = "Wardrobe_Hat"
        };
        var snapshot = ComponentFeatureWriteCore.BuildPreview(request);
        Undo.IncrementCurrentGroup();
        var undoGroup = Undo.GetCurrentGroup();
        Undo.SetCurrentGroupName("Probe component feature partial rollback");
        Undo.RegisterCompleteObjectUndo(snapshot.Host.Host, "Probe component feature partial rollback");
        Component created;
        ComponentFeatureWriteCore.InvokePublicCreate(snapshot, out created);
        Require(created != null, "partial rollback component creation");
        Undo.RegisterCreatedObjectUndo(created, "Probe component feature partial rollback");
        EditorSceneManager.MarkSceneDirty(snapshot.Scene.Scene);
        Require(FeatureCount(ToggleHostPath, ComponentFeatureWriteCore.ToggleKind) == 1,
            "partial rollback mutation missing");
        Require(
            FileDigest(AbsoluteAssetPath(ScenePath)) == baselineDigest,
            "partial rollback fixture wrote scene bytes"
        );

        var restore = typeof(ComponentFeatureWriterTool).GetMethod(
            "TryRestoreFailedApply",
            BindingFlags.NonPublic | BindingFlags.Static
        );
        Require(restore != null, "partial rollback helper");
        var restored = (bool)restore.Invoke(null, new object[] { snapshot, created, undoGroup });
        var after = ComponentFeatureWriteCore.ResolveSavedScene(ScenePath);
        var featureCount = FeatureCount(ToggleHostPath, ComponentFeatureWriteCore.ToggleKind);
        var sameScene = snapshot.Scene.Path == after.Path
            && snapshot.Scene.Guid == after.Guid && snapshot.Scene.Handle == after.Handle;
        Debug.Log($"Component feature rollback restored={restored}, sameScene={sameScene}, "
            + $"remainingFeatures={featureCount}, dirtyBefore={snapshot.Scene.Dirty}, dirtyAfter={after.Dirty}");
        Require(restored && sameScene, "partial rollback helper failed");
        Require(featureCount == 0, "partial rollback component residue");
        VerifyBaseline(baselineDigest, baselineMetaDigest, "partial rollback restore");
        Undo.ClearAll();
    }

    private static void VerifyMutationFailureSignals()
    {
        var required = (VRCForgeToolResult)ComponentFeatureWriteCore.BuildMutationFailure(false);
        Require(!required.IsSuccessful, "restore-required success");
        var requiredData = JObject.FromObject(required.Payload);
        Require(requiredData != null, "restore-required data");
        Require(requiredData.Value<bool>("mutationStarted"), "mutationStarted");
        Require(requiredData.Value<bool>("checkpointRestoreRequired"),
            "checkpointRestoreRequired");
        Require(requiredData.Value<bool>("cleanupRequired"), "cleanupRequired");
        Require(requiredData.Value<string>("operationState") == "checkpoint_restore_required",
            "restore-required operation state");

        var restored = (VRCForgeToolResult)ComponentFeatureWriteCore.BuildMutationFailure(true);
        Require(!restored.IsSuccessful, "restored success");
        var restoredData = JObject.FromObject(restored.Payload);
        Require(restoredData != null && restoredData.Value<bool>("restored"), "restored flag");
        Require(!restoredData.Value<bool>("checkpointRestoreRequired"),
            "restored checkpointRestoreRequired");
        Require(!restoredData.Value<bool>("cleanupRequired"), "restored cleanupRequired");
    }

    private static JObject ToggleRequest(bool preview)
    {
        return new JObject
        {
            ["scenePath"] = ScenePath,
            ["gameObjectPath"] = ToggleHostPath,
            ["featureKind"] = ComponentFeatureWriteCore.ToggleKind,
            ["menuPath"] = "Wardrobe/Hat",
            ["targetObjectPaths"] = new JArray("Avatar/Hat", "Avatar/Hat/Charm"),
            ["slider"] = false,
            ["defaultOn"] = true,
            ["saved"] = true,
            ["globalParameter"] = "Wardrobe_Hat",
            ["preview"] = preview,
            ["saveScene"] = !preview,
            ["expectedProjectPath"] = CurrentProjectPath()
        };
    }

    private static JObject ArmatureRequest(bool preview)
    {
        return new JObject
        {
            ["scenePath"] = ScenePath,
            ["gameObjectPath"] = ArmatureHostPath,
            ["featureKind"] = ComponentFeatureWriteCore.ArmatureLinkKind,
            ["linkFromPath"] = "Avatar/PropRoot",
            ["linkTargets"] = new JArray
            {
                new JObject
                {
                    ["targetKind"] = "humanoid_bone",
                    ["target"] = "Chest",
                    ["offset"] = "SpineOffset"
                },
                new JObject
                {
                    ["targetKind"] = "game_object",
                    ["target"] = "Avatar/ChestTarget",
                    ["offset"] = "Socket"
                },
                new JObject
                {
                    ["targetKind"] = "relative_path",
                    ["target"] = "Armature/Hips/Spine",
                    ["offset"] = ""
                }
            },
            ["recursive"] = true,
            ["align"] = false,
            ["preview"] = preview,
            ["saveScene"] = !preview,
            ["expectedProjectPath"] = CurrentProjectPath()
        };
    }

    private static JObject ApprovedRequest(JObject request, JObject preview)
    {
        var approved = (JObject)request.DeepClone();
        approved["preview"] = false;
        approved["saveScene"] = false;
        var scene = preview["scene"] as JObject;
        var host = preview["host"] as JObject;
        Require(scene != null && host != null, "preview evidence objects");
        approved["expectedProjectPath"] = preview["projectPath"];
        approved["expectedSceneGuid"] = scene["guid"];
        approved["expectedSceneHandle"] = scene["handle"];
        approved["expectedHostObjectId"] = host["objectId"];
        approved["expectedComponentType"] = host["componentType"];
        approved["expectedComponentIndex"] = host["componentIndex"];
        return approved;
    }

    private static void VerifyApplyPayload(JObject apply, string expectedKind)
    {
        Require(!apply.Value<bool>("preview"), "apply preview");
        Require(apply.Value<bool>("changed"), "apply changed");
        Require(!apply.Value<bool>("saved") && apply.Value<bool>("inMemoryReadback"), "apply remains in memory");
        Require(apply.Value<bool>("verified"), "apply verified");
        Require(apply.Value<int>("mutationCount") == 1, "apply mutation count");
        Require(apply.Value<bool>("CreateNew"), "apply CreateNew");
        Require(!apply.Value<bool>("cleanupRequired"), "apply cleanup required");
        var target = apply["target"] as JObject;
        var managed = apply["managedReadback"] as JObject;
        var compatibility = apply["compatibility"] as JObject;
        Require(target != null && target.Value<string>("featureKind") == expectedKind,
            "apply target kind");
        Require(managed != null, "managed readback");
        Require(compatibility != null, "apply compatibility");
        Require(managed["fields"] is JObject, "typed fields read back");
        Require(!string.IsNullOrWhiteSpace(apply.Value<string>("componentGlobalId")), "component identity");
    }

    private static int FeatureCount(string hostPath, string featureKind)
    {
        var compatibility = ComponentFeatureWriteCore.ValidateCompatibility();
        var host = ComponentFeatureWriteCore.ResolveUniqueGameObject(
            SceneManager.GetActiveScene(),
            hostPath,
            "fixture host"
        );
        var serializedType = featureKind == ComponentFeatureWriteCore.ToggleKind
            ? ComponentFeatureWriteCore.ToggleSerializedType
            : ComponentFeatureWriteCore.ArmatureSerializedType;
        return ComponentFeatureWriteCore.GetRootComponents(host, compatibility.RootComponentType)
            .Count(component => ComponentFeatureWriteCore.ReadManagedReferenceType(component) == serializedType);
    }

    private static string FileDigest(string path)
    {
        using (var sha = System.Security.Cryptography.SHA256.Create())
        using (var stream = File.OpenRead(path))
            return BitConverter.ToString(sha.ComputeHash(stream));
    }

    private static void VerifyBaseline(string sceneDigest, string metaDigest, string label)
    {
        if (FileDigest(AbsoluteAssetPath(ScenePath)) != sceneDigest && BaselineSceneBytes.Length != 0)
        {
            var diagnosticFolder = Path.GetFullPath(Path.Combine(
                CurrentProjectPath(),
                "..",
                "undo-diagnostics"
            ));
            Directory.CreateDirectory(diagnosticFolder);
            File.WriteAllBytes(Path.Combine(diagnosticFolder, "baseline.unity"), BaselineSceneBytes);
            File.WriteAllBytes(
                Path.Combine(diagnosticFolder, "actual-" + label.Replace(' ', '-') + ".unity"),
                File.ReadAllBytes(AbsoluteAssetPath(ScenePath))
            );
        }
        Require(FileDigest(AbsoluteAssetPath(ScenePath)) == sceneDigest, label + " scene bytes");
        Require(FileDigest(AbsoluteAssetPath(ScenePath) + ".meta") == metaDigest, label + " metadata bytes");
    }

    private static void ExpectCompatibilityFailure(string label)
    {
        var failed = false;
        try
        {
            ComponentFeatureWriteCore.ValidateCompatibility();
        }
        catch (ComponentFeatureWriteException)
        {
            failed = true;
        }
        Require(failed, label);
    }

    private static JObject RequireSuccess(object response)
    {
        var result = (VRCForgeToolResult)response;
        Require(result.IsSuccessful, "tool returned an error response: " + result.Message);
        return JObject.FromObject(result.Payload);
    }

    private static void RequireFailure(JObject request, string label)
    {
        var result = (VRCForgeToolResult)ComponentFeatureWriterTool.HandleCommand(request);
        Require(!result.IsSuccessful, label);
    }

    private static GameObject AddChild(GameObject parent, string name)
    {
        var child = new GameObject(name);
        child.transform.SetParent(parent.transform, false);
        return child;
    }

    private static void EnsureFolder(string parent, string child)
    {
        var path = parent + "/" + child;
        if (!AssetDatabase.IsValidFolder(path))
        {
            AssetDatabase.CreateFolder(parent, child);
        }
    }

    private static string PackageRoot()
    {
        return Path.Combine(CurrentProjectPath(), "Packages", EmbeddedPackageFolder);
    }

    private static string CurrentProjectPath()
    {
        return Directory.GetParent(Application.dataPath)?.FullName
            ?? throw new InvalidOperationException("project root unavailable");
    }

    private static string AbsoluteAssetPath(string assetPath)
    {
        return Path.Combine(
            CurrentProjectPath(),
            assetPath.Replace('/', Path.DirectorySeparatorChar)
        );
    }

    private static string EvidencePath()
    {
        return Path.GetFullPath(Path.Combine(
            CurrentProjectPath(),
            "..",
            "component-feature-fixture-report.json"
        ));
    }

    private static void CleanupBestEffort()
    {
        try
        {
            if (SceneManager.GetActiveScene().IsValid()
                && SceneManager.GetActiveScene().path == ScenePath)
            {
                EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            }
            if (AssetDatabase.IsValidFolder(ProbeFolder))
            {
                AssetDatabase.DeleteAsset(ProbeFolder);
                AssetDatabase.SaveAssets();
                AssetDatabase.Refresh(ImportAssetOptions.ForceSynchronousImport);
            }
        }
        catch (Exception)
        {
        }
    }

    private static void Require(bool value, string label)
    {
        if (!value)
        {
            throw new InvalidOperationException("Probe failed: " + label);
        }
    }

}
