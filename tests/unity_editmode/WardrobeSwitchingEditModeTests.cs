using System;
using System.Linq;
using Newtonsoft.Json.Linq;
using NUnit.Framework;
using UnityEditor;
using UnityEditor.Animations;
using UnityEngine;
using VRC.SDK3.Avatars.Components;
using VRC.SDK3.Avatars.ScriptableObjects;
using VRCForge.Core.MCP;
using VRCForge.Editor;

namespace VRCForge.Tests.EditMode
{
    public sealed class WardrobeSwitchingEditModeTests
    {
        [Test]
        public void PreviewReportsEmptyAndEmbeddedMotionsWithoutPlanningWritesToThem()
        {
            var id = "WardrobeMotions_" + Guid.NewGuid().ToString("N");
            var folder = AssetDatabase.GUIDToAssetPath(AssetDatabase.CreateFolder("Assets", id));
            var root = new GameObject(id);
            var parameters = ScriptableObject.CreateInstance<VRCExpressionParameters>();
            try
            {
                var avatar = root.AddComponent<VRCAvatarDescriptor>();
                parameters.parameters = new[] { new VRCExpressionParameters.Parameter
                    { name = "Look", valueType = VRCExpressionParameters.ValueType.Int } };
                avatar.expressionParameters = parameters;
                new GameObject("New").transform.SetParent(root.transform, false);
                var controller = AnimatorController.CreateAnimatorControllerAtPath(folder + "/FX.controller");
                controller.AddParameter("Look", AnimatorControllerParameterType.Int);
                avatar.baseAnimationLayers = new[] { new VRCAvatarDescriptor.CustomAnimLayer
                    { type = VRCAvatarDescriptor.AnimLayerType.FX, isDefault = false, animatorController = controller } };
                var machine = controller.layers[0].stateMachine;
                var empty = machine.AddState("Empty");
                var embedded = machine.AddState("Embedded");
                var clip = new AnimationClip { name = "Embedded" };
                AssetDatabase.AddObjectToAsset(clip, controller);
                embedded.motion = clip;
                machine.AddAnyStateTransition(empty).AddCondition(AnimatorConditionMode.Equals, 0, "Look");
                machine.AddAnyStateTransition(embedded).AddCondition(AnimatorConditionMode.Equals, 1, "Look");
                EditorUtility.SetDirty(controller);
                AssetDatabase.SaveAssetIfDirty(controller);
                var preview = (VRCForgeToolResult)WardrobeOutfitWriter.HandleCommand(new JObject
                {
                    ["avatarPath"] = id, ["parameterName"] = "Look", ["outfitName"] = "New",
                    ["objectPaths"] = new JArray("New"), ["preview"] = true, ["clipOutputDir"] = folder,
                    ["addMenuToggle"] = false, ["setObjectsDefaultOff"] = false
                });
                Assert.IsTrue(preview.IsSuccessful, preview.Message);
                var plan = JObject.FromObject(preview.Payload)["plan"];
                Assert.AreEqual("Empty", (string)plan["uneditableExistingStates"].Single()["stateName"]);
                Assert.AreEqual("Embedded", (string)plan["skippedExistingClips"].Single()["clipName"]);
                Assert.IsFalse(plan["existingClipChanges"].HasValues);
                Assert.IsEmpty(AnimationUtility.GetCurveBindings(clip));
            }
            finally
            {
                UnityEngine.Object.DestroyImmediate(root);
                UnityEngine.Object.DestroyImmediate(parameters);
                if (!string.IsNullOrEmpty(folder)) AssetDatabase.DeleteAsset(folder);
            }
        }

