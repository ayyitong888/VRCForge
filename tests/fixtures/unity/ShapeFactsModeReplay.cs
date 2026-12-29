using System;
using System.IO;
using System.Linq;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.Animations;
using UnityEditor.SceneManagement;
using UnityEngine;
using VRCForge.Core.MCP;
using VRCForge.Editor;

[InitializeOnLoad]
public static class ShapeFactsModeReplay
{
    private const string AvatarName = "ShapeFactsReplay";
    private const string ReplayKey = "VRCForge.Tests.ShapeFactsModeReplay";
    private const string BodyShapeKey = ReplayKey + ".BodyShape";
    private const string CoatShapeKey = ReplayKey + ".CoatShape";
    private const string ClipPathKey = ReplayKey + ".ClipPath";
    private const string SharedShape = "SharedShapeName";
    private const string ZeroShape = "DrivenToZero";
    private const string ChestBonePath = AvatarName + "/Chest";

    static ShapeFactsModeReplay()
    {
        if (SessionState.GetBool(ReplayKey, false))
            EditorApplication.playModeStateChanged += OnPlayMode;
    }

    public static void Run() => Run(SharedShape, SharedShape);

    public static void RunDifferentNames() => Run("TorsoFit", "CoatClearance");

    private static void Run(string bodyShape, string coatShape)
    {
        try
        {
            var assetFolder = AssetDatabase.GenerateUniqueAssetPath("Assets/ShapeFactsModeReplay");
            AssetDatabase.CreateFolder("Assets", Path.GetFileName(assetFolder));
            var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var avatar = new GameObject(AvatarName);
            var chest = new GameObject("Chest").transform;
            chest.SetParent(avatar.transform, false);
            AddRenderer(avatar.transform, chest, "Body", bodyShape, 12, assetFolder);
            AddRenderer(avatar.transform, chest, "Coat", coatShape, 21, assetFolder);
            var clip = new AnimationClip { name = "Coat weighs 66" };
            AnimationUtility.SetEditorCurve(clip, EditorCurveBinding.FloatCurve(
                "Coat", typeof(SkinnedMeshRenderer), "blendShape." + coatShape), AnimationCurve.Constant(0, 1, 66));
            AnimationUtility.SetEditorCurve(clip, EditorCurveBinding.FloatCurve(
                "Coat", typeof(SkinnedMeshRenderer), "blendShape." + ZeroShape), AnimationCurve.Constant(0, 1, 0));
            var clipPath = assetFolder + "/CoatShapeReplay.anim";
            AssetDatabase.CreateAsset(clip, clipPath);
            var animator = avatar.AddComponent<Animator>();
            animator.cullingMode = AnimatorCullingMode.AlwaysAnimate;
            animator.runtimeAnimatorController = AnimatorController.CreateAnimatorControllerAtPathWithClip(
                assetFolder + "/CoatShapeReplay.controller", clip);
            EditorSceneManager.SaveScene(scene, assetFolder + "/ShapeFactsReplay.unity");
            var edit = ReadDrivers();
            Require((string)edit["observationMode"] == "edit", "Edit sample was mislabeled.");
            CheckWeight(edit["defaultPose"]["nonZero"], "Body", bodyShape, 12);
            CheckWeight(edit["defaultPose"]["nonZero"], "Coat", coatShape, 21);
            SessionState.SetString(BodyShapeKey, bodyShape);
            SessionState.SetString(CoatShapeKey, coatShape);
            SessionState.SetString(ClipPathKey, clipPath);
            SessionState.SetBool(ReplayKey, true);
            EditorApplication.playModeStateChanged += OnPlayMode;
            EditorApplication.isPlaying = true;
        }
        catch (Exception exception)
        {
            Fail(exception);
        }
    }

    private static void AddRenderer(Transform root, Transform bone, string name, string shapeName, float weight, string assetFolder)
    {
        var child = new GameObject(name);
        child.transform.SetParent(root, false);
        var renderer = child.AddComponent<SkinnedMeshRenderer>();
        var mesh = new Mesh { name = name + " replay" };
        mesh.vertices = new[] { Vector3.zero, Vector3.right, Vector3.up };
        mesh.triangles = new[] { 0, 1, 2 };
        mesh.bindposes = new[] { Matrix4x4.identity };
        var skin = new BoneWeight { boneIndex0 = 0, weight0 = 1 };
        mesh.boneWeights = new[] { skin, skin, skin };
        mesh.AddBlendShapeFrame(shapeName, 100, new[] { Vector3.right, Vector3.zero, Vector3.zero }, null, null);
        if (name == "Coat")
            mesh.AddBlendShapeFrame(ZeroShape, 100, new[] { Vector3.zero, Vector3.up, Vector3.zero }, null, null);
        AssetDatabase.CreateAsset(mesh, assetFolder + "/" + name + "ShapeReplay.asset");
        renderer.sharedMesh = mesh;
        renderer.rootBone = bone;
        renderer.bones = new[] { bone };
        renderer.updateWhenOffscreen = true;
        renderer.SetBlendShapeWeight(0, weight);
        if (name == "Coat") renderer.SetBlendShapeWeight(1, 13);
    }

