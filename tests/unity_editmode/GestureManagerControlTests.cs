using System;
using System.Collections;
using System.Collections.Generic;
using System.Linq;
using System.IO;
using System.Reflection;
using Newtonsoft.Json.Linq;
using NUnit.Framework;
using UnityEditor;
using UnityEditor.Animations;
using UnityEngine;
using UnityEngine.TestTools;
using VRC.SDK3.Avatars.Components;
using VRC.SDK3.Avatars.ScriptableObjects;
using VRCForge.Core.MCP;
using VRCForge.Editor;
using Control = VRC.SDK3.Avatars.ScriptableObjects.VRCExpressionsMenu.Control;
using Object = UnityEngine.Object;

namespace VRCForge.Tests.EditMode
{
    public sealed class GestureManagerControlTests
    {
        private const string Avatar = "Menu Test";
        private GameObject root, manager;
        private VRCExpressionsMenu sub;

        [UnitySetUp]
        public IEnumerator Connect()
        {
            var path = GestureManagerRuntimeBridge.ReadStatus().prefabAssetPath;
            if (string.IsNullOrEmpty(path)) Assert.Ignore("Requires the Gesture Manager package.");
            yield return new EnterPlayMode();
            root = new GameObject(Avatar);
            root.AddComponent<Animator>();
            var marker = GameObject.CreatePrimitive(PrimitiveType.Cube);
            marker.name = "Marker";
            marker.transform.SetParent(root.transform, false);
            marker.transform.localPosition = Vector3.up * .7f;
            marker.transform.localScale = Vector3.one * .35f;
            var descriptor = root.AddComponent<VRCAvatarDescriptor>();
            var controller = new AnimatorController();
            controller.AddLayer("Motion");
            controller.AddParameter("Mode", AnimatorControllerParameterType.Int);
            var machine = controller.layers[0].stateMachine;
            var idle = machine.AddState("Idle");
            var moving = machine.AddState("Moving");
            var clip = new AnimationClip();
            AnimationUtility.SetEditorCurve(clip, EditorCurveBinding.FloatCurve("Marker", typeof(Transform), "m_LocalPosition.x"),
                AnimationCurve.Linear(0f, 0f, .5f, .2f));
            moving.motion = clip;
            machine.defaultState = idle;
            var transition = idle.AddTransition(moving);
            transition.hasExitTime = false;
            transition.duration = 0f;
            transition.AddCondition(AnimatorConditionMode.Equals, 3, "Mode");
            descriptor.baseAnimationLayers = new[] { new VRCAvatarDescriptor.CustomAnimLayer {
                type = VRCAvatarDescriptor.AnimLayerType.FX, animatorController = controller } };
            descriptor.specialAnimationLayers = Array.Empty<VRCAvatarDescriptor.CustomAnimLayer>();
            descriptor.expressionParameters = ScriptableObject.CreateInstance<VRCExpressionParameters>();
            descriptor.expressionParameters.parameters = new[] {
                new VRCExpressionParameters.Parameter { name = "Mode", valueType = VRCExpressionParameters.ValueType.Int, defaultValue = 2 },
                new VRCExpressionParameters.Parameter { name = "Page", valueType = VRCExpressionParameters.ValueType.Int, defaultValue = 2 }
            };
            descriptor.expressionsMenu = ScriptableObject.CreateInstance<VRCExpressionsMenu>();
            sub = ScriptableObject.CreateInstance<VRCExpressionsMenu>();
            sub.controls = new List<Control> {
                new Control { name = "Tap", type = Control.ControlType.Button, value = 5,
                    parameter = new Control.Parameter { name = "Mode" } },
                new Control { name = "Toggle", type = Control.ControlType.Toggle, value = 3,
                    parameter = new Control.Parameter { name = "Mode" } }
            };
            descriptor.expressionsMenu.controls = new List<Control> {
                new Control { name = "Sub", type = Control.ControlType.SubMenu, subMenu = sub,
                    parameter = new Control.Parameter { name = "Page" }, value = 4 }
            };
            manager = Object.Instantiate(AssetDatabase.LoadAssetAtPath<GameObject>(path));
            Assert.IsTrue(GestureManagerRuntimeBridge.TryConnect(manager.name, Avatar, out _, out var error), error);
            yield return null;
        }

        [UnityTearDown]
        public IEnumerator Disconnect()
        {
            if (manager) Object.DestroyImmediate(manager);
            if (root) Object.DestroyImmediate(root);
            if (EditorApplication.isPlaying) yield return new ExitPlayMode();
        }

        private RuntimeObservation.Job PrepareObservation(JObject args)
        {
            // The fixture never publishes a capture to the app. Bind the real GM graph and route
            // artifact output into this test project's Library before the job starts.
            const BindingFlags flags = BindingFlags.Static | BindingFlags.NonPublic;
            var identity = typeof(RuntimeObservation).GetMethod("CoreIdentity", flags).Invoke(null, null);
            var animator = root.GetComponent<Animator>();
            GestureManagerRuntimeBridge.ReadBindings(Avatar, new GestureManagerRuntimeBridge.BindingFacts(), out var matches);
            var id = Guid.NewGuid().ToString("N");
            args["jobId"] = id;
            args["outputDirectory"] = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                "VRCForge/agentic-app/artifacts/dashboard/latest/runtime-observations", id);
            var job = (RuntimeObservation.Job)typeof(RuntimeObservation).GetMethod("PrepareJob", flags).Invoke(null,
                new object[] { args, matches.Single(), root, animator, RuntimeObservation.Controllers(animator),
                    new List<RuntimeObservation.RendererProbe>(), new RuntimeObservation.BatchStop(), identity });
            job.Output = Path.GetFullPath(Path.Combine("Library", "VRCForge", "captures", id));
            return job;
        }

