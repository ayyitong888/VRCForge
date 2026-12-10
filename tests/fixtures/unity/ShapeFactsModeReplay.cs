using System;
using System.IO;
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
    private const string SharedShape = "SharedShapeName";

    static ShapeFactsModeReplay()
    {
        if (SessionState.GetBool(ReplayKey, false))
            EditorApplication.playModeStateChanged += OnPlayMode;
    }

    public static void Run()
    {
        try
        {
            var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var avatar = new GameObject(AvatarName);
            AddRenderer(avatar.transform, "Body", 12);
            AddRenderer(avatar.transform, "Coat", 21);
            var clip = new AnimationClip { name = "Coat weighs 66" };
            AnimationUtility.SetEditorCurve(clip, EditorCurveBinding.FloatCurve(
                "Coat", typeof(SkinnedMeshRenderer), "blendShape." + SharedShape), AnimationCurve.Constant(0, 1, 66));
            AssetDatabase.CreateAsset(clip, "Assets/CoatShapeReplay.anim");
            var animator = avatar.AddComponent<Animator>();
            animator.cullingMode = AnimatorCullingMode.AlwaysAnimate;
            animator.runtimeAnimatorController = AnimatorController.CreateAnimatorControllerAtPathWithClip(
                "Assets/CoatShapeReplay.controller", clip);
            EditorSceneManager.SaveScene(scene, "Assets/ShapeFactsReplay.unity");
            var edit = ReadDrivers();
            Require((string)edit["observationMode"] == "edit", "Edit sample was mislabeled.");
            CheckWeight(edit["defaultPose"]["nonZero"], "Body", 12);
            CheckWeight(edit["defaultPose"]["nonZero"], "Coat", 21);
            SessionState.SetBool(ReplayKey, true);
            EditorApplication.playModeStateChanged += OnPlayMode;
            EditorApplication.isPlaying = true;
        }
        catch (Exception exception)
        {
            Fail(exception);
        }
    }

    private static void AddRenderer(Transform root, string name, float weight)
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
        mesh.AddBlendShapeFrame(SharedShape, 100, new[] { Vector3.right, Vector3.zero, Vector3.zero }, null, null);
        AssetDatabase.CreateAsset(mesh, "Assets/" + name + "ShapeReplay.asset");
        renderer.sharedMesh = mesh;
        renderer.rootBone = root;
        renderer.bones = new[] { root };
        renderer.updateWhenOffscreen = true;
        renderer.SetBlendShapeWeight(0, weight);
    }

    private static void OnPlayMode(PlayModeStateChange state)
    {
        if (state != PlayModeStateChange.EnteredPlayMode) return;
        EditorApplication.playModeStateChanged -= OnPlayMode;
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
                    CheckWeight(play["defaultPose"]["nonZero"], "Body", 12);
                    CheckWeight(play["defaultPose"]["nonZero"], "Coat", 21);
                    CheckWeight(play["playPose"]["nonZero"], "Body", 12);
                    CheckWeight(play["playPose"]["nonZero"], "Coat", 66);
                    var bindings = (JArray)play["playPose"]["animationBindings"];
                    Require(bindings.Count == 1 && (string)bindings[0]["rendererPath"] == AvatarName + "/Coat"
                        && (string)bindings[0]["clipPath"] == "Assets/CoatShapeReplay.anim",
                        "Live clip must identify only its exact renderer among identically named shape keys.");
                    File.WriteAllText("shape-facts-replay.json", play.ToString());
                    SessionState.EraseBool(ReplayKey);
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

    private static void CheckWeight(JToken rows, string name, float expected)
    {
        foreach (var row in rows)
            if ((string)row["rendererPath"] == AvatarName + "/" + name && Mathf.Approximately((float)row["currentWeight"], expected))
                return;
        throw new InvalidOperationException("Expected non-zero weight was not observed for " + name);
    }

    private static void Require(bool value, string message)
    {
        if (!value) throw new InvalidOperationException(message);
    }

    private static void Fail(Exception exception)
    {
        SessionState.EraseBool(ReplayKey);
        File.WriteAllText("shape-facts-replay.error.txt", exception.ToString());
        EditorApplication.Exit(1);
    }
}
