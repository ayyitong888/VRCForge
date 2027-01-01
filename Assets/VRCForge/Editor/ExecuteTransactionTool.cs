using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;
using UnityEngine.SceneManagement;
using VRCForge.Core.MCP;
using Object = UnityEngine.Object;

namespace VRCForge.Editor
{
    [VRCForgeCommand(toolId: "vrc_execute_transaction", Access = VRCForgeCommandAccess.RequiresApproval,
        PreviewMode = VRCForgePreviewMode.Explicit,
        Summary = "when-to-use: preview typed steps or apply the exact approved Unity transaction with a checkpoint. when-NOT-to-use: no arbitrary actions. Negative example: never import packages or run scripts.")]
    public static class ExecuteTransactionTool
    {
        public const string ToolName = "vrc_execute_transaction";
        public class Parameters
        {
            [VRCForgeInput("Ordered id/op/args steps. References use priorId.output. Prefabs save only the transaction final state.", IsRequired = true)] public JArray steps { get; set; }
            [VRCForgeInput("Inspect without mutation.", IsRequired = false, DefaultLiteral = "true")] public bool? preview { get; set; } = true;
            [VRCForgeInput("Approved transaction scope.", IsRequired = false)] public JObject scope { get; set; }
        }

        public static object HandleCommand(JObject args)
        {
            var plan = new UnityEditPlan(args);
            try
            {
                var result = plan.Run(args);
                return result == null ? plan : VRCForgeToolResult.Completed("Unity transaction.", result);
            }
            catch (Exception ex)
            {
                return VRCForgeToolResult.Completed("Unity transaction failed.", plan.Failure(ex));
            }
        }
    }

    internal sealed partial class UnityEditPlan
    {
        internal const string Label = "VRCForge: Unity transaction";
        const string PrefabSaveTiming = "All prefab steps save the final state after all edits. Intermediate snapshots are not supported.";
        internal static Action<UnityEditPlan, string, JObject> WorldStep;
        internal static Func<Component, string, bool> WorldOwned;
        internal readonly Scene Scene = SceneManager.GetActiveScene();
        readonly RuntimeObservation.BatchStop stop;
        readonly List<(string id, Action apply)> actions = new();
        readonly List<Action> checks = new();
        readonly Dictionary<string, (Type type, Func<Object> get)> outputs = new();
        readonly HashSet<string> ids = new();
        readonly HashSet<string> writes = new();
        readonly JArray diff = new();
        readonly JObject result = new() { ["ok"] = false, ["mutationStarted"] = false };
        readonly JObject identities = new();
        string step;
        JObject row;
        bool sceneChanged;
        internal UnityEditPlan(JObject args) { applying = (bool?)args["preview"] == false; stop = args.Annotation<RuntimeObservation.BatchStop>(); }

        internal static void Need(bool ok, string error)
        {
            if (!ok) throw new InvalidOperationException(error);
        }

        internal static void Fields(JObject obj, params string[] allowed)
        {
            Need(obj != null, "Expected an object.");
            foreach (var key in obj.Properties())
                Need(allowed.Contains(key.Name), "Unexpected field: " + key.Name);
        }

        internal static string Text(JObject obj, string key)
        {
            var value = obj[key];
            Need(value?.Type == JTokenType.String && !string.IsNullOrWhiteSpace((string)value), "Missing " + key);
            return (string)value;
        }

        internal static string Id(Object obj) => GlobalObjectId.GetGlobalObjectIdSlow(obj).ToString();
        internal void Output(string key, Type type, Func<Object> get) => outputs.Add(step + "." + key, (type, get));
        internal void Apply(Action action) => actions.Add((step, action));
        internal void Verify(Action check)
        {
            var id = step;
            checks.Add(() => { step = id; check(); });
        }
        internal static JToken WireValue(object value)
        {
            var token = value == null ? JValue.CreateNull() : JToken.FromObject(value);
            // JSON carries numbers as doubles. Preserve the exact single precision
            // value through the approval round trip without a tolerance window.
            if (token is JValue scalar && scalar.Value is float number) return new JValue((double)number);
            if (token is JContainer container)
                foreach (var leaf in container.Descendants().OfType<JValue>())
                    if (leaf.Value is float single) leaf.Value = (double)single;
            return token;
        }
        internal void Before(string key, object value) => row["before"][key] = WireValue(value);
        internal void Unique(string key) => Need(writes.Add(key), "Conflicting writes: " + key);
        internal void Stopped() { if (stop?.Requested == true) throw new OperationCanceledException("Transaction stopped."); }