        [UnityTest]
        public IEnumerator ContinuousMovementAndStopPreserveTheActualStartValues()
        {
            var owned = !VRCForgeMcpCoreServer.IsReady;
            if (owned) McpBridgeBootstrap.StartBridgeNow();
            RuntimeObservation.Job job = null;
            try
            {
                var args = JObject.Parse(@"{
                    'parameterName':'Mode','value':3,'durationSeconds':3,'width':160,'height':180,
                    'cameraPosition':{'x':0,'y':0.7,'z':3},'targetPosition':{'x':0,'y':0.7,'z':0},
                    'upVector':{'x':0,'y':1,'z':0},'fieldOfView':28,'stateBatch':{},
                    'parameterSteps':[
                        {'parameterName':'VelocityZ','timeSeconds':0.15,'value':1.5},
                        {'parameterName':'Mode','timeSeconds':0.3,'value':1},
                        {'parameterName':'Upright','timeSeconds':0.45,'value':0.5},
                        {'parameterName':'VelocityZ','timeSeconds':0.6,'value':0}
                    ]}");
                var set = (VRCForgeToolResult)GestureManagerRuntimeParameterTool.HandleCommand(
                    new JObject { ["avatarPath"] = Avatar, ["parameterName"] = "Mode", ["value"] = 2 });
                Assert.IsTrue(set.IsSuccessful, set.Message);
                job = PrepareObservation(args);
                job.Begin();
                while (!job.Done) yield return null;
                var result = job.Result();
                Assert.AreEqual("completed", (string)result["status"], job.Error);
                Assert.AreEqual(5, (int)result["sampledFrameCount"]);
                var combined = result["frames"][3];
                Assert.AreEqual(1f, (float)combined["parameters"].Single(p => (string)p["parameterName"] == "Mode")["actual"]);
                Assert.AreEqual(1.5f, (float)combined["parameters"].Single(p => (string)p["parameterName"] == "VelocityZ")["actual"]);
                Assert.IsNotNull(combined["avatarRoot"]);
                Assert.IsTrue(JToken.DeepEquals(result["frames"][0]["avatarRoot"], combined["avatarRoot"]));
                Assert.IsTrue(result["restoration"].All(p => (bool)p["restored"]));
                Assert.AreEqual(2f, (float)result["restoration"].Single(p => (string)p["parameterName"] == "Mode")["actualValue"]);
                job = PrepareObservation(args);
                job.Begin();
                while (!job.Done && job.NextStep < 1) yield return null;
                job.Batch.Stop.Request();
                while (!job.Done) yield return null;
                var stopped = job.Result();
                Assert.AreEqual("cancelled_by_user", job.Error);
                Assert.AreEqual(2, stopped["restoration"].Count());
                Assert.IsTrue(stopped["restoration"].All(p => (bool)p["restored"]));
                Assert.AreEqual(result["avatarInstanceId"], stopped["avatarInstanceId"]);
                Assert.AreEqual(result["coreIdentity"], stopped["coreIdentity"]);
                job = PrepareObservation(args);
                job.Begin();
                while (!job.Done && job.NextStep < 1) yield return null;
                Object.DestroyImmediate(manager);
                while (!job.Done) yield return null;
                var interrupted = job.Result();
                Assert.AreEqual("partial", (string)interrupted["status"]);
                Assert.AreEqual(2, interrupted["restoration"].Count());
                Assert.IsTrue(interrupted["restoration"].All(p => !(bool)p["restored"]));
            }
            finally
            {
                if (job != null && !job.Done) job.Finish("fixture_exit");
                if (owned) VRCForgeMcpCoreServer.Stop();
            }
        }

        private static VRCForgeToolResult Click(string name) =>
            (VRCForgeToolResult)GestureManagerRuntimeParameterTool.HandleCommand(new JObject {
                ["avatarPath"] = Avatar, ["menuPath"] = new JArray("Sub", name) });

        [UnityTest]
        public IEnumerator OperatesNestedControlsAndReadsBothButtonEdges()
        {
            var page = (VRCForgeToolResult)GestureManagerRuntimeParameterTool.HandleCommand(
                new JObject { ["avatarPath"] = Avatar, ["parameterName"] = "Page", ["value"] = 2 });
            Assert.IsTrue(page.IsSuccessful, page.Message);
            var result = Click("Toggle");
            Assert.IsTrue(result.IsSuccessful, result.Message);
            var toggle = JObject.FromObject(result.Payload);
            Assert.AreEqual("Toggle", (string)toggle["controlType"]);
            Assert.AreEqual(3f, (float)toggle["afterValue"]);
            GestureManagerRuntimeBridge.ReadBindings(Avatar, new GestureManagerRuntimeBridge.BindingFacts(), out var bindings);
            Assert.IsTrue(GestureManagerRuntimeBridge.TryReadParameter(bindings.Single(), "Page", out _, out var restored, out _));
            Assert.AreEqual(2f, restored);
            yield return null;
            yield return null;
            Assert.IsTrue(RuntimeObservation.Controllers(root.GetComponent<Animator>())
                .Any(c => c.GetCurrentAnimatorStateInfo(0).IsName("Moving")));
            Assert.AreEqual(0f, (float)JObject.FromObject(Click("Toggle").Payload)["afterValue"]);
            var tap = JObject.FromObject(Click("Tap").Payload);
            Assert.AreEqual(5f, (float)tap["pressedValue"]);
            Assert.AreEqual(0f, (float)tap["afterValue"]);
            sub.controls.Add(sub.controls[0]);
            var ambiguous = Click("Tap");
            Assert.IsFalse(ambiguous.IsSuccessful);
            Assert.IsFalse((bool)JObject.FromObject(ambiguous.Payload)["mutationStarted"]);
        }
    }
}