    private static void OnPlayMode(PlayModeStateChange state)
    {
        if (state != PlayModeStateChange.EnteredPlayMode) return;
        EditorApplication.playModeStateChanged -= OnPlayMode;
        var bodyShape = SessionState.GetString(BodyShapeKey, "");
        var coatShape = SessionState.GetString(CoatShapeKey, "");
        var clipPath = SessionState.GetString(ClipPathKey, "");
        ClearReplay();
        var expires = EditorApplication.timeSinceStartup + 10;
        void Observe()
        {
            var coat = GameObject.Find(AvatarName + "/Coat")?.GetComponent<SkinnedMeshRenderer>();
            if (coat != null && Mathf.Approximately(coat.GetBlendShapeWeight(0), 66))
            {
                EditorApplication.update -= Observe;
                try
                {
                    var play = ReadDrivers();
                    Require((string)play["observationMode"] == "play", "Play sample was mislabeled.");
                    CheckWeight(play["defaultPose"]["nonZero"], "Body", bodyShape, 12);
                    CheckWeight(play["defaultPose"]["nonZero"], "Coat", coatShape, 21);
                    CheckWeight(play["playPose"]["nonZero"], "Body", bodyShape, 12);
                    CheckWeight(play["playPose"]["nonZero"], "Coat", coatShape, 66);
                    CheckWeight(play["defaultPose"]["weights"], "Coat", ZeroShape, 13);
                    CheckWeight(play["playPose"]["weights"], "Coat", ZeroShape, 0);
                    Require(!play["playPose"]["nonZero"].Any(row => (string)row["blendshapeName"] == ZeroShape),
                        "Zero weights must not change the existing nonZero list.");
                    var bindings = (JArray)play["playPose"]["animationBindings"];
                    Require(bindings.Count == 2 && new[] { coatShape, ZeroShape }.All(shape => bindings.Any(row =>
                        (string)row["rendererPath"] == AvatarName + "/Coat" && (int)row["componentIndex"] == 0
                        && (string)row["blendshapeName"] == shape && (string)row["clipPath"] == clipPath)),
                        "Both animated shapes must be reported, including the one driven to zero.");
                    var impact = (VRCForgeToolResult)BlendshapeImpactInspector.HandleCommand(
                        new JObject { ["avatarPath"] = AvatarName });
                    Require(impact.IsSuccessful, impact.Message);
                    var analysis = JObject.FromObject(impact.Payload);
                    var shapes = (JArray)analysis["analyses"];
                    Require(shapes.Count == 2, "Expected one impact record per renderer.");
                    CheckImpact(shapes, "Body", bodyShape);
                    CheckImpact(shapes, "Coat", coatShape);
                    play["impact"] = analysis;
                    var reportPath = bodyShape == coatShape ? "shape-facts-replay.json" : "shape-facts-different-names-replay.json";
                    File.WriteAllText(reportPath, play.ToString());
                    EditorApplication.Exit(0);
                }
                catch (Exception exception) { Fail(exception); }
            }
            else if (EditorApplication.timeSinceStartup >= expires)
            {
                EditorApplication.update -= Observe;
                Fail(new InvalidOperationException("The test animation did not evaluate the coat shape."));
            }
        }
        EditorApplication.update += Observe;
    }

    private static JObject ReadDrivers()
    {
        var receipt = (VRCForgeToolResult)BlendshapeDriverScanner.HandleCommand(new JObject { ["avatarPath"] = AvatarName });
        Require(receipt.IsSuccessful, receipt.Message);
        return JObject.FromObject(receipt.Payload);
    }

    private static void CheckWeight(JToken rows, string name, string shapeName, float expected)
    {
        foreach (var row in rows)
            if ((string)row["rendererPath"] == AvatarName + "/" + name && (string)row["blendshapeName"] == shapeName
                && Mathf.Approximately((float)row["currentWeight"], expected))
                return;
        throw new InvalidOperationException($"Expected {name}/{shapeName} weight {expected}.");
    }

    private static void CheckImpact(JArray shapes, string name, string shapeName)
    {
        foreach (var shape in shapes)
        {
            if ((string)shape["rendererPath"] != AvatarName + "/" + name || (string)shape["shapeName"] != shapeName)
                continue;
            var bones = (JArray)shape["affectedBones"];
            Require((int)shape["movedVertexCount"] == 1 && bones.Count == 1
                && (string)bones[0]["bonePath"] == ChestBonePath && (int)bones[0]["vertexCount"] == 1,
                $"Expected {name}/{shapeName} to move one vertex weighted to {ChestBonePath}.");
            return;
        }
        throw new InvalidOperationException($"Missing impact for {name}/{shapeName}.");
    }

    private static void Require(bool value, string message)
    {
        if (!value) throw new InvalidOperationException(message);
    }

    private static void ClearReplay()
    {
        SessionState.EraseBool(ReplayKey);
        SessionState.EraseString(BodyShapeKey);
        SessionState.EraseString(CoatShapeKey);
        SessionState.EraseString(ClipPathKey);
    }

    private static void Fail(Exception exception)
    {
        ClearReplay();
        File.WriteAllText("shape-facts-replay.error.txt", exception.ToString());
        EditorApplication.Exit(1);
    }
}