        [Test]
        public void AddingAnOutfitRestoresExistingStateWithoutReplacingAuthoredCurves()
        {
            var id = "WardrobeSwitch_" + Guid.NewGuid().ToString("N");
            var folder = AssetDatabase.GUIDToAssetPath(AssetDatabase.CreateFolder("Assets", id));
            var root = new GameObject(id);
            var parameters = ScriptableObject.CreateInstance<VRCExpressionParameters>();
            try
            {
                var avatar = root.AddComponent<VRCAvatarDescriptor>();
                parameters.parameters = new[] { new VRCExpressionParameters.Parameter
                    { name = "Look", valueType = VRCExpressionParameters.ValueType.Int } };
                avatar.expressionParameters = parameters;
                var menu = ScriptableObject.CreateInstance<VRCExpressionsMenu>();
                var owner = ScriptableObject.CreateInstance<VRCExpressionsMenu>();
                var ownerPath = folder + "/Controls.asset";
                owner.controls = new System.Collections.Generic.List<VRCExpressionsMenu.Control>
                {
                    new VRCExpressionsMenu.Control { name = "Original", type = VRCExpressionsMenu.Control.ControlType.Toggle,
                        parameter = new VRCExpressionsMenu.Control.Parameter { name = "Look" }, value = 0 }
                };
                AssetDatabase.CreateAsset(owner, ownerPath);
                menu.controls = new System.Collections.Generic.List<VRCExpressionsMenu.Control>
                {
                    new VRCExpressionsMenu.Control { name = "Looks", type = VRCExpressionsMenu.Control.ControlType.SubMenu, subMenu = owner }
                };
                AssetDatabase.CreateAsset(menu, folder + "/Root.asset");
                avatar.expressionsMenu = menu;
                foreach (var name in new[] { "Original", "Authored", "New", "Second" })
                    new GameObject(name).transform.SetParent(root.transform, false);
                root.transform.Find("New").gameObject.SetActive(false);
                root.transform.Find("Second").gameObject.SetActive(false);
                var controller = AnimatorController.CreateAnimatorControllerAtPath(folder + "/FX.controller");
                controller.AddParameter("Look", AnimatorControllerParameterType.Int);
                avatar.baseAnimationLayers = new[] { new VRCAvatarDescriptor.CustomAnimLayer
                    { type = VRCAvatarDescriptor.AnimLayerType.FX, isDefault = false, animatorController = controller } };
                var machine = controller.layers[0].stateMachine;
                var original = machine.AddState("Original");
                original.writeDefaultValues = false;
                var clip = new AnimationClip { name = "Original" };
                var clipPath = folder + "/Original.anim";
                EditorCurveBinding Binding(string path) => EditorCurveBinding.FloatCurve(path, typeof(GameObject), "m_IsActive");
                AnimationUtility.SetEditorCurve(clip, Binding("Authored"), AnimationCurve.Linear(0f, 1f, .3f, 0f));
                AssetDatabase.CreateAsset(clip, clipPath);
                original.motion = clip;
                machine.AddAnyStateTransition(original).AddCondition(AnimatorConditionMode.Equals, 0f, "Look");
                EditorUtility.SetDirty(controller);
                AssetDatabase.SaveAssetIfDirty(controller);
                var query = new JObject
                {
                    ["avatarPath"] = id, ["parameterName"] = "Look", ["outfitName"] = "New",
                    ["objectPaths"] = new JArray("New"), ["offObjectPaths"] = new JArray("Original", "Authored"),
                    ["preview"] = true, ["clipOutputDir"] = folder, ["addMenuToggle"] = true
                };
                var preview = (VRCForgeToolResult)WardrobeOutfitWriter.HandleCommand(query);
                Assert.IsTrue(preview.IsSuccessful, preview.Message);
                var plan = JObject.FromObject(preview.Payload)["plan"];
                Assert.AreEqual(ownerPath, (string)plan["menuPath"]);
                Assert.IsEmpty((string)plan["menuAssetPath"]);
                var changes = plan["existingClipChanges"][clipPath];
                Assert.IsFalse((bool)changes["New"]);
                Assert.IsTrue((bool)changes["Original"]);
                Assert.IsNull(changes["Authored"]);
                CollectionAssert.Contains(plan["checkpointAssetPaths"].Values<string>().ToArray(), clipPath);
                Assert.IsNull(AnimationUtility.GetEditorCurve(clip, Binding("New")));
                query["preview"] = false;
                query["expectedCheckpointAssetPaths"] = plan["checkpointAssetPaths"];
                query["expectedExistingClipChanges"] = plan["existingClipChanges"];
                root.transform.Find("Original").gameObject.SetActive(false);
                Assert.IsFalse(((VRCForgeToolResult)WardrobeOutfitWriter.HandleCommand(query)).IsSuccessful);
                Assert.IsNull(AnimationUtility.GetEditorCurve(clip, Binding("New")));
                root.transform.Find("Original").gameObject.SetActive(true);
                var applied = (VRCForgeToolResult)WardrobeOutfitWriter.HandleCommand(query);
                Assert.IsTrue(applied.IsSuccessful, applied.Message);
                var firstClipPath = (string)plan["clipPath"];
                var secondQuery = new JObject
                {
                    ["avatarPath"] = id, ["parameterName"] = "Look", ["outfitName"] = "Second",
                    ["objectPaths"] = new JArray("Second"), ["preview"] = true, ["clipOutputDir"] = folder
                };
                var secondPreview = (VRCForgeToolResult)WardrobeOutfitWriter.HandleCommand(secondQuery);
                Assert.IsTrue(secondPreview.IsSuccessful, secondPreview.Message);
                var second = JObject.FromObject(secondPreview.Payload)["plan"];
                Assert.AreEqual(ownerPath, (string)second["menuPath"]);
                Assert.IsFalse((bool)second["existingClipChanges"][firstClipPath]["Second"]);
                secondQuery["preview"] = false;
                secondQuery["expectedCheckpointAssetPaths"] = second["checkpointAssetPaths"];
                secondQuery["expectedExistingClipChanges"] = second["existingClipChanges"];
                var added = (VRCForgeToolResult)WardrobeOutfitWriter.HandleCommand(secondQuery);
                Assert.IsTrue(added.IsSuccessful, added.Message);
                owner = AssetDatabase.LoadAssetAtPath<VRCExpressionsMenu>(ownerPath);
                CollectionAssert.AreEqual(new[] { "Original", "New", "Second" }, owner.controls.Select(item => item.name));
                var firstClip = AssetDatabase.LoadAssetAtPath<AnimationClip>(firstClipPath);
                Assert.AreEqual(1f, AnimationUtility.GetEditorCurve(firstClip, Binding("New"))[0].value);
                Assert.AreEqual(0f, AnimationUtility.GetEditorCurve(firstClip, Binding("Second"))[0].value);
                var secondClip = AssetDatabase.LoadAssetAtPath<AnimationClip>((string)second["clipPath"]);
                Assert.AreEqual(0f, AnimationUtility.GetEditorCurve(secondClip, Binding("New"))[0].value);
                var saved = AssetDatabase.LoadAssetAtPath<AnimationClip>(clipPath);
                Assert.AreEqual(0f, AnimationUtility.GetEditorCurve(saved, Binding("New"))[0].value);
                Assert.AreEqual(1f, AnimationUtility.GetEditorCurve(saved, Binding("Original"))[0].value);
                var preserved = AnimationUtility.GetEditorCurve(saved, Binding("Authored"));
                Assert.AreEqual(2, preserved.length);
                Assert.AreEqual(.3f, preserved[1].time);
                Assert.AreEqual(0f, preserved[1].value);
                var result = (VRCForgeToolResult)WardrobeScanner.HandleCommand(new JObject { ["avatarPath"] = id });
                Assert.IsTrue(result.IsSuccessful, result.Message);
                var audit = JObject.FromObject(result.Payload)["activationAudit"].Children<JObject>()
                    .Single(row => (string)row["clipPath"] == clipPath);
                Assert.AreEqual(.3f, (float)audit["stopTime"], .0001f);
                Assert.AreEqual("multi_key_flip", (string)audit["activationCurves"].Single(row => (string)row["path"] == "Authored")["pattern"]);
                while (owner.controls.Count < VRCExpressionsMenu.MAX_CONTROLS)
                    owner.controls.Add(new VRCExpressionsMenu.Control { name = "Other" });
                var overflow = (VRCForgeToolResult)WardrobeOutfitWriter.HandleCommand(new JObject
                {
                    ["avatarPath"] = id, ["parameterName"] = "Look", ["outfitName"] = "Overflow",
                    ["objectPaths"] = new JArray("New"), ["preview"] = true, ["clipOutputDir"] = folder
                });
                Assert.IsTrue(overflow.IsSuccessful, overflow.Message);
                var nested = JObject.FromObject(overflow.Payload)["plan"];
                Assert.AreEqual(ownerPath, (string)nested["menuPath"]);
                Assert.IsTrue((bool)nested["menuOverflowToSubMenu"]);
                var checkpoint = nested["checkpointAssetPaths"].Values<string>().ToArray();
                CollectionAssert.Contains(checkpoint, ownerPath);
                CollectionAssert.Contains(checkpoint, (string)nested["menuAssetPath"]);
            }
            finally
            {
                UnityEngine.Object.DestroyImmediate(root);
                UnityEngine.Object.DestroyImmediate(parameters);
                if (!string.IsNullOrEmpty(folder)) AssetDatabase.DeleteAsset(folder);
            }
        }
    }
}
