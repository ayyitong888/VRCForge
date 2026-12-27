using System;
using System.Collections.Generic;
using System.Linq;
using Newtonsoft.Json.Linq;
using NUnit.Framework;
using UnityEditor;
using UnityEditor.Animations;
using UnityEngine;
using UnityEngine.Rendering;
using VRC.SDK3.Avatars.Components;
using VRC.SDK3.Avatars.ScriptableObjects;
using VRCForge.Core.MCP;
using VRCForge.Editor;
using Object = UnityEngine.Object;

namespace VRCForge.Tests.EditMode
{
    public sealed class FactBasedAvatarScannerEditModeTests
    {
        [Test]
        public void MaterialScanReportsRendererIdentityAndActualRenderFactsWithoutNameCategory()
        {
            var path = AssetDatabase.GenerateUniqueAssetPath("Assets/FactBasedScannerFixture.mat");
            var root = new GameObject("LooksLikeHairButIsNotEvidence");
            var child = new GameObject("UnknownPart");
            child.transform.SetParent(root.transform);
            try
            {
                var material = new Material(Shader.Find("Standard"));
                AssetDatabase.CreateAsset(material, path);
                // Standard validates the render queue against its configured blend mode on import.
                material.SetFloat("_Mode", 2f);
                material.renderQueue = (int)RenderQueue.Transparent;
                material.SetFloat("_SrcBlend", (float)BlendMode.SrcAlpha);
                material.SetFloat("_DstBlend", (float)BlendMode.OneMinusSrcAlpha);
                var renderer = child.AddComponent<MeshRenderer>();
                renderer.sharedMaterial = material;

                var inventory = ShaderMaterialScanner.BuildPayload(root.name, includeTextures: false);
                var row = inventory.materials.Single();

                Assert.AreEqual("UnknownPart", row.renderer_path.Split('/').Last());
                Assert.AreEqual(material.name, row.material_name);
                Assert.AreEqual(material.shader.name, row.shader_name);
                Assert.AreEqual("Transparent", row.render_mode);
                Assert.AreEqual("unknown", row.category);
                Assert.AreEqual((int)RenderQueue.Transparent, row.render_queue);
                Assert.AreEqual((float)BlendMode.SrcAlpha, row.src_blend);
                Assert.AreEqual((float)BlendMode.OneMinusSrcAlpha, row.dst_blend);
            }
            finally
            {
                Object.DestroyImmediate(root);
                AssetDatabase.DeleteAsset(path);
            }
        }