        internal Func<Object> Resolve(JToken token, Type expected, out Type actual)
        {
            if (token is JObject reference && reference["$ref"] != null)
            {
                Fields(reference, "$ref");
                var key = Text(reference, "$ref");
                Need(outputs.TryGetValue(key, out var output) && expected.IsAssignableFrom(output.type), "Unknown, forward or incompatible output: " + key);
                actual = output.type;
                return output.get;
            }
            if (token is JObject identity) { Fields(identity, "globalObjectId"); token = identity["globalObjectId"]; }
            Need(GlobalObjectId.TryParse((string)token, out var id), "Expected exact GlobalObjectId.");
            var obj = GlobalObjectId.GlobalObjectIdentifierToObjectSlow(id);
            Need(obj && TransactionId(obj) == (string)token && expected.IsInstanceOfType(obj), "Target missing or wrong type: " + token);
            var go = obj is Component component ? component.gameObject : obj as GameObject;
            if (go) Need(go.scene == Scene && !EditorUtility.IsPersistent(go), "Target outside the active scene.");
            else Need(EditorUtility.IsPersistent(obj) && AssetDatabase.Contains(obj), "Expected a project asset.");
            identities[(string)token] = go ? ComponentCrudCore.GetHierarchyPath(go.transform) : AssetDatabase.GetAssetPath(obj);
            actual = obj.GetType();
            return () => obj;
        }

        internal Func<T> Target<T>(JToken token) where T : Object
        {
            var get = Resolve(token, typeof(T), out _);
            return () => (T)get();
        }

        readonly JArray observations = new();
        void FieldReadback(Object owner, string operation, string type, string field, object actual, bool matched)
        {
            var key = EngramFacts.Persistent(owner);
            if (key == null) return;
            var evidence = new JObject { ["objectId"] = key, ["operation"] = operation, ["type"] = type,
                ["property"] = field, ["readback"] = new JObject { [field] = WireValue(actual) } };
            if (matched) observations.Add(evidence);
            else
            {
                result["errorCode"] = "property_mismatch";
                result["fieldObservations"] = new JArray(evidence);
            }
        }

        int startedActions, completedActions;

        internal JObject Failure(Exception ex)
        {
            result["startedStepIds"] = new JArray(actions.Take(startedActions).Select(a => a.id).Distinct());
            result["completedStepIds"] = new JArray(actions.Take(completedActions).Select(a => a.id)
                .Except(actions.Skip(completedActions).Select(a => a.id)));
            result["error"] = ex.GetBaseException().Message;
            result["failedStep"] = step;
            result["cancelled"] = ex is OperationCanceledException;
            return result;
        }

        internal JObject Run(JObject args)
        {
            Need(!EditorApplication.isPlayingOrWillChangePlaymode && !EditorApplication.isCompiling, "Edit mode required.");
            var steps = args["steps"] as JArray;
            Need(steps != null && steps.Count >= 1 && steps.Count <= 32, "Expected 1–32 steps.");
            foreach (var item in steps)
            {
                Stopped();
                var spec = item as JObject;
                Fields(spec, "id", "op", "args");
                step = Text(spec, "id");
                Need(!step.Contains(".") && ids.Add(step), "Invalid or duplicate step id.");
                var op = Text(spec, "op");
                var a = spec["args"] as JObject;
                Need(a != null, "Expected step args.");
                row = new JObject { ["id"] = step, ["op"] = op, ["before"] = new JObject(), ["after"] = a };
                diff.Add(row);
                if (op != "wardrobe" && op != "material" && op != "surface" && op != "curve" && op != "prefab") sceneChanged = true;
                switch (op)
                {
                    case "create": case "instantiate": PlanCreate(a, op == "instantiate"); break;
                    case "component": PlanComponent(a); break;
                    case "properties": PlanProperties(a); break;
                    case "active": case "parent": PlanObject(a, op); break;
                    case "material": case "surface": PlanMaterial(a, op == "material"); break;
                    case "slot": PlanSlot(a); break;
                    case "blend": PlanBlend(a); break;
                    case "curve": PlanCurve(a); break;
                    case "prefab": PlanPrefab(a); break;
                    case "wardrobe":
                        Need(Wardrobe != null, "Avatar module unavailable.");
                        Wardrobe(this, a);
                        break;
                    case "bind": case "variables":
                        Need(WorldStep != null, "World module unavailable.");
                        WorldStep(this, op, a);
                        break;
                    default: throw new InvalidOperationException("Unsupported step: " + op);
                }
            }
            if (sceneChanged)
            {
                Need(!Scene.isDirty && Scene.path.StartsWith("Assets/", StringComparison.Ordinal),
                    "Scene edits require a saved clean active scene. Unsaved edits were left intact.");
                Track(Scene.path, false);
            }
            var scope = Scope();
            if (prefabs.Count != 0)
                scope["prefabSaveTiming"] = PrefabSaveTiming;
            saveCallbacks = sceneChanged && NewSceneSaveAssets.SaveCallbacksMayAffectOtherAssets();
            scope["saveCallbacksMayAffectOtherAssets"] = saveCallbacks;
            memory = CaptureMemory();
            scope["memory"] = memory;
            scope["objects"] = identities;
            scope["diff"] = diff;
            scope["scene"] = Scene.path;
            scope["sceneHandle"] = Scene.handle;
            scope["project"] = Directory.GetCurrentDirectory();
            if ((bool?)args["preview"] ?? true)
                return new JObject { ["ok"] = true, ["preview"] = true, ["scope"] = scope, ["sceneSaved"] = false };
            Need(JToken.DeepEquals(scope, args["scope"]), "Targets, values or asset ownership changed after approval.");
            Begin();
            // A newly attached SDK proxy finalizes its backing on delayCall. Its
            // last serialized state must be in the one approved scene save.
            if (AwaitBacking) return null;
            return Finish();
        }

