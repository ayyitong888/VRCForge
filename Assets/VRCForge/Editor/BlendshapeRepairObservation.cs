using System;
using System.Collections.Generic;
using System.Linq;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEngine;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    [InitializeOnLoad]
    internal static class BlendshapeRepairObservation
    {
        private const string Schema = "vrcforge.blendshape_repair.v1";
        private const string SessionKey = "VRCForge.BlendshapeRepairObservation";
        private const string ActiveKey = SessionKey + ".active";
        private const string HistoryKey = SessionKey + ".history";
        private const int FrameLimit = 6;
        private const double PlayDeadlineSeconds = 25;
        private const double EditReturnDeadlineSeconds = 8;
        private const int RetainedReplies = 8;
        private static JObject active = Read(ActiveKey);
        private static Dictionary<string, SkinnedMeshRenderer> renderers;

        static BlendshapeRepairObservation()
        {
            EditorApplication.update += Tick;
            EditorApplication.playModeStateChanged += ObservePlayTransition;
        }

        internal static bool HasPending => active != null;

        internal static void Arm(string jobId, string avatarPath, string scenePath, JArray adjustments, JObject editReceipt)
        {
            if (HasPending || EditorApplication.isPlayingOrWillChangePlaymode)
                throw new InvalidOperationException("An approved blendshape verification requires an idle Edit Mode.");
            if (!Guid.TryParseExact(jobId, "N", out _) || string.IsNullOrWhiteSpace(avatarPath) ||
                string.IsNullOrWhiteSpace(scenePath) || adjustments == null || adjustments.Count == 0 ||
                editReceipt?.Value<bool?>("readbackVerified") != true)
                throw new ArgumentException("Runtime verification requires the exact saved scene, avatar, adjustments, and verified Edit receipt.");

            var root = NormalizePath(avatarPath);
            var targets = new JArray();
            foreach (var adjustment in adjustments)
            {
                var path = NormalizePath(adjustment.Value<string>("rendererPath"));
                var shape = adjustment.Value<string>("blendshapeName")?.Trim();
                var value = adjustment.Value<float>("targetWeight");
                if ((path != root && !path.StartsWith(root + "/", StringComparison.Ordinal))
                    || string.IsNullOrWhiteSpace(shape) || float.IsNaN(value) || float.IsInfinity(value))
                    throw new ArgumentException("Runtime verification targets must be exact, finite BlendShapes on the approved Avatar.");
                targets.Add(new JObject
                {
                    ["rendererPath"] = path,
                    ["blendshapeName"] = shape,
                    ["targetWeight"] = Mathf.Clamp(value, 0f, 100f),
                });
            }

            active = new JObject
            {
                ["schema"] = Schema,
                ["jobId"] = jobId,
                ["avatarPath"] = root,
                ["scenePath"] = NormalizePath(scenePath),
                ["status"] = "pending",
                ["initialEditSucceeded"] = true,
                ["editReceipt"] = editReceipt.DeepClone(),
                ["frames"] = new JArray(),
                ["returnedToEdit"] = false,
                ["runtimeFinding"] = JValue.CreateNull(),
                ["phase"] = "awaiting_play",
                ["deadline"] = EditorApplication.timeSinceStartup + PlayDeadlineSeconds,
                ["targets"] = targets,
            };
            renderers = null;
            SaveActive();
        }

        internal static bool TryStatus(JObject args, out object result)
        {
            result = null;
            var jobId = args?.Value<string>("jobId");
            if (!Guid.TryParseExact(jobId, "N", out _)) return false;
            var job = active?.Value<string>("jobId") == jobId ? active : Read(ReceiptKey(jobId));
            if (job == null) return false;
            if (job.Value<string>("avatarPath") != NormalizePath(args.Value<string>("avatarPath")))
            {
                result = VRCForgeToolResult.Failed("Blendshape verification Avatar identity mismatch.");
                return true;
            }

            var receipt = (JObject)job.DeepClone();
            receipt.Remove("deadline");
            receipt.Remove("playStartFrame");
            receipt.Remove("targets");
            result = VRCForgeToolResult.Completed("Blendshape verification status read.", receipt);
            return true;
        }

        private static void Tick()
        {
            if (active == null) return;
            // A manually connected or batch Editor may not auto-connect after
            // a domain reload. Restore the existing bridge only for the
            // approved observation that still owns a pending receipt.
            if (!VRCForgeMcpCoreServer.IsReady && !EditorApplication.isCompiling && !EditorApplication.isUpdating)
                VRCForgeMcpCoreServer.Start();
            var phase = active.Value<string>("phase");
            if (phase == "returning_to_edit")
            {
                if (!EditorApplication.isPlaying && !EditorApplication.isPlayingOrWillChangePlaymode)
                    Complete();
                else if (EditorApplication.timeSinceStartup >= active.Value<double>("deadline") &&
                    active.Value<bool?>("returnToEditTimedOut") != true)
                {
                    active["returnToEditTimedOut"] = true;
                    SaveActive();
                }
                return;
            }
            if (EditorApplication.timeSinceStartup >= active.Value<double>("deadline"))
            {
                ReturnToEdit("unavailable", phase == "awaiting_play" ? "play_mode_entry_timeout" : "runtime_sampling_timeout",
                    phase == "awaiting_play" ? "Play Mode did not start during the verification window."
                                             : "Six distinct Play frames were not observed during the verification window.");
                return;
            }
            if (!EditorApplication.isPlaying)
            {
                if (phase == "sampling")
                    ReturnToEdit("unavailable", "play_mode_stopped", "Play Mode stopped before verification finished.");
                return;
            }
            if (phase == "awaiting_play")
            {
                active["phase"] = "sampling";
                active["playStartFrame"] = Time.frameCount;
                SaveActive();
                return;
            }

            var frames = (JArray)active["frames"];
            var frame = Time.frameCount;
            if (frame <= active.Value<int>("playStartFrame") ||
                (frames.Last != null && frame <= frames.Last.Value<int>("unityFrame")))
                return;
            try
            {
                var sampled = Sample((JArray)active["targets"], active.Value<string>("scenePath"));
                frames.Add(new JObject { ["unityFrame"] = frame, ["weights"] = sampled });
                if (frames.Count < FrameLimit)
                {
                    SaveActive();
                    return;
                }

                var overwritten = frames.Any(row => ((JArray)row["weights"]).Any(value =>
                    !Mathf.Approximately(value.Value<float>("weight"), value.Value<float>("expectedWeight"))));
                ReturnToEdit(overwritten ? "overwritten" : "stable",
                    overwritten ? "runtime_blendshape_overwritten" : null,
                    overwritten ? "One or more Play frames differ from the verified Edit weights." : null);
            }
            catch (Exception exception)
            {
                ReturnToEdit("unavailable", "runtime_sampling_failed", exception.Message);
            }
        }

        private static JArray Sample(JArray targets, string scenePath)
        {
            renderers ??= new Dictionary<string, SkinnedMeshRenderer>(StringComparer.Ordinal);
            var weights = new JArray();
            foreach (var target in targets)
            {
                var path = target.Value<string>("rendererPath");
                if (!renderers.TryGetValue(path, out var renderer))
                {
                    var gameObject = ComponentCrudCore.ResolveGameObject(path, scenePath, string.Empty);
                    var candidates = gameObject.GetComponents<SkinnedMeshRenderer>();
                    if (candidates.Length != 1)
                        throw new InvalidOperationException("Runtime verification requires one exact SkinnedMeshRenderer: " + path);
                    renderer = renderers[path] = candidates[0];
                }
                if (!renderer || !renderer.gameObject.scene.isLoaded ||
                    !string.Equals(NormalizePath(renderer.gameObject.scene.path), scenePath, StringComparison.OrdinalIgnoreCase) ||
                    ComponentCrudCore.GetHierarchyPath(renderer.transform) != path)
                    throw new InvalidOperationException("Runtime verification Renderer left its approved scene or hierarchy: " + path);

                var name = target.Value<string>("blendshapeName");
                var observed = RuntimeObservation.ReadRendererBlendShapes(renderer, path, new[] { name })[0];
                weights.Add(new JObject
                {
                    ["rendererPath"] = path,
                    ["blendshapeName"] = name,
                    ["expectedWeight"] = target["targetWeight"].DeepClone(),
                    ["weight"] = observed["weight"].DeepClone(),
                });
            }
            return weights;
        }

        private static void ObservePlayTransition(PlayModeStateChange change)
        {
            if (active == null) return;
            if ((change == PlayModeStateChange.ExitingPlayMode || change == PlayModeStateChange.EnteredEditMode)
                && active.Value<string>("phase") != "returning_to_edit")
                ReturnToEdit("unavailable", "play_mode_stopped", "Play Mode was stopped before verification finished.",
                    requestExit: false);
        }

        private static void ReturnToEdit(string finding, string errorCode, string errorMessage, bool requestExit = true)
        {
            active["phase"] = "returning_to_edit";
            active["deadline"] = EditorApplication.timeSinceStartup + EditReturnDeadlineSeconds;
            active["runtimeFinding"] = finding;
            if (errorCode != null) active["errorCode"] = errorCode;
            if (errorMessage != null) active["errorMessage"] = errorMessage;
            SaveActive();
            if (!requestExit) return;
            if (EditorApplication.isPlayingOrWillChangePlaymode)
                EditorApplication.isPlaying = false;
            else if (!EditorApplication.isPlaying)
                Complete();
        }

        private static void Complete()
        {
            active["phase"] = "finished";
            active["returnedToEdit"] = true;
            active["status"] = active.Value<string>("runtimeFinding") == "stable" ? "completed" : "failed";
            var id = active.Value<string>("jobId");
            var history = JArray.Parse(SessionState.GetString(HistoryKey, "[]"));
            history.Add(id);
            while (history.Count > RetainedReplies)
            {
                SessionState.EraseString(ReceiptKey(history[0].Value<string>()));
                history.RemoveAt(0);
            }
            SessionState.SetString(ReceiptKey(id), active.ToString(Formatting.None));
            SessionState.SetString(HistoryKey, history.ToString(Formatting.None));
            SessionState.EraseString(ActiveKey);
            active = null;
            renderers = null;
        }

        private static string NormalizePath(string path) => (path ?? string.Empty).Trim().Replace('\\', '/').Trim('/');
        private static string ReceiptKey(string jobId) => SessionKey + ".receipt." + jobId;

        private static JObject Read(string key)
        {
            var json = SessionState.GetString(key, string.Empty);
            return json.Length == 0 ? null : JObject.Parse(json);
        }

        private static void SaveActive() => SessionState.SetString(ActiveKey, active.ToString(Formatting.None));
    }
}