        [Test]
        public void AvatarScansReportSdkMenuAnimatorAndRendererFactsWithoutNameInference()
        {
            var root = new GameObject("FactBasedAvatarScannerFixture_" + Guid.NewGuid().ToString("N"));
            var arbitraryRendererObject = new GameObject("Node_715");
            arbitraryRendererObject.transform.SetParent(root.transform, false);
            arbitraryRendererObject.AddComponent<MeshRenderer>();
            var descriptor = root.AddComponent<VRCAvatarDescriptor>();
            var menu = ScriptableObject.CreateInstance<VRCExpressionsMenu>();
            var subMenu = ScriptableObject.CreateInstance<VRCExpressionsMenu>();
            var parameters = ScriptableObject.CreateInstance<VRCExpressionParameters>();
            var controllerPath = AssetDatabase.GenerateUniqueAssetPath("Assets/FactBasedScannerFixture.controller");
            AnimatorController controller = null;
            try
            {
                const string parameterName = "ArbitraryParameterName";
                parameters.parameters = new[]
                {
                    new VRCExpressionParameters.Parameter
                    {
                        name = parameterName,
                        valueType = VRCExpressionParameters.ValueType.Int,
                        defaultValue = 0f,
                        saved = false,
                        networkSynced = true
                    },
                    new VRCExpressionParameters.Parameter
                    {
                        name = "ContinuousSubParameter",
                        valueType = VRCExpressionParameters.ValueType.Float,
                        defaultValue = 0f
                    }
                };
                menu.controls = new List<VRCExpressionsMenu.Control>
                {
                    new VRCExpressionsMenu.Control
                    {
                        name = "ArbitraryControlName",
                        type = VRCExpressionsMenu.Control.ControlType.Toggle,
                        parameter = new VRCExpressionsMenu.Control.Parameter { name = parameterName },
                        value = 1f
                    },
                    new VRCExpressionsMenu.Control
                    {
                        name = "Continuous",
                        type = VRCExpressionsMenu.Control.ControlType.RadialPuppet,
                        subParameters = new[]
                        {
                            new VRCExpressionsMenu.Control.Parameter { name = "ContinuousSubParameter" }
                        },
                    },
                    new VRCExpressionsMenu.Control
                    {
                        name = "Page",
                        type = VRCExpressionsMenu.Control.ControlType.SubMenu,
                        subMenu = subMenu
                    }
                };
                subMenu.controls = new List<VRCExpressionsMenu.Control>
                {
                    new VRCExpressionsMenu.Control
                    {
                        name = "ArbitraryNestedControl",
                        type = VRCExpressionsMenu.Control.ControlType.Toggle,
                        parameter = new VRCExpressionsMenu.Control.Parameter { name = parameterName },
                        value = 0f
                    }
                };
                descriptor.expressionParameters = parameters;
                descriptor.expressionsMenu = menu;

                controller = AnimatorController.CreateAnimatorControllerAtPath(controllerPath);
                controller.AddParameter(parameterName, AnimatorControllerParameterType.Int);
                var controllerLayer = controller.layers[0];
                controllerLayer.name = "FactsLayer";
                var machine = controllerLayer.stateMachine;
                var anyTarget = machine.AddState("AnyTarget");
                machine.AddAnyStateTransition(anyTarget).AddCondition(
                    AnimatorConditionMode.Equals, 0f, parameterName);
                machine.AddEntryTransition(anyTarget).AddCondition(
                    AnimatorConditionMode.Greater, 10f, parameterName);
                anyTarget.AddTransition(anyTarget).AddCondition(
                    AnimatorConditionMode.Equals, 1f, parameterName);

                var nestedMachine = machine.AddStateMachine("NestedMachine");
                var nestedState = nestedMachine.AddState("NestedState");
                nestedMachine.AddAnyStateTransition(nestedState).AddCondition(
                    AnimatorConditionMode.Equals, 1f, parameterName);
                nestedMachine.AddEntryTransition(nestedState).AddCondition(
                    AnimatorConditionMode.Equals, 0f, parameterName);
                nestedState.AddTransition(nestedState).AddCondition(
                    AnimatorConditionMode.Equals, 1f, parameterName);
                machine.AddStateMachineTransition(nestedMachine, anyTarget).AddCondition(
                    AnimatorConditionMode.Equals, 1f, parameterName);
                controller.layers = new[] { controllerLayer };
                descriptor.baseAnimationLayers = new[]
                {
                    new VRCAvatarDescriptor.CustomAnimLayer
                    {
                        type = VRCAvatarDescriptor.AnimLayerType.FX, isDefault = false, animatorController = controller
                    }
                };
                descriptor.specialAnimationLayers = new[]
                {
                    new VRCAvatarDescriptor.CustomAnimLayer
                    {
                        type = VRCAvatarDescriptor.AnimLayerType.Sitting, isDefault = false, animatorController = controller
                    }
                };

                var parameterResult = (VRCForgeToolResult)AvatarParameterScanner.HandleCommand(
                    new JObject { ["avatarPath"] = root.name });
                Assert.IsTrue(parameterResult.IsSuccessful, parameterResult.Message);
                var parameterData = JObject.FromObject(parameterResult.Payload);
                Assert.AreEqual(parameters.CalcTotalCost(), (int)parameterData["sourceDescriptorUsage"]["totalBitUsage"]);
                Assert.AreEqual(VRCExpressionParameters.MAX_PARAMETER_COST - parameters.CalcTotalCost(),
                    (int)parameterData["sourceDescriptorUsage"]["remainingBits"]);
                var parameterFacts = parameterData?["referenceValueDomains"]?
                    .Children<JObject>()
                    .Single(fact => fact["name"]?.ToString() == parameterName);
                Assert.NotNull(parameterFacts);
                CollectionAssert.AreEquivalent(new[] { 0f, 1f }, parameterFacts["menuValues"].Values<float>());
                CollectionAssert.Contains(parameterFacts["animatorConditionModes"].Values<string>(), "Equals");
                CollectionAssert.Contains(parameterFacts["animatorConditionModes"].Values<string>(), "Greater");
                var continuous = parameterData["referenceValueDomains"].Children<JObject>()
                    .Single(fact => (string)fact["name"] == "ContinuousSubParameter");
                Assert.IsTrue(continuous["menuReferences"].Children<JObject>()
                    .Any(reference => reference["referenceKind"]?.ToString() == "subParameter"));
                Assert.IsTrue(parameterFacts["animatorConditions"].Children<JObject>()
                    .Any(condition => condition["sourceKind"]?.ToString() == "any_state"));
                Assert.IsTrue(parameterFacts["animatorConditions"].Children<JObject>()
                    .Any(condition => condition["sourceKind"]?.ToString() == "entry"));
                Assert.IsTrue(parameterFacts["animatorConditions"].Children<JObject>()
                    .Any(condition => condition["sourceKind"]?.ToString() == "state"));
                Assert.IsTrue(parameterFacts["animatorConditions"].Children<JObject>()
                    .Any(condition => condition["sourceKind"]?.ToString() == "state_machine"));
                Assert.IsTrue(parameterFacts["animatorConditions"].Children<JObject>()
                    .Any(condition => condition["group"]?.ToString() == "special"));
                Assert.IsNull(parameterData["suggestions"]);
                CollectionAssert.AreEquivalent(new[] { 0f, 1f }, parameterFacts["animatorValues"].Values<float>());

                var controlsResult = (VRCForgeToolResult)AvatarControlScanner.HandleCommand(
                    new JObject { ["avatarPath"] = root.name });
                Assert.IsTrue(controlsResult.IsSuccessful, controlsResult.Message);
                var controlsData = JObject.FromObject(controlsResult.Payload);
                var sceneItem = controlsData?["items"]?
                    .Children<JObject>()
                    .Single(item => item["source"]?.ToString() == "scene_object"
                        && item["objectPath"]?.ToString().EndsWith("/Node_715", StringComparison.Ordinal) == true);
                Assert.NotNull(sceneItem);
                CollectionAssert.Contains(sceneItem["componentTypes"].Values<string>(), typeof(MeshRenderer).FullName);
                Assert.AreEqual(1, sceneItem["renderers"].Count());
                Assert.IsTrue(controlsData["items"].Children<JObject>().Any(item =>
                    (string)item["source"] == "menu_control" && (string)item["parameterName"] == parameterName));
            }
            finally
            {
                if (controller != null)
                {
                    AssetDatabase.DeleteAsset(controllerPath);
                }
                Object.DestroyImmediate(parameters);
                Object.DestroyImmediate(subMenu);
                Object.DestroyImmediate(menu);
                Object.DestroyImmediate(root);
            }
        }
    }
}