        internal bool AwaitBacking;
        int group;
        Exception pendingFailure;
        JObject memory;

        void Begin()
        {
            Stopped();
            Undo.IncrementCurrentGroup();
            group = Undo.GetCurrentGroup();
            Undo.SetCurrentGroupName(Label);
            result["mutationStarted"] = true;
            try
            {
                foreach (var action in actions)
                {
                    step = action.id;
                    Stopped();
                    startedActions++;
                    action.apply();
                    completedActions++;
                }
                Undo.FlushUndoRecordObjects();
            }
            catch (Exception error)
            {
                // The scheduler must retain the write owner until SDK delayCall work has drained.
                if (AwaitBacking) { pendingFailure = error; return; }
                Rollback();
                throw;
            }
        }

        internal object FinishBacking()
        {
            try { return VRCForgeToolResult.Completed("Unity transaction.", Finish()); }
            catch (Exception error) { return VRCForgeToolResult.Completed("Unity transaction failed.", Failure(error)); }
        }

        JObject Finish()
        {
            try
            {
                if (pendingFailure != null) throw pendingFailure;
                Stopped();
                Need(Undo.GetCurrentGroup() == group, "Undo group changed before transaction save.");
                foreach (var check in checks) { Stopped(); check(); }
                Persist();
                observations.Clear();
                foreach (var check in checks) { Stopped(); check(); }
                var values = new JObject();
                foreach (var pair in outputs)
                {
                    var obj = pair.Value.get();
                    Need(obj, "Output missing: " + pair.Key);
                    values[pair.Key] = new JObject { ["type"] = obj.GetType().FullName, ["globalObjectId"] = TransactionId(obj) };
                }
                var persisted = PersistedFiles();
                Stopped();
                Need(Undo.GetCurrentGroup() == group, "Undo group changed during transaction save.");
                Undo.CollapseUndoOperations(group);
                result["verifiedSteps"] = new JArray(diff.Select(item => (string)item["id"]));
                result["persistedFiles"] = persisted;
                if (prefabs.Count != 0)
                {
                    result["prefabSaveTiming"] = PrefabSaveTiming;
                    result["prefabActiveSelf"] = prefabActiveSelf;
                }
                result["createdAssetPaths"] = new JArray(createdAssetPaths);
                if (observations.Count > 0) result["fieldObservations"] = observations;
                result["outputs"] = values;
                result["sceneSaved"] = sceneChanged;
                result["stepsCompleted"] = ids.Count;
                result["ok"] = result["verified"] = result["changed"] = true;
                return result;
            }
            catch
            {
                Rollback();
                throw;
            }
        }

        void Rollback()
        {
            var errors = new JArray();
            try
            {
                Need(!editingPending, "Asset editing did not finish. Disk and memory recovery are unconfirmed.");
                Need(Undo.GetCurrentGroup() == group, "Undo group changed. Preserved later edits.");
                Undo.FlushUndoRecordObjects();
                Need(Undo.GetCurrentGroup() == group, "Undo group changed while flushing edits.");
                Undo.RevertAllDownToGroup(group);
                Restore(errors);
            }
            catch (Exception error) { errors.Add(error.Message); }

            result["createdAssetPaths"] = new JArray(createdAssetPaths);
            foreach (var item in transient)
            {
                try
                {
                    if (editingPending || !item || EditorUtility.IsPersistent(item)) continue;
                    Object.DestroyImmediate(item);
                    Need(!item, "Transient object still present.");
                }
                catch (Exception error) { errors.Add("Transient cleanup: " + error.Message); }
            }
            try
            {
                var current = CaptureMemory();
                if (!JToken.DeepEquals(memory["live"], current["live"]))
                    errors.Add("Live object or reference identity changed during transaction.");
                if (!JToken.DeepEquals(memory["packages"], current["packages"]))
                    errors.Add("Package manifests or registered packages changed during transaction.");
                if (!JToken.DeepEquals(memory["scene"], current["scene"]))
                    errors.Add("Scene identity, hierarchy, references, values or dirty state differ from baseline.");
                foreach (var pair in ((JObject)memory["assets"]).Properties())
                    if (!JToken.DeepEquals(pair.Value, current["assets"][pair.Name]))
                        errors.Add("Asset memory, references or dirty state differ: " + pair.Name);
            }
            catch (Exception error) { errors.Add("Memory readback: " + error.Message); }
            result["rollbackErrors"] = errors;
            result["rolledBack"] = errors.Count == 0;
            result["checkpointRecoveryRequired"] = errors.Count != 0;
            result["status"] = errors.Count == 0 ? "rolled_back" : "rollback_failed";
        }
    }
}
