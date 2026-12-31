using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Security.Cryptography;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using NUnit.Framework;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;
using VRCForge.Core.MCP;
using VRCForge.Editor;

namespace VRCForge.Tests.EditMode
{
    public sealed class UnityTransactionEditModeTests
    {
        static JObject Preview(string steps) => Preview(JArray.Parse(steps));

        static JObject Preview(JArray steps)
        {
            var result = (VRCForgeToolResult)ExecuteTransactionTool.HandleCommand(new JObject
            {
                ["steps"] = steps,
                ["preview"] = true,
            });
            return JObject.FromObject(result.Payload);
        }

        static JObject Execute(JArray steps, JObject preview)
        {
            var result = (VRCForgeToolResult)ExecuteTransactionTool.HandleCommand(new JObject
            {
                ["steps"] = steps, ["preview"] = false, ["scope"] = preview["scope"],
            });
            return JObject.FromObject(result.Payload);
        }

        static JObject ComponentStep(string componentType, string target, string field, JToken value)
        {
            return new JObject
            {
                ["id"] = "custom", ["op"] = "component", ["args"] = new JObject
                {
                    ["target"] = target, ["type"] = componentType,
                    ["values"] = new JObject { [field] = value },
                },
            };
        }

        [TestCase(@"{id:'b',op:'component',args:{target:{'$ref':'a.object'},type:'Light',values:[]}}", "values object")]
        [TestCase(@"{id:'b',op:'component',args:{target:{'$ref':'later.object'},type:'Light'}}", "incompatible output")]
        [TestCase(@"{id:'b',op:'create',args:{name:'Child',parent:{'$ref':'a.object'}}},
                    {id:'p',op:'parent',args:{target:{'$ref':'a.object'},parent:{'$ref':'b.object'}}}", "cycle")]
        public void InvalidDependencyFailsBeforeSceneMutation(string tail, string message)
        {
            var result = Preview("[{id:'a',op:'create',args:{name:'Empty'}}," + tail + "]");
            Assert.IsFalse((bool)result["mutationStarted"]);
            StringAssert.Contains(message, (string)result["error"]);
        }

        [Test]
        public void EmptyObjectHasNoRendererAndPreviewDoesNotCreateThePlannedMaterial()
        {
            var path = AssetDatabase.GenerateUniqueAssetPath("Assets/TransactionPreview.mat");
            var result = Preview("[{id:'a',op:'create',args:{name:'Empty'}}," +
                "{id:'m',op:'material',args:{shader:'Standard',path:'" + path + "'}}," +
                "{id:'s',op:'slot',args:{target:{'$ref':'a.object'},material:{'$ref':'m.material'}}}]");
            StringAssert.Contains("renderer slot", (string)result["error"]);
            Assert.IsFalse(File.Exists(path) || File.Exists(path + ".meta"));
        }

        [TestCase(0, true)]
        [TestCase((int)(MaterialGlobalIlluminationFlags.BakedEmissive | MaterialGlobalIlluminationFlags.EmissiveIsBlack), true)]
        [TestCase(8, false)]
        public void MaterialPreviewAcceptsOnlyDefinedIlluminationBits(int flags, bool valid)
        {
            var path = AssetDatabase.GenerateUniqueAssetPath("Assets/TransactionFlags.mat");
            var result = Preview("[{id:'m',op:'material',args:{shader:'Standard',path:'" + path +
                "',values:{GlobalIlluminationFlags:" + flags + "}}}]");
            Assert.AreEqual(valid, (bool)result["ok"], result.ToString());
            if (valid) Assert.AreEqual(flags, (int)result["scope"]["diff"][0]["after"]["values"]["GlobalIlluminationFlags"]);
            else StringAssert.Contains("Invalid GlobalIlluminationFlags", (string)result["error"]);
        }

        [Test]
        public void ComponentSerializedValueFailureRollsBackAddAndValidValueReadsBack()
        {
            var path = AssetDatabase.GenerateUniqueAssetPath("Assets/TransactionComponent.unity");
            var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var root = new GameObject("TransactionRoot");
            try
            {
                Assert.IsTrue(EditorSceneManager.SaveScene(scene, path, false));
                var target = GlobalObjectId.GetGlobalObjectIdSlow(root).ToString();
                var componentType = typeof(SceneSerializedLeafTestComponent).FullName;
                var bad = new JArray { ComponentStep(componentType, target, "m_NotAField", 1) };
                var badPreview = Preview(bad);
                Assert.IsTrue((bool)badPreview["ok"], badPreview.ToString());
                Assert.AreEqual(0, root.GetComponents<SceneSerializedLeafTestComponent>().Length);
                var badPayload = Execute(bad, badPreview);
                Assert.IsFalse((bool)badPayload["ok"]);
                Assert.IsFalse((bool)badPreview["scope"]["memory"]["scene"]["dirty"]);
                Assert.AreEqual(!scene.isDirty, (bool)badPayload["rolledBack"], badPayload.ToString());
                Assert.AreEqual(scene.isDirty, (bool)badPayload["checkpointRecoveryRequired"]);
                if (scene.isDirty)
                {
                    StringAssert.Contains("dirty", badPayload["rollbackErrors"].ToString());
                    // Re-open the saved fixture to start the next approved write from a clean scene.
                    EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
                    scene = EditorSceneManager.OpenScene(path);
                    root = scene.GetRootGameObjects()[0];
                    target = GlobalObjectId.GetGlobalObjectIdSlow(root).ToString();
                }
                StringAssert.Contains("m_NotAField", (string)badPayload["error"]);
                Assert.AreEqual(0, root.GetComponents<SceneSerializedLeafTestComponent>().Length);

                var good = new JArray { ComponentStep(componentType, target, "count", 3) };
                var goodPreview = Preview(good);
                Assert.IsTrue((bool)goodPreview["ok"], goodPreview.ToString());
                Assert.AreEqual(0, root.GetComponents<SceneSerializedLeafTestComponent>().Length);
                var goodPayload = Execute(good, goodPreview);
                Assert.IsTrue((bool)goodPayload["ok"], goodPayload.ToString());
                Assert.AreEqual(3, root.GetComponent<SceneSerializedLeafTestComponent>().count);
                var field = (JObject)((JArray)goodPayload["fieldObservations"])[0];
                Assert.AreEqual(target, (string)field["objectId"]);
                Assert.AreEqual("component", (string)field["operation"]);
            }
            finally
            {
                EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
                AssetDatabase.DeleteAsset(path);
            }
        }

        [TestCase(true)]
        [TestCase(false)]
        public void BatchedPrefabSavesDeclareAndVerifyFinalState(bool interleaved)
        {
            var scenePath = AssetDatabase.GenerateUniqueAssetPath("Assets/TransactionTiming.unity");
            var before = AssetDatabase.GenerateUniqueAssetPath("Assets/Before.prefab");
            var after = AssetDatabase.GenerateUniqueAssetPath("Assets/After.prefab");
            var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            try
            {
                Assert.IsTrue(EditorSceneManager.SaveScene(scene, scenePath));
                var make = JObject.Parse("{id:'mk',op:'create',args:{name:'Root'}}");
                var toggle = JObject.Parse("{id:'toggle',op:'active',args:{target:{'$ref':'mk.object'},active:false}}");
                JObject Save(string id, string path) => JObject.Parse("{id:'" + id +
                    "',op:'prefab',args:{target:{'$ref':'mk.object'},path:'" + path + "'}}");
                var first = Save("before", before);
                var steps = new JArray(make, interleaved ? first : toggle, interleaved ? toggle : first, Save("after", after));
                var preview = Preview(steps);
                Assert.IsTrue((bool)preview["ok"], preview.ToString());
                StringAssert.Contains("final state", (string)preview["scope"]["prefabSaveTiming"]);
                var result = Execute(steps, preview);
                Assert.IsTrue((bool)result["ok"], result.ToString());
                Assert.AreEqual(preview["scope"]["prefabSaveTiming"], result["prefabSaveTiming"]);
                CollectionAssert.AreEqual(steps.Select(s => (string)s["id"]), result["verifiedSteps"].Values<string>());
                foreach (var path in new[] { before, after })
                {
                    var root = PrefabUtility.LoadPrefabContents(path);
                    try
                    {
                        Assert.IsFalse(root.activeSelf);
                        Assert.AreEqual(root.activeSelf, (bool)result["prefabActiveSelf"][path]);
                    }
                    finally { PrefabUtility.UnloadPrefabContents(root); }
                }
            }
            finally
            {
                EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
                foreach (var path in new[] { before, after, scenePath }) AssetDatabase.DeleteAsset(path);
            }
        }

        [Test]
        public void UnprojectedStructHasTypeMarkerAndSerializedChildrenStillInvalidateApproval()
        {
            var scenePath = AssetDatabase.GenerateUniqueAssetPath("Assets/TransactionStructs.unity");
            var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var owner = new GameObject("Owner");
            var values = owner.AddComponent<SceneSerializedLeafTestComponent>();
            try
            {
                Assert.IsTrue(EditorSceneManager.SaveScene(scene, scenePath));
                var write = typeof(UnityEditPlan).GetMethod("WriteStructure", BindingFlags.NonPublic | BindingFlags.Static);
                foreach (object example in new object[] { values.matrix, values.shape })
                {
                    using var buffer = new MemoryStream();
                    using var writer = new BinaryWriter(buffer);
                    write.Invoke(null, new[] { (object)writer, example });
                    buffer.Position = 0;
                    using var reader = new BinaryReader(buffer);
                    Assert.AreEqual("unprojected:" + example.GetType().FullName, reader.ReadString());
                }
                var target = GlobalObjectId.GetGlobalObjectIdSlow(owner).ToString();
                var steps = JArray.Parse("[{id:'edit',op:'active',args:{active:false,target:'" + target + "'}}]");
                var preview = Preview(steps);
                Assert.IsTrue((bool)preview["ok"], preview.ToString());
                values.matrix.m01 = 0.5f;
                Assert.IsFalse((bool)Execute(steps, preview)["mutationStarted"]);
                values.matrix.m01 = 0;
                values.shape.radius++;
                Assert.IsFalse((bool)Execute(steps, preview)["mutationStarted"]);
                values.shape.radius--;
                var bad = new JArray { ComponentStep("Light", target, "m_NotAField", 1) };
                var failure = Execute(bad, Preview(bad));
                Assert.IsTrue((bool)failure["rolledBack"], failure.ToString());
                Assert.IsFalse(scene.isDirty);
                Assert.IsNull(owner.GetComponent<Light>());
                var applied = Execute(steps, preview);
                Assert.IsTrue((bool)applied["ok"], applied.ToString());
                Assert.IsFalse(owner.activeSelf);
            }
            finally
            {
                EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
                AssetDatabase.DeleteAsset(scenePath);
            }
        }

        [Test]
        public void FailedCreateCannotClaimAnExternalAssetOrItsMeta()
        {
            var path = AssetDatabase.GenerateUniqueAssetPath("Assets/TransactionForeign.mat");
            var steps = JArray.Parse("[{id:'m',op:'material',args:{shader:'Standard',path:'" + path + "'}}]");
            var args = new JObject { ["steps"] = steps, ["preview"] = false, ["scope"] = Preview(steps)["scope"] };
            var plan = new UnityEditPlan(args);
            var writes = (List<(string, string, Action)>)typeof(UnityEditPlan)
                .GetField("create", BindingFlags.Instance | BindingFlags.NonPublic).GetValue(plan);
            Material foreign = null;
            writes.Add(("m", path, () =>
            {
                foreign = new Material(Shader.Find("Standard"));
                AssetDatabase.CreateAsset(foreign, path);
                throw new IOException("Injected create failure");
            }));
            try
            {
                var error = Assert.Throws<IOException>(() => plan.Run(args));
                var result = plan.Failure(error);
                Assert.AreSame(foreign, AssetDatabase.LoadMainAssetAtPath(path));
                Assert.IsTrue(File.Exists(path + ".meta"));
                Assert.IsEmpty((JArray)result["createdAssetPaths"]);
                Assert.IsFalse((bool)result["rolledBack"]);
                Assert.IsTrue((bool)result["checkpointRecoveryRequired"]);
                StringAssert.Contains(path, result["rollbackErrors"].ToString());
            }
            finally
            {
                if (foreign && AssetDatabase.GetAssetPath(foreign) == path) AssetDatabase.DeleteAsset(path);
            }
        }

        [Test]
        public void SceneReferenceDriftInvalidatesApprovalWithoutSaving()
        {
            var path = AssetDatabase.GenerateUniqueAssetPath("Assets/TransactionReference.unity");
            var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var go = new GameObject("Owner");
            var first = new GameObject("Target");
            var second = new GameObject("Target");
            var renderer = go.AddComponent<MeshRenderer>();
            renderer.probeAnchor = first.transform;
            try
            {
                Assert.IsTrue(EditorSceneManager.SaveScene(scene, path));
                var steps = JArray.Parse("[{id:'go',op:'active',args:{active:false,target:'" +
                    GlobalObjectId.GetGlobalObjectIdSlow(go) + "'}}]");
                var preview = Preview(steps);
                Assert.IsTrue((bool)preview["ok"], preview.ToString());
                var original = File.ReadAllBytes(path);
                renderer.probeAnchor = second.transform;
                var outcome = Execute(steps, preview);
                Assert.IsFalse((bool)outcome["ok"]);
                Assert.IsFalse((bool)outcome["mutationStarted"]);
                Assert.IsTrue(go.activeSelf);
                Assert.AreSame(second.transform, renderer.probeAnchor);
                CollectionAssert.AreEqual(original, File.ReadAllBytes(path));
            }
            finally
            {
                EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
                AssetDatabase.DeleteAsset(path);
            }
        }

        [Test]
        public void MissingScriptKeepsItsOwnerAndSlotInTheApprovedScene()
        {
            var path = AssetDatabase.GenerateUniqueAssetPath("Assets/TransactionMissing.unity");
            var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var target = new GameObject("Target");
            var observer = new GameObject("Observer");
            var light = observer.AddComponent<Light>();
            try
            {
                Assert.IsTrue(EditorSceneManager.SaveScene(scene, path));
                var steps = JArray.Parse("[{id:'edit',op:'active',args:{active:false,target:'" +
                    GlobalObjectId.GetGlobalObjectIdSlow(target) + "'}}]");
                var owner = GlobalObjectId.GetGlobalObjectIdSlow(observer).targetObjectId;
                var lightId = GlobalObjectId.GetGlobalObjectIdSlow(light).targetObjectId;
                var original = File.ReadAllText(path).Replace("\r\n", "\n");
                var lightSlot = "  - component: {fileID: " + lightId + "}\n";
                StringAssert.Contains(lightSlot, original);
                // Add a serialized MonoBehaviour whose script is absent, as in a project missing a package.
                long missingId = DateTime.UtcNow.Ticks;
                var missingSlot = "  - component: {fileID: " + missingId + "}\n";
                var script = "--- !u!114 &" + missingId + "\nMonoBehaviour:\n  m_ObjectHideFlags: 0\n" +
                    "  m_GameObject: {fileID: " + owner + "}\n  m_Enabled: 1\n" +
                    "  m_Script: {fileID: 11500000, guid: " + Guid.NewGuid().ToString("N") + ", type: 3}\n";
                var sceneRoots = original.IndexOf("--- !u!1660057539", StringComparison.Ordinal);
                var withScript = original.Insert(sceneRoots < 0 ? original.Length : sceneRoots, script);
                JObject Read(string yaml, int slot)
                {
                    EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
                    File.WriteAllText(path, yaml);
                    AssetDatabase.ImportAsset(path, ImportAssetOptions.ForceSynchronousImport | ImportAssetOptions.ForceUpdate);
                    EditorSceneManager.OpenScene(path);
                    var go = GameObject.Find("Observer");
                    Assert.AreEqual(slot < 0 ? 0 : 1, GameObjectUtility.GetMonoBehavioursWithMissingScriptCount(go));
                    if (slot >= 0) Assert.IsTrue(go.GetComponents<Component>()[slot] == null);
                    var preview = Preview(steps);
                    Assert.IsTrue((bool)preview["ok"], preview.ToString());
                    return preview;
                }
                var added = Read(withScript.Replace(lightSlot, lightSlot + missingSlot), 2);
                var moved = Read(withScript.Replace(lightSlot, missingSlot + lightSlot), 1);
                var removed = Read(original, -1);
                string DigestOf(JObject value) => (string)value["scope"]["memory"]["scene"]["digest"];
                Assert.AreNotEqual(DigestOf(added), DigestOf(moved));
                Assert.AreNotEqual(DigestOf(removed), DigestOf(added));
                Assert.AreNotEqual(DigestOf(removed), DigestOf(moved));
                removed["scope"]["memory"]["scene"]["digest"] = DigestOf(moved);
                var refusal = Execute(steps, removed);
                Assert.IsFalse((bool)refusal["mutationStarted"], refusal.ToString());
                Assert.IsTrue(GameObject.Find("Target").activeSelf);
            }
            finally
            {
                EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
                AssetDatabase.DeleteAsset(path);
            }
        }

        [Test]
        public void EphemeralObserversAreExcludedButCannotBecomeTransactionTargets()
        {
            var path = AssetDatabase.GenerateUniqueAssetPath("Assets/TransactionObservers.unity");
            var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var target = new GameObject("Target");
            var observer = new GameObject("Observer");
            var child = new GameObject("Child");
            child.transform.SetParent(observer.transform);
            var light = target.AddComponent<Light>();
            try
            {
                Assert.IsTrue(EditorSceneManager.SaveScene(scene, path));
                var childId = GlobalObjectId.GetGlobalObjectIdSlow(child).ToString();
                var plan = new UnityEditPlan(new JObject());
                Assert.AreSame(child, plan.Resolve(childId, typeof(GameObject), out _)());
                light.hideFlags = HideFlags.DontSaveInEditor;
                observer.hideFlags = HideFlags.DontSave;
                Assert.Throws<InvalidOperationException>(() => plan.Resolve(childId, typeof(GameObject), out _));
                const BindingFlags flags = BindingFlags.NonPublic | BindingFlags.Instance;
                typeof(UnityEditPlan).GetField("sceneChanged", flags).SetValue(plan, true);
                var capture = typeof(UnityEditPlan).GetMethod("CaptureMemory", flags);
                string DigestOfScene() => (string)((JObject)capture.Invoke(plan, null))["scene"]["digest"];
                var before = DigestOfScene();
                light.intensity += 1;
                child.transform.localScale = Vector3.one * 2;
                Assert.AreEqual(before, DigestOfScene());
                light.hideFlags = HideFlags.DontSaveInBuild;
                var authored = DigestOfScene();
                light.intensity += 1;
                Assert.AreNotEqual(authored, DigestOfScene());
            }
            finally
            {
                EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
                AssetDatabase.DeleteAsset(path);
            }
        }


        [Test]
        public void ReloadKeepsPersistentSceneValuesAndReferencesWhileLiveIdsChange()
        {
            var path = AssetDatabase.GenerateUniqueAssetPath("Assets/TransactionReload.unity");
            var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var owner = GameObject.CreatePrimitive(PrimitiveType.Cube);
            var anchor = new GameObject("Anchor");
            owner.transform.SetAsFirstSibling();
            owner.transform.localRotation = new Quaternion(0, 0, 1, 0);
            owner.GetComponent<MeshRenderer>().probeAnchor = anchor.transform;
            var sound = owner.AddComponent<AudioSource>();
            sound.SetCustomCurve(AudioSourceCurveType.CustomRolloff, AnimationCurve.Linear(0, 1, 1, 0));
            try
            {
                Assert.IsTrue(EditorSceneManager.SaveScene(scene, path));
                var steps = JArray.Parse("[{id:'edit',op:'active',args:{active:false,target:'" +
                    GlobalObjectId.GetGlobalObjectIdSlow(owner) + "'}}]");
                var before = Preview(steps);
                Assert.IsTrue((bool)before["ok"], before.ToString());
                var sceneState = before["scope"]["memory"]["scene"];
                var raw = Convert.FromBase64String((string)sceneState["transformState"]);
                using (var reader = new BinaryReader(new MemoryStream(raw)))
                {
                    Assert.IsFalse(reader.ReadBoolean(), "A clean scene has no unsaved transform edit.");
                    Assert.AreEqual(owner.transform.localRotation, new Quaternion(
                        reader.ReadSingle(), reader.ReadSingle(), reader.ReadSingle(), reader.ReadSingle()));
                }
                // A one-bit difference in the approved local rotation must stop the first write.
                var stale = (JObject)before.DeepClone();
                raw[1] ^= 1;
                stale["scope"]["memory"]["scene"]["transformState"] = Convert.ToBase64String(raw);
                var changed = Execute(steps, stale);
                Assert.IsFalse((bool)changed["mutationStarted"], changed.ToString());
                Assert.IsFalse((bool)changed["ok"], changed.ToString());
                Assert.IsTrue(owner.activeSelf);
                EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
                EditorSceneManager.OpenScene(path);
                var after = Preview(steps);
                Assert.IsTrue((bool)after["ok"], after.ToString());
                var first = before["scope"]["memory"];
                var second = after["scope"]["memory"];
                Assert.IsNotEmpty((string)first["scene"]["digest"]);
                Assert.IsNotEmpty((string)first["packages"]);
                Assert.AreNotEqual((string)first["live"], (string)second["live"]);
                Assert.AreEqual((string)first["scene"]["digest"], (string)second["scene"]["digest"]);
                Assert.AreEqual((string)first["packages"], (string)second["packages"]);
                var rejected = Execute(steps, before);
                Assert.IsFalse((bool)rejected["mutationStarted"], rejected.ToString());
                Assert.IsFalse((bool)rejected["ok"], rejected.ToString());
            }
            finally
            {
                EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
                AssetDatabase.DeleteAsset(path);
            }
        }

        [Test]
        public void ExistingClipPreviewBindsBoundsAndDoesNotSaveCurves()
        {
            var scenePath = AssetDatabase.GenerateUniqueAssetPath("Assets/TransactionClip.unity");
            var clipPath = AssetDatabase.GenerateUniqueAssetPath("Assets/TransactionBounds.anim");
            var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var root = new GameObject("Root");
            new GameObject("Child").transform.SetParent(root.transform);
            var clip = new AnimationClip();
            try
            {
                Assert.IsTrue(EditorSceneManager.SaveScene(scene, scenePath));
                AssetDatabase.CreateAsset(clip, clipPath);
                var steps = JArray.Parse("[{id:'animate',op:'curve',args:{root:'" +
                    GlobalObjectId.GetGlobalObjectIdSlow(root) + "',path:'" + clipPath +
                    "',curves:[{path:'Child',type:'GameObject',property:'m_IsActive',keys:[{time:0,value:1}]}]}}]");
                var first = Preview(steps);
                Assert.IsTrue((bool)first["ok"], first.ToString());
                clip.localBounds = new Bounds(Vector3.one, new Vector3(2, 3, 4));
                EditorUtility.SetDirty(clip);
                AssetDatabase.SaveAssetIfDirty(clip);
                var second = Preview(steps);
                Assert.IsTrue((bool)second["ok"], second.ToString());
                Assert.AreNotEqual((string)first["scope"]["memory"]["assets"][clipPath],
                    (string)second["scope"]["memory"]["assets"][clipPath]);
                Assert.IsEmpty(AnimationUtility.GetCurveBindings(clip));
            }
            finally
            {
                EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
                if (clip && AssetDatabase.GetAssetPath(clip) == clipPath) AssetDatabase.DeleteAsset(clipPath);
                AssetDatabase.DeleteAsset(scenePath);
            }
        }

        [Test]
        public void DeferredStopPreservesLaterUndoGroup()
        {
            var path = AssetDatabase.GenerateUniqueAssetPath("Assets/TransactionDeferred.mat");
            var steps = JArray.Parse("[{id:'m',op:'material',args:{shader:'Standard',path:'" + path + "'}}]");
            var args = new JObject { ["steps"] = steps, ["preview"] = false, ["scope"] = Preview(steps)["scope"] };
            var stop = new RuntimeObservation.BatchStop();
            args.AddAnnotation(stop);
            var plan = new UnityEditPlan(args) { AwaitBacking = true };
            var external = new GameObject("Before");
            try
            {
                Assert.IsNull(plan.Run(args));
                Undo.IncrementCurrentGroup();
                Undo.RegisterCompleteObjectUndo(external, "Independent edit");
                external.name = "After";
                stop.Request();
                var result = JObject.FromObject(((VRCForgeToolResult)plan.FinishBacking()).Payload);
                Assert.AreEqual("After", external.name);
                Assert.IsTrue((bool)result["cancelled"]);
                Assert.IsFalse((bool)result["rolledBack"]);
                Assert.IsTrue((bool)result["checkpointRecoveryRequired"]);
                Assert.IsFalse(File.Exists(path) || File.Exists(path + ".meta"));
            }
            finally { UnityEngine.Object.DestroyImmediate(external); }
        }

        [Test]
        public void MaterialPreviewUsesDeclaredShaderScalarTypes()
        {
            var path = AssetDatabase.GenerateUniqueAssetPath("Assets/TransactionScalars.mat");
            var material = new Material(Shader.Find("Standard"));
            AssetDatabase.CreateAsset(material, path);
            try
            {
                string floatName = null, rangeName = null, intName = null;
                for (var index = 0; index < material.shader.GetPropertyCount(); index++)
                {
                    switch (material.shader.GetPropertyType(index))
                    {
                        case UnityEngine.Rendering.ShaderPropertyType.Float: floatName ??= material.shader.GetPropertyName(index); break;
                        case UnityEngine.Rendering.ShaderPropertyType.Range: rangeName ??= material.shader.GetPropertyName(index); break;
                        case UnityEngine.Rendering.ShaderPropertyType.Int: intName ??= material.shader.GetPropertyName(index); break;
                    }
                }
                var values = new JObject();
                if (floatName != null) values["Float"] = new JObject { [floatName] = material.GetFloat(floatName) + 0.25f };
                if (rangeName != null)
                {
                    var limits = material.shader.GetPropertyRangeLimits(material.shader.FindPropertyIndex(rangeName));
                    values["Range"] = new JObject { [rangeName] = (limits.x + limits.y) * 0.5f };
                }
                if (intName != null) values["Int"] = new JObject { [intName] = material.GetInteger(intName) + 1 };
                Assert.Greater(values.Count, 0, "The fixture shader must expose a numeric property.");

                var steps = new JArray
                {
                    new JObject
                    {
                        ["id"] = "scalars", ["op"] = "surface", ["args"] = new JObject
                        {
                            ["path"] = path, ["values"] = values,
                        },
                    },
                };
                var preview = Preview(steps);
                Assert.IsTrue((bool)preview["ok"], preview.ToString());
                var payload = Execute(steps, preview);
                Assert.IsTrue((bool)payload["ok"], payload.ToString());
                if (floatName != null) Assert.AreEqual((float)values["Float"][floatName], material.GetFloat(floatName));
                if (rangeName != null) Assert.AreEqual((float)values["Range"][rangeName], material.GetFloat(rangeName));
                if (intName != null) Assert.AreEqual((int)values["Int"][intName], material.GetInteger(intName));
            }
            finally
            {
                AssetDatabase.DeleteAsset(path);
            }
        }

        [Test]
        public void ApprovedMaterialColorSurvivesJsonAndPersists()
        {
            var path = AssetDatabase.GenerateUniqueAssetPath("Assets/TransactionColor.mat");
            var material = new Material(Shader.Find("Standard")) { color = new Color(.2f, .4f, .8f, 1) };
            AssetDatabase.CreateAsset(material, path);
            try
            {
                var steps = "[{id:'paint',op:'surface',args:{path:'" + path +
                    "',values:{Color:{_Color:[1,0,0,1]}}}}]";
                var preview = Preview(steps);
                var original = File.ReadAllBytes(path);
                var approved = JObject.Parse(preview["scope"].ToString(Formatting.None));
                var result = (VRCForgeToolResult)ExecuteTransactionTool.HandleCommand(new JObject {
                    ["steps"] = JArray.Parse(steps), ["preview"] = false, ["scope"] = approved
                });
                var receipt = JObject.FromObject(result.Payload);
                Assert.IsTrue((bool)receipt["ok"], result.Payload.ToString());
                CollectionAssert.AreEqual(new[] { "paint" }, receipt["verifiedSteps"].Values<string>());
                Assert.IsNotNull(preview["scope"]["memory"]["assets"][path]);
                foreach (var file in new[] { path, path + ".meta" })
                {
                    using var sha = SHA256.Create();
                    var digest = BitConverter.ToString(sha.ComputeHash(File.ReadAllBytes(file))).Replace("-", "").ToLowerInvariant();
                    Assert.AreEqual(digest, (string)receipt["persistedFiles"][file]);
                }
                Assert.AreEqual(Color.red, material.color);
                CollectionAssert.AreNotEqual(original, File.ReadAllBytes(path));
            }
            finally { AssetDatabase.DeleteAsset(path); }
        }
    }
}
