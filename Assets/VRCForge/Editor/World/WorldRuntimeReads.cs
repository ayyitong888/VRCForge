using System;
using System.Linq;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEngine;
using UnityEngine.SceneManagement;
using VRC.SDK3.ClientSim;
using VRC.SDKBase;
using VRC.Udon;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    [VRCForgeCommand(toolId: "vrc_get_clientsim_state", Access = VRCForgeCommandAccess.ReadOnly,
        Summary = "When to use: inspect ClientSim readiness. When NOT to use: never infer remote joins from local Play.",
        Category = "diagnostics")]
    public static class WorldClientSimState
    {
        public static object HandleCommand(JObject args)
        {
            var playing = EditorApplication.isPlaying;
            var enabled = ClientSimSettings.Instance.enableClientSim;
            var running = playing && ClientSimMain.HasInstance();
            var player = running ? Networking.LocalPlayer : null;
            var valid = player != null && player.IsValid();
            var initialized = running && Networking.IsNetworkSettled;
            var state = new JObject
            {
                ["installed"] = true, ["enabled"] = enabled, ["playing"] = playing,
                ["instancePresent"] = running, ["initialized"] = initialized,
                ["localPlayerReady"] = valid, ["ready"] = initialized && valid,
                ["scenePath"] = SceneManager.GetActiveScene().path,
                ["observedAt"] = DateTime.UtcNow.ToString("o"), ["source"] = "ClientSim",
                ["reason"] = !enabled ? "ClientSim disabled" : !playing ? "Not playing" :
                    !running ? "ClientSim instance absent" : !initialized ? "Network not settled" :
                    !valid ? "Local player unavailable" : ""
            };
            if (valid) state["localPlayerId"] = player.playerId;
            return VRCForgeToolResult.Completed("Local ClientSim observation.", state);
        }
    }

    [VRCForgeCommand(toolId: "vrc_get_world_runtime_state", Access = VRCForgeCommandAccess.ReadOnly,
        Summary = "When to use: read local light and Udon fields. When NOT to use: never infer remote state from this editor.",
        Category = "diagnostics")]
    public static class WorldRuntimeState
    {
        public sealed class Parameters
        {
            [VRCForgeInput("Exact active scene path.", IsRequired = true)] public string scenePath { get; set; }
            [VRCForgeInput("Exact root/child path.", IsRequired = true)] public string objectPath { get; set; }
            [VRCForgeInput("Named Udon variables.", IsRequired = false)] public string[] fields { get; set; }
        }

        public static object HandleCommand(JObject args)
        {
            var p = args.ToObject<Parameters>();
            var scene = SceneManager.GetActiveScene();
            if (!EditorApplication.isPlaying || string.IsNullOrEmpty(scene.path) || scene.path != p.scenePath)
                return VRCForgeToolResult.Failed("Requested saved scene is not active in Play.");
            return VRCForgeToolResult.Completed("World Play observation.", Observe(scene, p));
        }

        internal static JObject Observe(Scene scene, Parameters p)
        {
            var target = DiagnosticViews.Resolve(scene, p.objectPath);
            var lights = new JArray();
            foreach (var light in target.GetComponents<Light>())
                lights.Add(new JObject
                {
                    ["instanceId"] = light.GetInstanceID(), ["enabled"] = light.enabled,
                    ["activeAndEnabled"] = light.isActiveAndEnabled, ["intensity"] = light.intensity,
                    ["color"] = "#" + ColorUtility.ToHtmlStringRGBA(light.color), ["range"] = light.range
                });
            var behaviours = new JArray();
            var requested = p.fields ?? Array.Empty<string>();
            foreach (var behaviour in target.GetComponents<UdonBehaviour>())
            {
                var fields = new JObject();
                foreach (var name in requested)
                    fields[name] = ReadField(behaviour, name);
                behaviours.Add(new JObject
                {
                    ["componentIndex"] = behaviours.Count, ["instanceId"] = behaviour.GetInstanceID(),
                    ["initialized"] = behaviour.IsInitialized,
                    ["activeAndEnabled"] = behaviour.isActiveAndEnabled, ["fields"] = fields
                });
            }
            var t = target.transform;
            var animators = target.GetComponents<Animator>().Select(a => new {
                instanceId=a.GetInstanceID(), a.isInitialized, a.enabled,
                layers=a.isInitialized ? Enumerable.Range(0,a.layerCount).Select(i => {
                    var state=a.GetCurrentAnimatorStateInfo(i);
                    return new { layer=i, state.fullPathHash, state.normalizedTime, transition=a.IsInTransition(i) };
                }).ToArray() : null
            }).ToArray();
            return JObject.FromObject(new
            {
                scenePath = scene.path, p.objectPath, instanceId = target.GetInstanceID(), target.activeSelf, target.activeInHierarchy, animators,
                position=DiagnosticViews.XYZ(t.position), rotation=new[]{t.rotation.x,t.rotation.y,t.rotation.z,t.rotation.w},
                localScale=DiagnosticViews.XYZ(t.localScale),
                observedAt = DateTime.UtcNow.ToString("o"), source = "Unity Play / Light / UdonBehaviour",
                lights, behaviours, truncated = false,
                fieldsVerified = requested.Length == 0 || behaviours.Count > 0 &&
                    behaviours.All(b => requested.All(name => b["fields"][name]["value"] != null &&
                        b["fields"][name].Value<int>("omitted") == 0)),
                unavailableFields = behaviours.Count == 0 ? p.fields : null,
                fieldError = behaviours.Count == 0 && requested.Length > 0 ? "udon_behaviour_unavailable" : null
            });
        }

        private static JObject ReadField(UdonBehaviour behaviour, string name)
        {
            if (!behaviour.IsInitialized) return new JObject { ["unavailable"] = "Udon not initialized" };
            try
            {
                var type = behaviour.GetProgramVariableType(name);
                if (type == null) return new JObject { ["error"] = "udon_field_not_found", ["unavailable"] = "Symbol not found" };
                if (!behaviour.TryGetProgramVariable(name, out object value))
                    return new JObject { ["unavailable"] = "Udon heap value unavailable" };
                var result = new JObject { ["type"] = type.FullName };
                if (value == null) result["value"] = JValue.CreateNull();
                else if (type.IsPrimitive || value is string) result["value"] = JToken.FromObject(value);
                else if (value is Vector3 vector) result["value"] = DiagnosticViews.XYZ(vector);
                else if (value is Quaternion q) result["value"] = new JArray(q.x,q.y,q.z,q.w);
                else if (value is Color c) result["value"] = new JArray(c.r,c.g,c.b,c.a);
                else if (value is UnityEngine.Object obj && obj) result["value"] = new JObject { ["instanceId"]=obj.GetInstanceID(), ["name"]=obj.name };
                else if (value is Array array && type.GetElementType().IsPrimitive)
                {
                    result["value"]=JArray.FromObject(array.Cast<object>().Take(64));
                    result["omitted"]=Math.Max(0,array.Length-64);
                }
                else result["unavailable"] = "Unsupported field type";
                return result;
            }
            catch (Exception error) { return new JObject { ["unavailable"] = error.Message }; }
        }
    }
}
