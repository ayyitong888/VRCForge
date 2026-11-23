using System;
using System.Collections.Generic;
using System.Linq;
using System.Reflection;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;
using UnityEngine.SceneManagement;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    [VRCForgeCommand(
        toolId: "vrc_setup_outfit",
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "Validate or run Modular Avatar Setup Outfit on an outfit object parented under a VRChat avatar."
    )]
    public static class SetupOutfitTool
    {
        public const string ToolName = "vrc_setup_outfit";

        private const string SetupOutfitTypeName =
            "nadena.dev.modular_avatar.core.editor.SetupOutfit";
        private const string SetupOutfitErrorWindowTypeName =
            "nadena.dev.modular_avatar.core.editor.ESOErrorWindow";
        private static readonly object JobLock = new object();
        private static readonly Dictionary<string, SetupOutfitJob> Jobs = new Dictionary<string, SetupOutfitJob>();
        private static readonly HashSet<string> ScheduledJobIds = new HashSet<string>(StringComparer.Ordinal);
        private static readonly TimeSpan CompletedJobRetention = TimeSpan.FromMinutes(10);
        private const string JobSessionPrefix = "VRCForge.SetupOutfit.Job.";
        private const string JobSessionIndexKey = "VRCForge.SetupOutfit.JobIndex.v1";

        private sealed class SetupOutfitJob
        {
            public string jobId { get; set; } = "";
            public string avatarPath { get; set; } = "";
            public string outfitPath { get; set; } = "";
            public string outfitGlobalObjectId { get; set; } = "";
            public string approvedObjectReceiptNonce { get; set; } = "";
            public bool saveScene { get; set; }
            public bool continuationConsumed { get; set; }
            public bool mutationStarted { get; set; }
            public string status { get; set; } = "pending";
            public JObject result { get; set; }
            public DateTime createdUtc { get; set; } = DateTime.UtcNow;
            public DateTime? startedUtc { get; set; }
            public DateTime? completedUtc { get; set; }
        }

        public class SetupOutfitParameters
        {
            [VRCForgeInput("Avatar root hierarchy path or avatar name.", IsRequired = false)]
            public string avatarPath { get; set; } = "";

            [VRCForgeInput("Hierarchy path of the outfit object under the avatar root.", IsRequired = true)]
            public string outfitPath { get; set; } = "";

            [VRCForgeInput("Approval-generated continuation nonce registered by vrc_instantiate_prefab.", IsRequired = false)]
            public string approvedObjectReceiptNonce { get; set; } = "";

            [VRCForgeInput("Must be true to actually run Setup Outfit. False returns a readiness preview.", IsRequired = false)]
            public bool? confirmSetup { get; set; } = false;

            [VRCForgeInput("Retained for schema compatibility; Setup Outfit updates the scene in memory without auto-saving.", IsRequired = false)]
            public bool? saveScene { get; set; } = false;

            [VRCForgeInput("Existing Setup Outfit job id to poll.", IsRequired = false)]
            public string jobId { get; set; } = "";
        }

        public static object HandleCommand(JObject @params)
        {
            var parameters = (@params ?? new JObject()).ToObject<SetupOutfitParameters>()
                ?? new SetupOutfitParameters();

            try
            {
                var payload = string.IsNullOrWhiteSpace(parameters.jobId)
                    ? PreviewOrSetup(parameters)
                    : PollJob(parameters.jobId);
                var action = DescribeAction(payload);
                var message = string.Equals(payload["status"]?.ToString(), "completed", StringComparison.OrdinalIgnoreCase)
                    ? $"{action} Modular Avatar Setup Outfit for '{payload["outfitPath"]}'（{SceneObjectCopyCore.SceneNotSavedNotice}）."
                    : $"{action} Modular Avatar Setup Outfit for '{payload["outfitPath"]}'.";
                return VRCForgeToolResult.Completed(message, payload);
            }
            catch (Exception ex)
            {
                return VRCForgeToolResult.FailedWithException($"Setup Outfit failed: {ex.Message}\n{ex.StackTrace}", ex);
            }
        }

        private static JObject PreviewOrSetup(SetupOutfitParameters parameters)
        {
            var mergeArmatureType = FindType("nadena.dev.modular_avatar.core.ModularAvatarMergeArmature");
            if (mergeArmatureType == null)
            {
                throw new InvalidOperationException(
                    "Modular Avatar runtime types were not found. Install the Modular Avatar package first.");
            }

            var payload = BuildPreviewPayload(parameters, mergeArmatureType, out _, out _);
            if (parameters.confirmSetup != true)
            {
                return payload;
            }

            return StartSetupJob(parameters, payload);
        }

        private static JObject StartSetupJob(SetupOutfitParameters parameters, JObject previewPayload)
        {
            PruneCompletedJobs();

            var jobId = Guid.NewGuid().ToString("N");
            var job = new SetupOutfitJob
            {
                jobId = jobId,
                avatarPath = previewPayload["avatarPath"]?.ToString() ?? parameters.avatarPath ?? "",
                outfitPath = previewPayload["outfitPath"]?.ToString() ?? parameters.outfitPath ?? "",
                outfitGlobalObjectId = previewPayload["outfitGlobalObjectId"]?.ToString() ?? "",
                approvedObjectReceiptNonce = (parameters.approvedObjectReceiptNonce ?? "").Trim(),
                saveScene = false,
            };

            lock (JobLock)
            {
                Jobs[jobId] = job;
            }
            PersistJob(job);

            ScheduleSetupJob(jobId);

            var payload = (JObject)previewPayload.DeepClone();
            payload["confirmed"] = true;
            payload["pending"] = true;
            payload["jobId"] = jobId;
            payload["status"] = "pending";
            payload["createdUtc"] = job.createdUtc.ToString("o");
            payload["saved"] = false;
            payload["sceneSaved"] = false;
            return payload;
        }

        private static void ScheduleSetupJob(string jobId)
        {
            lock (JobLock)
            {
                SetupOutfitJob job;
                if (!Jobs.TryGetValue(jobId, out job)
                    || job.status != "pending"
                    || !ScheduledJobIds.Add(jobId))
                {
                    return;
                }
            }

            Action run = () =>
            {
                try
                {
                    RunSetupJob(jobId);
                }
                finally
                {
                    lock (JobLock)
                    {
                        ScheduledJobIds.Remove(jobId);
                    }
                }
            };
            if (VRCForgeMcpCoreServer.TryPostToEditor(run))
            {
                return;
            }

            EditorApplication.CallbackFunction fallback = null;
            fallback = () =>
            {
                EditorApplication.update -= fallback;
                run();
            };
            EditorApplication.update += fallback;
        }

        private static void RunSetupJob(string jobId)
        {
            SetupOutfitJob job;
            lock (JobLock)
            {
                if (!Jobs.TryGetValue(jobId, out job))
                {
                    return;
                }
                if (job.status != "pending")
                {
                    return;
                }
                job.status = "running";
                job.startedUtc = DateTime.UtcNow;
                PersistJob(job);
            }

            try
            {
                var payload = ExecuteConfirmedSetup(job);
                payload["ok"] = true;
                payload["pending"] = false;
                payload["status"] = "completed";
                payload["jobId"] = jobId;
                CompleteJob(jobId, "completed", payload);
            }
            catch (Exception ex)
            {
                var recoveryRequired = job.mutationStarted || job.continuationConsumed;
                var payload = new JObject
                {
                    ["ok"] = false,
                    ["confirmed"] = true,
                    ["pending"] = false,
                    ["status"] = "error",
                    ["jobId"] = jobId,
                    ["avatarPath"] = job.avatarPath,
                    ["outfitPath"] = job.outfitPath,
                    ["outfitGlobalObjectId"] = job.outfitGlobalObjectId,
                    ["continuationConsumed"] = job.continuationConsumed,
                    ["committed"] = recoveryRequired,
                    ["commitState"] = recoveryRequired ? "unknown" : "not_started",
                    ["checkpointRecoveryRequired"] = recoveryRequired,
                    ["error"] = ex.Message,
                    ["stackTrace"] = ex.StackTrace ?? "",
                };
                var failure = VRCForgeToolResult.FailedWithException(ex.Message, ex, payload);
                payload = (JObject)failure.Payload;
                payload["error"] = failure.Message;
                CompleteJob(jobId, "error", payload);
            }
        }

        private static JObject ExecuteConfirmedSetup(SetupOutfitJob job)
        {
            var parameters = new SetupOutfitParameters
            {
                avatarPath = job.avatarPath,
                outfitPath = job.outfitPath,
                approvedObjectReceiptNonce = "",
                confirmSetup = true,
                saveScene = job.saveScene,
            };

            var mergeArmatureType = FindType("nadena.dev.modular_avatar.core.ModularAvatarMergeArmature")
                ?? throw new InvalidOperationException(
                    "Modular Avatar runtime types were not found. Install the Modular Avatar package first.");
            var payload = BuildPreviewPayload(parameters, mergeArmatureType, out var outfit, out var existingMerge);
            var avatarRoot = ResolveAvatarDescriptor(parameters.avatarPath ?? "").transform;
            var transformSnapshot = TransformPreservationSnapshot.Capture(avatarRoot, outfit);
            if (string.IsNullOrWhiteSpace(job.outfitGlobalObjectId)
                || !string.Equals(
                    GlobalObjectId.GetGlobalObjectIdSlow(outfit.gameObject).ToString(),
                    job.outfitGlobalObjectId,
                    StringComparison.Ordinal))
            {
                throw new InvalidOperationException("Setup Outfit target identity drifted after approval.");
            }
            if (!string.IsNullOrWhiteSpace(job.approvedObjectReceiptNonce))
            {
                VRCForgeApprovedObjectReceipt.Consume(
                    job.approvedObjectReceiptNonce,
                    ToolName,
                    outfit.gameObject);
                job.continuationConsumed = true;
                payload["continuationConsumed"] = true;
                PersistJob(job);
            }
            job.mutationStarted = true;
            PersistJob(job);
            TransformPreservationSnapshot.Report transformPreservation = null;
            var setupEntryPoint = "";
            var targetScene = outfit.gameObject.scene;
            var beforeParent = outfit.parent;
            var beforeSiblingIndex = outfit.GetSiblingIndex();
            var beforeName = outfit.name;
            var beforeActiveSelf = outfit.gameObject.activeSelf;
            var beforeLocalPos = outfit.localPosition;
            var beforeLocalRot = outfit.localRotation;
            var beforeLocalScale = outfit.localScale;
            using (var journalSnapshot = SceneMutationJournal.CaptureHierarchySnapshot(outfit.gameObject))
            {
                Undo.IncrementCurrentGroup();
                var undoGroup = Undo.GetCurrentGroup();
                Undo.SetCurrentGroupName("VRCForge: Setup Outfit");
                try
                {
                    setupEntryPoint = ExecuteSetupOutfit(outfit.gameObject);
                }
                finally
                {
                    transformPreservation = transformSnapshot.Restore(
                        "Preserve avatar transforms during Modular Avatar Setup Outfit");
                    EditorSceneManager.MarkSceneDirty(outfit.gameObject.scene);
                    Undo.CollapseUndoOperations(undoGroup);
                }

                var mergeAfter = outfit.GetComponentsInChildren(mergeArmatureType, true).Length;
                var componentTypes = outfit.GetComponentsInChildren<Component>(true)
                    .Where(component => component != null)
                    .Select(component => component.GetType().Name)
                    .Where(name => name.StartsWith("ModularAvatar", StringComparison.Ordinal))
                    .GroupBy(name => name)
                    .ToDictionary(group => group.Key, group => group.Count());

                EditorSceneManager.MarkSceneDirty(outfit.gameObject.scene);
                var postOutfitGlobalObjectId = GlobalObjectId.GetGlobalObjectIdSlow(outfit.gameObject).ToString();
                if (!string.Equals(postOutfitGlobalObjectId, job.outfitGlobalObjectId, StringComparison.Ordinal))
                {
                    throw new InvalidOperationException("Setup Outfit target identity changed during execution.");
                }
                if (mergeAfter <= existingMerge && existingMerge == 0)
                {
                    throw new InvalidOperationException(
                        "Modular Avatar Setup Outfit returned without adding a MergeArmature. " +
                        "The outfit armature could not be matched to the avatar.");
                }

                var journalEntryId = SceneMutationJournal.RecordHierarchySubtreeSnapshot(
                    ToolName,
                    "Setup Outfit",
                    targetScene,
                    journalSnapshot,
                    outfit.gameObject,
                    beforeParent,
                    beforeSiblingIndex,
                    beforeName,
                    beforeActiveSelf,
                    beforeLocalPos,
                    beforeLocalRot,
                    beforeLocalScale);

                payload["confirmed"] = true;
                payload["setupEntryPoint"] = setupEntryPoint;
                payload["transformPreservation"] = new JObject
                {
                    ["ownerPath"] = transformPreservation.ownerPath,
                    ["excludedSubtreePath"] = GetTransformPath(outfit),
                    ["snapshotCount"] = transformPreservation.snapshotCount,
                    ["driftedCount"] = transformPreservation.driftedCount,
                    ["restoredCount"] = transformPreservation.restoredCount,
                    ["skippedCount"] = transformPreservation.skippedCount,
                    ["preserved"] = transformPreservation.preserved,
                };
                payload["mergeArmaturesBefore"] = existingMerge;
                payload["mergeArmaturesAfter"] = mergeAfter;
                payload["modularAvatarComponents"] = JObject.FromObject(componentTypes);
                payload["saved"] = false;
                payload["sceneSaved"] = false;
                payload["inMemoryReadback"] = true;
                payload["readbackVerified"] = true;
                payload["persistedReadback"] = false;
                payload["persistenceState"] = "in_memory";
                payload["sceneSaveNotice"] = SceneObjectCopyCore.SceneNotSavedNotice;
                payload["sceneMutationJournalId"] = journalEntryId;
                payload["coreInstanceId"] = SceneMutationJournal.EffectiveInstanceId;
                payload["outfitGlobalObjectId"] = postOutfitGlobalObjectId;
                payload["committed"] = true;
                payload["commitState"] = "complete";
                payload["checkpointRecoveryRequired"] = false;

                return payload;
            }
        }

        private static JObject BuildPreviewPayload(
            SetupOutfitParameters parameters,
            Type mergeArmatureType,
            out Transform outfit,
            out int existingMerge)
        {
            var warnings = new List<string>();
            var descriptor = ResolveAvatarDescriptor(parameters.avatarPath ?? "");
            var avatarRoot = descriptor.transform;
            outfit = ResolveOutfitTransform(avatarRoot, parameters.outfitPath ?? "");
            if (outfit == avatarRoot)
            {
                throw new InvalidOperationException("outfitPath must point to an outfit object, not the avatar root.");
            }

            var outfitGlobalObjectId = GlobalObjectId.GetGlobalObjectIdSlow(outfit.gameObject).ToString();

            existingMerge = outfit.GetComponentsInChildren(mergeArmatureType, true).Length;
            if (existingMerge > 0)
            {
                warnings.Add($"Outfit already contains {existingMerge} ModularAvatarMergeArmature component(s); it may already be set up.");
            }

            var hasAnimator = outfit.GetComponentsInChildren<Animator>(true).Length > 0;
            var hasSkinnedMesh = outfit.GetComponentsInChildren<SkinnedMeshRenderer>(true).Length > 0;
            var avatarAnimator = avatarRoot.GetComponent<Animator>();
            var avatarHasHumanoidHips = avatarAnimator != null
                && avatarAnimator.isHuman
                && avatarAnimator.GetBoneTransform(HumanBodyBones.Hips) != null;
            if (!avatarHasHumanoidHips)
            {
                warnings.Add("Avatar Animator has no valid humanoid Hips; Modular Avatar Setup Outfit cannot run.");
            }
            if (!hasSkinnedMesh)
            {
                warnings.Add("Outfit has no SkinnedMeshRenderer; Setup Outfit may have nothing to merge.");
            }

            return new JObject
            {
                ["confirmed"] = false,
                ["pending"] = false,
                ["avatarPath"] = GetTransformPath(avatarRoot),
                ["avatarName"] = descriptor.name,
                ["outfitPath"] = GetTransformPath(outfit),
                ["outfitGlobalObjectId"] = outfitGlobalObjectId,
                ["continuationConsumed"] = false,
                ["modularAvatarFound"] = true,
                ["existingMergeArmatures"] = existingMerge,
                ["avatarHasHumanoidHips"] = avatarHasHumanoidHips,
                ["outfitHasAnimator"] = hasAnimator,
                ["outfitHasSkinnedMesh"] = hasSkinnedMesh,
                ["ready"] = hasSkinnedMesh && avatarHasHumanoidHips,
                ["warnings"] = new JArray(warnings),
            };
        }

        private static void CompleteJob(string jobId, string status, JObject payload)
        {
            SetupOutfitJob completedJob;
            lock (JobLock)
            {
                if (!Jobs.TryGetValue(jobId, out completedJob))
                {
                    return;
                }
                completedJob.status = status;
                completedJob.completedUtc = DateTime.UtcNow;
                payload["completedUtc"] = completedJob.completedUtc.Value.ToString("o");
                if (completedJob.startedUtc.HasValue)
                {
                    payload["startedUtc"] = completedJob.startedUtc.Value.ToString("o");
                }
                payload["createdUtc"] = completedJob.createdUtc.ToString("o");
                completedJob.result = payload;
            }
            PersistJob(completedJob);
        }

        private static JObject PollJob(string jobId)
        {
            PruneCompletedJobs();

            lock (JobLock)
            {
                if (!Jobs.TryGetValue(jobId, out var job))
                {
                    var persisted = LoadPersistedJob(jobId);
                    if (persisted != null)
                    {
                        var persistedResult = persisted["result"] as JObject;
                        if (persistedResult != null)
                        {
                            return (JObject)persistedResult.DeepClone();
                        }
                        var continuationConsumed = persisted["continuationConsumed"]?.Value<bool>() == true;
                        var mutationStarted = persisted["mutationStarted"]?.Value<bool>() == true;
                        var recoveryRequired = mutationStarted || continuationConsumed;
                        return new JObject
                        {
                            ["ok"] = false,
                            ["pending"] = false,
                            ["status"] = "unavailable",
                            ["jobId"] = jobId,
                            ["reason"] = "editor_reloaded_after_setup_job_started",
                            ["retryable"] = false,
                            ["avatarPath"] = persisted["avatarPath"]?.ToString() ?? "",
                            ["outfitPath"] = persisted["outfitPath"]?.ToString() ?? "",
                            ["outfitGlobalObjectId"] = persisted["outfitGlobalObjectId"]?.ToString() ?? "",
                            ["continuationConsumed"] = continuationConsumed,
                            ["mutationStarted"] = mutationStarted,
                            ["committed"] = recoveryRequired,
                            ["commitState"] = recoveryRequired ? "unknown" : "not_started",
                            ["checkpointRecoveryRequired"] = recoveryRequired,
                        };
                    }
                    return new JObject
                    {
                        ["ok"] = false,
                        ["pending"] = false,
                        ["status"] = "unavailable",
                        ["jobId"] = jobId,
                        ["reason"] = "job_not_found_or_editor_reloaded",
                        ["retryable"] = false,
                    };
                }

                if (job.result != null)
                {
                    return (JObject)job.result.DeepClone();
                }

                var payload = new JObject
                {
                    ["ok"] = true,
                    ["confirmed"] = true,
                    ["pending"] = true,
                    ["status"] = job.status,
                    ["jobId"] = job.jobId,
                    ["avatarPath"] = job.avatarPath,
                    ["outfitPath"] = job.outfitPath,
                    ["outfitGlobalObjectId"] = job.outfitGlobalObjectId,
                    ["continuationConsumed"] = job.continuationConsumed,
                    ["mutationStarted"] = job.mutationStarted,
                    ["createdUtc"] = job.createdUtc.ToString("o"),
                };
                if (job.startedUtc.HasValue)
                {
                    payload["startedUtc"] = job.startedUtc.Value.ToString("o");
                }
                return payload;
            }
        }

        private static void PruneCompletedJobs()
        {
            var cutoff = DateTime.UtcNow - CompletedJobRetention;
            lock (JobLock)
            {
                var stale = Jobs
                    .Where(pair => pair.Value.completedUtc.HasValue && pair.Value.completedUtc.Value < cutoff)
                    .Select(pair => pair.Key)
                    .ToList();
                foreach (var jobId in stale)
                {
                    Jobs.Remove(jobId);
                    SessionState.EraseString(JobSessionPrefix + jobId);
                }
            }
            var retainedIds = LoadPersistedJobIndex()
                .Where(jobId => LoadPersistedJob(jobId) != null)
                .ToList();
            SavePersistedJobIndex(retainedIds);
        }

        private static void PersistJob(SetupOutfitJob job)
        {
            if (job == null || string.IsNullOrWhiteSpace(job.jobId))
            {
                return;
            }
            var payload = new JObject
            {
                ["schema"] = "vrcforge.setup-outfit-job.v1",
                ["jobId"] = job.jobId,
                ["avatarPath"] = job.avatarPath,
                ["outfitPath"] = job.outfitPath,
                ["outfitGlobalObjectId"] = job.outfitGlobalObjectId,
                ["status"] = job.status,
                ["continuationConsumed"] = job.continuationConsumed,
                ["mutationStarted"] = job.mutationStarted,
                ["createdUtc"] = job.createdUtc.ToString("o"),
                ["startedUtc"] = job.startedUtc?.ToString("o"),
                ["completedUtc"] = job.completedUtc?.ToString("o"),
                ["result"] = job.result == null ? null : job.result.DeepClone(),
            };
            SessionState.SetString(JobSessionPrefix + job.jobId, payload.ToString(Newtonsoft.Json.Formatting.None));
            var persistedIds = LoadPersistedJobIndex();
            if (!persistedIds.Contains(job.jobId))
            {
                persistedIds.Add(job.jobId);
                SavePersistedJobIndex(persistedIds);
            }
        }

        private static List<string> LoadPersistedJobIndex()
        {
            var raw = SessionState.GetString(JobSessionIndexKey, "");
            if (string.IsNullOrWhiteSpace(raw))
            {
                return new List<string>();
            }
            try
            {
                return JArray.Parse(raw)
                    .Values<string>()
                    .Where(jobId => !string.IsNullOrWhiteSpace(jobId)
                        && jobId.Length == 32
                        && jobId.All(Uri.IsHexDigit))
                    .Distinct(StringComparer.Ordinal)
                    .ToList();
            }
            catch
            {
                SessionState.EraseString(JobSessionIndexKey);
                return new List<string>();
            }
        }

        private static void SavePersistedJobIndex(IEnumerable<string> jobIds)
        {
            var retained = jobIds.Distinct(StringComparer.Ordinal).ToList();
            if (retained.Count == 0)
            {
                SessionState.EraseString(JobSessionIndexKey);
                return;
            }
            SessionState.SetString(
                JobSessionIndexKey,
                JArray.FromObject(retained).ToString(Newtonsoft.Json.Formatting.None));
        }

        private static JObject LoadPersistedJob(string jobId)
        {
            if (string.IsNullOrWhiteSpace(jobId) || jobId.Length != 32 || jobId.Any(character => !Uri.IsHexDigit(character)))
            {
                return null;
            }
            var raw = SessionState.GetString(JobSessionPrefix + jobId, "");
            if (string.IsNullOrWhiteSpace(raw))
            {
                return null;
            }
            try
            {
                var payload = JObject.Parse(raw);
                if (!string.Equals(payload["schema"]?.ToString(), "vrcforge.setup-outfit-job.v1", StringComparison.Ordinal)
                    || !string.Equals(payload["jobId"]?.ToString(), jobId, StringComparison.Ordinal))
                {
                    SessionState.EraseString(JobSessionPrefix + jobId);
                    return null;
                }
                var retainedAtText = payload["completedUtc"]?.ToString();
                if (string.IsNullOrWhiteSpace(retainedAtText))
                {
                    retainedAtText = payload["createdUtc"]?.ToString();
                }
                if (!DateTimeOffset.TryParse(retainedAtText, out var retainedAt)
                    || retainedAt.UtcDateTime < DateTime.UtcNow - CompletedJobRetention)
                {
                    SessionState.EraseString(JobSessionPrefix + jobId);
                    return null;
                }
                return payload;
            }
            catch
            {
                SessionState.EraseString(JobSessionPrefix + jobId);
                return null;
            }
        }

        private static string DescribeAction(JObject payload)
        {
            var status = payload["status"]?.ToString();
            if (!string.IsNullOrWhiteSpace(payload["jobId"]?.ToString()))
            {
                return $"Job {status ?? "status"}";
            }
            return payload["confirmed"]?.Value<bool>() == true ? "Ran" : "Previewed";
        }

        private static string ExecuteSetupOutfit(GameObject outfit)
        {
            var setupType = FindType(SetupOutfitTypeName)
                ?? throw new InvalidOperationException(
                    $"Modular Avatar Setup Outfit API was not found: {SetupOutfitTypeName}.");
            var method = setupType.GetMethod(
                "SetupOutfitUI",
                BindingFlags.Public | BindingFlags.Static,
                null,
                new[] { typeof(GameObject) },
                null);
            if (method == null)
            {
                throw new InvalidOperationException(
                    "Modular Avatar SetupOutfit.SetupOutfitUI(GameObject) is unavailable in the installed version.");
            }

            // The menu item depends on MenuCommand.context. Invoke MA's public
            // API directly with the resolved outfit instead of losing context
            // through EditorApplication.ExecuteMenuItem.
            var errorWindowType = FindType(SetupOutfitErrorWindowTypeName);
            var suppressField = errorWindowType?.GetField(
                "Suppress",
                BindingFlags.NonPublic | BindingFlags.Public | BindingFlags.Static);
            var previousSuppress = suppressField != null && (bool)suppressField.GetValue(null);
            try
            {
                suppressField?.SetValue(null, true);
                method.Invoke(null, new object[] { outfit });
            }
            catch (TargetInvocationException ex)
            {
                throw new InvalidOperationException(
                    $"Modular Avatar Setup Outfit failed: {(ex.InnerException ?? ex).Message}",
                    ex.InnerException ?? ex);
            }
            finally
            {
                suppressField?.SetValue(null, previousSuppress);
            }
            return SetupOutfitTypeName + ".SetupOutfitUI";
        }

        private static Component ResolveAvatarDescriptor(string avatarPath)
        {
            var descriptorType = FindType("VRC.SDK3.Avatars.Components.VRCAvatarDescriptor")
                ?? throw new InvalidOperationException("VRC SDK avatar descriptor type was not found.");
            var descriptors = Resources.FindObjectsOfTypeAll(descriptorType)
                .OfType<Component>()
                .Where(IsSceneComponent)
                .OrderBy(item => item.name)
                .ToList();
            if (descriptors.Count == 0)
            {
                throw new InvalidOperationException("No scene VRChat avatar descriptor was found.");
            }

            var normalized = NormalizePath(avatarPath);
            if (string.IsNullOrEmpty(normalized))
            {
                if (descriptors.Count != 1)
                    throw new InvalidOperationException("Avatar descriptor selection is ambiguous; provide an exact avatarPath.");
                return descriptors[0];
            }

            var matches = descriptors.Where(item => NormalizePath(GetTransformPath(item.transform)) == normalized).ToArray();
            if (matches.Length == 0)
                matches = descriptors.Where(item => item.name.Equals(avatarPath, StringComparison.OrdinalIgnoreCase)).ToArray();
            if (matches.Length == 0)
                throw new InvalidOperationException($"Avatar descriptor not found: {avatarPath}");
            if (matches.Length != 1)
                throw new InvalidOperationException($"Avatar descriptor selection is ambiguous: {avatarPath}");
            return matches[0];
        }

        private static Transform ResolveOutfitTransform(Transform avatarRoot, string outfitPath)
        {
            var normalized = NormalizePath(outfitPath);
            if (string.IsNullOrEmpty(normalized))
            {
                throw new InvalidOperationException("outfitPath is required.");
            }

            var avatarPrefix = NormalizePath(GetTransformPath(avatarRoot));
            var relative = normalized;
            if (normalized.StartsWith(avatarPrefix + "/", StringComparison.OrdinalIgnoreCase))
            {
                relative = normalized.Substring(avatarPrefix.Length + 1);
            }

            var found = avatarRoot.Find(relative);
            if (found == null)
            {
                found = avatarRoot.GetComponentsInChildren<Transform>(true)
                    .FirstOrDefault(item => NormalizePath(GetTransformPath(item)) == normalized
                        || item.name.Equals(outfitPath, StringComparison.OrdinalIgnoreCase));
            }

            if (found == null)
            {
                throw new InvalidOperationException($"Outfit object was not found under the avatar: {outfitPath}");
            }

            return found;
        }

        private static bool IsSceneComponent(Component component)
        {
            return component != null
                && component.gameObject != null
                && component.gameObject.scene.IsValid()
                && !EditorUtility.IsPersistent(component.gameObject);
        }

        private static string GetTransformPath(Transform transform)
        {
            if (transform == null)
            {
                return string.Empty;
            }

            var segments = new List<string>();
            var current = transform;
            while (current != null)
            {
                segments.Insert(0, current.name);
                current = current.parent;
            }

            return string.Join("/", segments);
        }

        private static string NormalizePath(string path)
        {
            return (path ?? string.Empty).Trim().Trim('/').Replace("\\", "/");
        }

        private static Type FindType(string fullName)
        {
            return AppDomain.CurrentDomain.GetAssemblies()
                .Select(assembly =>
                {
                    try
                    {
                        return assembly.GetType(fullName, false);
                    }
                    catch
                    {
                        return null;
                    }
                })
                .FirstOrDefault(type => type != null);
        }
    }
}
