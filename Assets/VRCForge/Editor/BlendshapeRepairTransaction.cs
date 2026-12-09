using System;
using System.Collections.Generic;
using Newtonsoft.Json.Linq;
using UnityEditor;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    // A single approved call owns the Edit write and its bounded pre-write
    // restarts. The passive sampler owns the expected Play/assembly reload.
    internal static class BlendshapeRepairTransaction
    {
        private const int MaxRestarts = 2;
        private const int RetainedFailures = 16;
        private const string Schema = "vrcforge.blendshape_repair.v1";
        private static readonly Dictionary<string, Job> failed = new Dictionary<string, Job>();
        private static readonly Queue<string> failedOrder = new Queue<string>();
        private static Job active;

        private sealed class Job
        {
            internal string Id, Avatar, ScopeToken, ErrorCode, ScopeReason;
            internal JObject Write, EditReceipt;
            internal int Restarts;
            internal bool RequiresApproval, WriterInvoked;
            internal double Deadline;

            internal JObject Receipt()
            {
                var terminal = ErrorCode != null;
                var result = new JObject
                {
                    ["schema"] = Schema,
                    ["ok"] = !terminal,
                    ["status"] = terminal ? "failed" : "pending",
                    ["pending"] = !terminal,
                    ["jobId"] = Id,
                    ["avatarPath"] = Avatar,
                    ["restarts"] = Restarts,
                    ["initialEditSucceeded"] = (bool?)EditReceipt?["readbackVerified"] == true,
                    ["mutationStarted"] = EditReceipt?["mutationStarted"] ?? JToken.FromObject(WriterInvoked),
                    ["committed"] = EditReceipt?["committed"] ?? (WriterInvoked ? JValue.CreateNull() : new JValue(false)),
                    ["commitState"] = EditReceipt?["commitState"] ?? new JValue(WriterInvoked ? "unknown" : "not_started"),
                    ["commitStateKnown"] = EditReceipt?["commitStateKnown"] ?? JToken.FromObject(!WriterInvoked),
                    ["returnedToEdit"] = !EditorApplication.isPlayingOrWillChangePlaymode,
                    ["runtimeFinding"] = terminal ? new JValue("unavailable") : JValue.CreateNull(),
                };
                if (EditReceipt != null)
                    result["editReceipt"] = EditReceipt;
                if (ScopeReason != null)
                    result["scopeFailureReason"] = ScopeReason;
                if (terminal)
                {
                    result["errorCode"] = ErrorCode;
                    result["errorMessage"] = ScopeReason ?? ErrorCode;
                    result["scopeChangedRequiresApproval"] = RequiresApproval;
                }
                return result;
            }
        }

        internal static object Start(JObject args)
        {
            var repair = args["repair"] as JObject;
            var jobId = (string)repair?["jobId"];
            var token = (string)repair?["scopeToken"];
            var avatar = (string)args["avatarPath"];
            if (!Guid.TryParseExact(jobId, "N", out _)
                || string.IsNullOrWhiteSpace(token) || string.IsNullOrWhiteSpace(avatar))
                return Reject("invalid_blendshape_repair_request");
            if (EditorApplication.isPlayingOrWillChangePlaymode)
                return Reject("blendshape_repair_requires_edit_mode");
            if (active != null || BlendshapeRepairObservation.HasPending)
                return Reject("blendshape_repair_busy");
            if (failed.ContainsKey(jobId) || !ScanScopeJournal.IsBlendshapeRepairToken(token))
                return Reject("scope_token_unavailable");

            var write = (JObject)args.DeepClone();
            write.Remove("repair");
            active = new Job
            {
                Id = jobId, Avatar = avatar, ScopeToken = token, Write = write,
                Deadline = EditorApplication.timeSinceStartup + 25,
            };
            EditorApplication.update += OnUpdate;
            return VRCForgeToolResult.Completed("Guarded Blendshape repair is pending.", active.Receipt());
        }

        internal static bool TryStatus(JObject args, out object result)
        {
            result = null;
            var id = (string)args?["jobId"];
            if (id == null) return false;
            var job = active?.Id == id ? active : failed.TryGetValue(id, out var previous) ? previous : null;
            if (job == null) return false;
            result = (string)args["avatarPath"] == job.Avatar
                ? VRCForgeToolResult.Completed("Guarded Blendshape repair status read.", job.Receipt())
                : VRCForgeToolResult.Failed("Blendshape repair Avatar identity mismatch.");
            return true;
        }

        private static void OnUpdate()
        {
            var job = active;
            if (job == null)
            {
                EditorApplication.update -= OnUpdate;
                return;
            }
            try
            {
                if (EditorApplication.isPlayingOrWillChangePlaymode || EditorApplication.isCompiling
                    || BlendshapeRepairObservation.HasPending)
                {
                    FinishFailed(job, "blendshape_repair_edit_state_changed");
                    return;
                }
                if (EditorApplication.timeSinceStartup >= job.Deadline)
                {
                    FinishFailed(job, "blendshape_repair_prewrite_deadline");
                    return;
                }

                var scope = ScanScopeJournal.CheckBlendshapeRepair(job.ScopeToken, job.Write, job.Restarts < MaxRestarts);
                if ((bool?)scope["valid"] != true)
                {
                    job.ScopeReason = (string)scope["reason"];
                    job.RequiresApproval = (bool?)scope["scopeChangedRequiresApproval"] == true;
                    if ((string)scope["restartScopeToken"] is string restartToken && !job.RequiresApproval)
                    {
                        job.Restarts++;
                        job.ScopeToken = restartToken;
                        return;
                    }
                    FinishFailed(job, job.ScopeReason == "scope_content_or_revision_changed" && job.Restarts == MaxRestarts
                        ? "scope_conflict_restart_limit" : job.ScopeReason ?? "blendshape_repair_scope_unavailable");
                    return;
                }

                // Validation and the legacy writer run in this same Editor
                // callback. No external call or decision can split them.
                job.WriterInvoked = true;
                var operation = (VRCForgeToolResult)BlendshapeApplier.HandleCommand(job.Write);
                job.EditReceipt = operation.Payload != null ? JObject.FromObject(operation.Payload) : new JObject();
                if (!operation.IsSuccessful || (bool?)job.EditReceipt["readbackVerified"] != true)
                {
                    job.ScopeReason = operation.Message;
                    FinishFailed(job, "blendshape_repair_edit_write_failed");
                    return;
                }
                job.EditReceipt["mutationStarted"] = true;
                job.EditReceipt["committed"] = true;
                job.EditReceipt["commitState"] = "complete";
                job.EditReceipt["commitStateKnown"] = true;
                job.EditReceipt["restarts"] = job.Restarts;
                BlendshapeRepairObservation.Arm(job.Id, job.Avatar, (string)scope["scenePath"],
                    (JArray)job.Write["adjustments"], job.EditReceipt);
                EditorApplication.EnterPlaymode();
                StopUpdates();
            }
            catch (Exception exception)
            {
                job.ScopeReason = exception.Message;
                FinishFailed(job, job.WriterInvoked ? "blendshape_repair_observation_unavailable" : "blendshape_repair_prewrite_failed");
            }
        }

        private static void FinishFailed(Job job, string errorCode)
        {
            job.ErrorCode = errorCode;
            failed.Add(job.Id, job);
            failedOrder.Enqueue(job.Id);
            if (failedOrder.Count > RetainedFailures)
                failed.Remove(failedOrder.Dequeue());
            StopUpdates();
        }

        private static void StopUpdates()
        {
            active = null;
            EditorApplication.update -= OnUpdate;
        }

        private static VRCForgeToolResult Reject(string errorCode)
        {
            return VRCForgeToolResult.FailedWithCode(errorCode, "Guarded Blendshape repair did not start.", new
            {
                ok = false, mutationStarted = false, committed = false, commitState = "not_started", commitStateKnown = true,
            });
        }
    }
}
