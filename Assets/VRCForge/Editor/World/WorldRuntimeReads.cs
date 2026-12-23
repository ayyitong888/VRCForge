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
            var parts = p.objectPath.Split('/');
            var matches = scene.GetRootGameObjects().Where(go => go.name == parts[0]).Select(go => go.transform);
            foreach (var part in parts.Skip(1))
                matches = matches.SelectMany(t => t.Cast<Transform>()).Where(t => t.name == part);
            var found = matches.ToArray();
            if (found.Length != 1)
                return VRCForgeToolResult.Failed("Expected exactly one scene object.", new { matchCount = found.Length });
            var target = found[0].gameObject;
            var lights = new JArray();
            foreach (var light in target.GetComponents<Light>())
                lights.Add(new JObject
                {
                    ["instanceId"] = light.GetInstanceID(), ["enabled"] = light.enabled,
                    ["activeAndEnabled"] = light.isActiveAndEnabled, ["intensity"] = light.intensity,
                    ["color"] = "#" + ColorUtility.ToHtmlStringRGBA(light.color), ["range"] = light.range
                });
            var behaviours = new JArray();
            foreach (var behaviour in target.GetComponents<UdonBehaviour>())
            {
                var fields = new JObject();
                foreach (var name in p.fields ?? Array.Empty<string>())
                    fields[name] = ReadField(behaviour, name);
                behaviours.Add(new JObject
                {
                    ["instanceId"] = behaviour.GetInstanceID(), ["initialized"] = behaviour.IsInitialized,
                    ["activeAndEnabled"] = behaviour.isActiveAndEnabled, ["fields"] = fields
                });
            }
            return VRCForgeToolResult.Completed("World Play observation.", new
            {
                p.scenePath, p.objectPath, instanceId = target.GetInstanceID(), target.activeInHierarchy,
                observedAt = DateTime.UtcNow.ToString("o"), source = "Unity Play / Light / UdonBehaviour",
                lights, behaviours, truncated = false,
                unavailableFields = behaviours.Count == 0 ? p.fields : null
            });
        }

        private static JObject ReadField(UdonBehaviour behaviour, string name)
        {
            if (!behaviour.IsInitialized) return new JObject { ["unavailable"] = "Udon not initialized" };
            try
            {
                var type = behaviour.GetProgramVariableType(name);
                if (type == null) return new JObject { ["unavailable"] = "Symbol not found" };
                var value = behaviour.GetProgramVariable(name);
                var result = new JObject { ["type"] = type.FullName };
                if (value == null) result["value"] = JValue.CreateNull();
                else if (type.IsPrimitive || value is string) result["value"] = JToken.FromObject(value);
                else result["unavailable"] = "Non-scalar value";
                return result;
            }
            catch (Exception error) { return new JObject { ["unavailable"] = error.Message }; }
        }
    }
}
