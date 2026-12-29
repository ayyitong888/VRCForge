using System;
using System.Collections.Generic;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Linq;
using System.Runtime.ExceptionServices;
using System.Security.Cryptography;
using System.Text;
using Stopwatch = System.Diagnostics.Stopwatch;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.PackageManager;
using VRCForge.Core.MCP;
using UpmPackageInfo = UnityEditor.PackageManager.PackageInfo;

namespace VRCForge.Editor
{
    [InitializeOnLoad]
    [VRCForgeCommand(
        toolId: "vrc_import_unitypackage",
        JobPollLane = "app_unitypackage_import_poll",
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "Import a local .unitypackage through Unity AssetDatabase. Intended for VRCForge supervised outfit imports."
    )]
    public static class UnityPackageImporterTool
    {
        private const string JobSessionPrefix = "VRCForge.UnityPackageImport.Job.";
        private const string ActiveJobSessionKey = "VRCForge.UnityPackageImport.ActiveJob";
        private const int MaxCompletedReadbackFailures = 3;
        private const long MaxUnityPackageBytes = 20L * 1024 * 1024 * 1024;
        private const string CompletedReadbackFailed = "unitypackage_completed_readback_failed";
        private static readonly object JobLock = new object();
        private static readonly Dictionary<string, ImportJob> Jobs = new Dictionary<string, ImportJob>();
        private static string activeJobId = "";
        private static string importInvocationJobId = "";
        internal static bool HasActiveWrite
        {
            get { lock (JobLock) return !string.IsNullOrEmpty(activeJobId); }
        }

        private sealed class ImportJob
        {
            public string jobId { get; set; } = "";
            public string projectPath { get; set; } = "";
            public string unityPackagePath { get; set; } = "";
            public bool ownsImportArchive { get; set; }
            internal FileStream archiveLease;
            public List<string> expectedAssetPaths { get; set; } = new List<string>();
            public string expectedEventPackageName { get; set; } = "";
            public bool mutationStarted { get; set; }
            public bool startedForThisJob { get; set; }
            public string importEventPackageName { get; set; } = "";
            public string status { get; set; } = "pending";
            public DateTime createdUtc { get; set; } = DateTime.UtcNow;
            // SessionState survives a domain reload in the same Editor process.
            public long timingOrigin { get; set; } = Stopwatch.GetTimestamp();
            public JObject importTimingMs { get; set; } = new JObject();
            internal double ElapsedMs => (Stopwatch.GetTimestamp() - timingOrigin) * 1000d / Stopwatch.Frequency;

            internal void Measure(string phase, Action work)
            {
                var start = ElapsedMs;
                try { work(); }
                finally
                {
                    importTimingMs[phase] = ((double?)importTimingMs[phase] ?? 0d) + (ElapsedMs - start);
                }
            }
            public DateTime? completedUtc { get; set; }
            public JObject result { get; set; }
            public bool restoredAfterDomainReload { get; set; }
            public DateTime? restoredUtc { get; set; }
            public string readbackFailurePath { get; set; } = "";
            public string readbackFailureCode { get; set; } = "";
            public string readbackFailureReason { get; set; } = "";
            public JObject readbackDiagnostic { get; set; }
            public DateTime? readbackAttemptedUtc { get; set; }
            public bool importCompletedObserved { get; set; }
            public DateTime? importCompletedObservedUtc { get; set; }
            public string importCompletionEvidence { get; set; } = "";
            public int completedReadbackFailureCount { get; set; }
            public bool selectedItemsObserved { get; set; }
            public List<string> selectedItems { get; set; }
            public DateTime? selectedItemsObservedUtc { get; set; }
        }

        static UnityPackageImporterTool()
        {
            AssetDatabase.importPackageStarted += OnImportStarted;
            AssetDatabase.importPackageCompleted += OnImportCompleted;
            AssetDatabase.importPackageFailed += OnImportFailed;
            AssetDatabase.importPackageCancelled += OnImportCancelled;
            AssetDatabase.onImportPackageItemsCompleted += OnImportPackageItemsCompleted;
            RestorePersistedActiveJob();
        }

        public class ImportUnityPackageParameters
        {
            [VRCForgeInput("Absolute path to the .unitypackage file.", IsRequired = true)]
            public string unityPackagePath { get; set; } = "";

            [VRCForgeInput("Expected active Unity project root.", IsRequired = false)]
            public string projectPath { get; set; } = "";

            [VRCForgeInput("Size in bytes of the direct UnityPackage at preview.", IsRequired = false)]
            public long expectedSize { get; set; }

            [VRCForgeInput("Estimated expanded UnityPackage tar bytes from the approved preview, used to check temporary and target disk space.", IsRequired = false)]
            public long estimatedTarBytes { get; set; }

            [VRCForgeInput("Last write time of the direct UnityPackage at preview, in 100ns intervals since Unix epoch.", IsRequired = false)]
            public long? expectedMtimeUnixTicks { get; set; }

            [VRCForgeInput("SHA-256 calculated while reading the direct UnityPackage preview.", IsRequired = false)]
            public string expectedSha256 { get; set; } = "";

            [VRCForgeInput("Required, non-empty exact Assets paths expected after this import and refresh; Unity verifies each path before reporting completion.", IsRequired = true)]
            public List<string> expectedAssetPaths { get; set; } = new List<string>();

            [VRCForgeInput("When true, Unity may show the package import UI. VRCForge uses false.", IsRequired = false)]
            public bool? interactive { get; set; } = false;

            [VRCForgeInput("Existing VRCForge UnityPackage import job id to poll.", IsRequired = false)]
            public string jobId { get; set; } = "";
        }

        public static object HandleCommand(JObject @params)
        {
            var parameters = (@params ?? new JObject()).ToObject<ImportUnityPackageParameters>()
                ?? new ImportUnityPackageParameters();
            var failureCode = "unitypackage_project_preflight_failed";
            try
            {
                if (!string.IsNullOrWhiteSpace(parameters.jobId))
                {
                    var jobState = PollJob(parameters.jobId);
                    return jobState["pending"]?.Value<bool>() == true
                        ? VRCForgeToolResult.Waiting("UnityPackage import is pending in Unity.", 0.5, jobState)
                        : VRCForgeToolResult.Completed("Read UnityPackage import job state.", jobState);
                }
                CheckpointPrepareTool.ValidateProject(@params);
                CheckpointPrepareTool.EnsureEditorReady();

                failureCode = "unitypackage_identity_failed";
                var packagePath = Path.GetFullPath(parameters.unityPackagePath ?? "");
                if (!File.Exists(packagePath))
                {
                    throw new InvalidOperationException($"UnityPackage not found: {packagePath}");
                }
                if (!string.Equals(Path.GetExtension(packagePath), ".unitypackage", StringComparison.OrdinalIgnoreCase))
                {
                    throw new InvalidOperationException("Only .unitypackage files can be imported by this tool.");
                }
                var expectedAssetPaths = ValidateExpectedAssetPaths(parameters.expectedAssetPaths);
                {
                    var job = new ImportJob
                    {
                        jobId = Guid.NewGuid().ToString("N"),
                        projectPath = CheckpointPrepareTool.ProjectRoot(),
                        unityPackagePath = packagePath.Replace("\\", "/"),
                        expectedAssetPaths = expectedAssetPaths,
                        expectedEventPackageName = Path.GetFileNameWithoutExtension(packagePath),
                    };
                    lock (JobLock)
                    {
                        if (!string.IsNullOrEmpty(activeJobId))
                        {
                            throw new InvalidOperationException("Another VRCForge UnityPackage import is still active.");
                        }
                        activeJobId = job.jobId;
                        Jobs[job.jobId] = job;
                        SessionState.SetString(ActiveJobSessionKey, job.jobId);
                    }
                    PersistJob(job);
                    failureCode = "unitypackage_import_failed";
                    try
                    {
                        var staged = ImportArchivePath(job);
                        Directory.CreateDirectory(Path.GetDirectoryName(staged));
                        try
                        {
                            job.Measure("archivePreparation", () =>
                                PrepareImportArchive(packagePath, staged, expectedAssetPaths, parameters, job.projectPath));
                        }
                        catch (Exception exception)
                        {
                            var cleanupError = exception.Data["temporaryArchiveCleanupError"] as string;
                            if (cleanupError == null)
                            {
                                try
                                {
                                    var stagingDirectory = Path.GetDirectoryName(staged);
                                    if (!Directory.EnumerateFileSystemEntries(stagingDirectory).Any())
                                        Directory.Delete(stagingDirectory);
                                }
                                catch (Exception cleanup) when (cleanup is IOException || cleanup is UnauthorizedAccessException)
                                {
                                    cleanupError = cleanup.Message;
                                }
                            }
                            CompleteFailedJob(job, "unitypackage_archive_preparation_failed", exception.Message, cleanupError);
                            return VRCForgeToolResult.FailedWithException("unitypackage_archive_preparation_failed", exception.Message, exception, job.result);
                        }
                        job.ownsImportArchive = true;
                        job.archiveLease = new FileStream(staged, FileMode.Open, FileAccess.Read, FileShare.Read);
                        job.mutationStarted = true;
                        PersistJob(job);
                        lock (JobLock)
                        {
                            importInvocationJobId = job.jobId;
                        }
                        job.importTimingMs["invokeAt"] = job.ElapsedMs;
                        job.Measure("importPackageCall", () => AssetDatabase.ImportPackage(staged, parameters.interactive ?? false));
                        // A synchronous callback can finish inside ImportPackage. Call time
                        // includes such callbacks and must not be added to their durations.
                        if (job.result != null) job.result["importTimingMs"] = job.importTimingMs.DeepClone();
                        PersistJob(job);
                    }
                    catch (Exception exception)
                    {
                        CompleteFailedJob(job, "unitypackage_import_start_failed", exception.Message);
                        throw;
                    }
                    finally
                    {
                        lock (JobLock)
                        {
                            if (string.Equals(importInvocationJobId, job.jobId, StringComparison.Ordinal))
                            {
                                importInvocationJobId = "";
                            }
                        }
                    }
                    lock (JobLock)
                    {
                        if (job.result != null)
                        {
                            return VRCForgeToolResult.Completed(
                                "UnityPackage import reached a terminal state.",
                                (JObject)job.result.DeepClone());
                        }
                    }
                    return VRCForgeToolResult.Waiting(
                        "UnityPackage import is pending in Unity.",
                        0.5,
                        BuildPendingPayload(job));
                }
            }
            catch (Exception exception)
            {
                var diagnostics = AssetReadbackEvidence.Record(new JObject
                {
                    ["unityPackagePath"] = parameters.unityPackagePath, ["exception"] = exception.ToString()
                }, failureCode, exception.Message);
                return VRCForgeToolResult.FailedWithException(failureCode, (string)diagnostics["decision"]["summary"],
                    exception, diagnostics);
            }
        }

        private static JObject BuildPendingPayload(ImportJob job)
        {
            var payload = new JObject
            {
                ["ok"] = true,
                ["pending"] = true,
                ["status"] = job.status,
                ["jobId"] = job.jobId,
                ["projectPath"] = job.projectPath,
                ["unityPackagePath"] = job.unityPackagePath,
                ["expectedAssetPaths"] = JArray.FromObject(job.expectedAssetPaths ?? new List<string>()),
                ["mutationStarted"] = job.mutationStarted,
                ["startedForThisJob"] = job.startedForThisJob,
                ["restoredAfterDomainReload"] = job.restoredAfterDomainReload,
                ["expectedAssetCount"] = job.expectedAssetPaths?.Count ?? 0,
                ["readbackFailurePath"] = job.readbackFailurePath,
                ["readbackFailureCode"] = job.readbackFailureCode,
                ["readbackFailureReason"] = job.readbackFailureReason,
                ["readbackAttemptedUtc"] = job.readbackAttemptedUtc?.ToString("O"),
                ["importCompletedObserved"] = job.importCompletedObserved,
                ["importCompletedObservedUtc"] = job.importCompletedObservedUtc?.ToString("O"),
                ["importCompletionEvidence"] = job.importCompletionEvidence,
                ["completedReadbackFailureCount"] = job.completedReadbackFailureCount,
                ["selectedItemsEvidence"] = BuildSelectedItemsEvidence(job),
                ["createdUtc"] = job.createdUtc.ToString("O"),
                ["importTimingMs"] = job.importTimingMs.DeepClone(),
            };
            if (job.readbackDiagnostic != null) payload.Merge(job.readbackDiagnostic);
            return payload;
        }

        private static JObject PollJob(string rawJobId)
        {
            var jobId = (rawJobId ?? "").Trim().ToLowerInvariant();
            Guid parsed;
            if (!Guid.TryParseExact(jobId, "N", out parsed))
            {
                throw new InvalidOperationException("jobId is invalid.");
            }
            ImportJob activeJob = null;
            lock (JobLock)
            {
                Jobs.TryGetValue(jobId, out activeJob);
            }
            if (activeJob != null)
            {
                if (activeJob.result == null) TryCompletePendingReadback(activeJob);
                else RetryCompletedReadback(activeJob);
                lock (JobLock)
                {
                    return activeJob.result == null
                        ? BuildPendingPayload(activeJob)
                        : (JObject)activeJob.result.DeepClone();
                }
            }
            var persisted = LoadPersistedJob(jobId);
            if (persisted != null)
            {
                var result = persisted["result"] as JObject;
                if (result != null)
                {
                    if (string.Equals(result["reason"]?.ToString(), CompletedReadbackFailed, StringComparison.Ordinal))
                    {
                        var job = persisted.ToObject<ImportJob>();
                        RetryCompletedReadback(job);
                        return (JObject)job.result.DeepClone();
                    }
                    return (JObject)result.DeepClone();
                }
                var mutationStarted = persisted["mutationStarted"]?.Value<bool>() == true;
                return new JObject
                {
                    ["ok"] = false,
                    ["pending"] = false,
                    ["status"] = "unavailable",
                    ["jobId"] = jobId,
                    ["reason"] = "editor_reloaded_during_unitypackage_import",
                    ["retryable"] = false,
                    ["mutationStarted"] = mutationStarted,
                    ["committed"] = mutationStarted,
                    ["commitState"] = mutationStarted ? "unknown" : "not_started",
                    ["checkpointRecoveryRequired"] = mutationStarted,
                };
            }
            return new JObject
            {
                ["ok"] = false,
                ["pending"] = false,
                ["status"] = "unavailable",
                ["jobId"] = jobId,
                ["reason"] = "unitypackage_import_job_not_found",
                ["retryable"] = false,
            };
        }

        private static void RetryCompletedReadback(ImportJob job)
        {
            if (!string.Equals(job.result?["reason"]?.ToString(), CompletedReadbackFailed, StringComparison.Ordinal)
                || !job.importCompletedObserved || !job.mutationStarted || !job.startedForThisJob
                || !string.Equals(job.projectPath, CheckpointPrepareTool.ProjectRoot(), StringComparison.Ordinal)
                || EditorApplication.isCompiling || EditorApplication.isUpdating)
                return;
            try
            {
                CompleteExpectedReadback(job, "retried_completed_import_readback", cleanupArchive: false);
            }
            catch (AssetReadbackException)
            {
                // Keep the original unknown receipt. Polling must never dispatch another import.
            }
        }

        private static void OnImportStarted(string packageName)
        {
            lock (JobLock)
            {
                ImportJob job;
                if (!string.IsNullOrEmpty(activeJobId)
                    && Jobs.TryGetValue(activeJobId, out job)
                    && !job.startedForThisJob
                    && job.mutationStarted
                    && string.Equals(importInvocationJobId, job.jobId, StringComparison.Ordinal)
                    && !string.IsNullOrWhiteSpace(packageName))
                {
                    // Unity reports the package's embedded display name here,
                    // which is not guaranteed to equal the source filename.
                    // Bind it only while this job's exact ImportPackage call is
                    // on the stack, then require that exact event identity for
                    // every later terminal callback.
                    job.startedForThisJob = true;
                    job.importTimingMs["startedAt"] = job.ElapsedMs;
                    job.importEventPackageName = packageName ?? "";
                    job.status = "running";
                    PersistJob(job);
                }
            }
        }

        private static void OnImportPackageItemsCompleted(string[] items)
        {
            lock (JobLock)
            {
                ImportJob job;
                if (string.IsNullOrEmpty(activeJobId)
                    || !Jobs.TryGetValue(activeJobId, out job)
                    || !job.startedForThisJob
                    || job.result != null)
                {
                    return;
                }
                // Unity supplies selected items without a package name/job id.
                // Preserve this observation, but never treat it as written assets
                // or independent proof that the callback belongs to this import.
                job.selectedItemsObserved = true;
                job.selectedItems = items == null ? null : new List<string>(items);
                job.selectedItemsObservedUtc = DateTime.UtcNow;
                PersistJob(job);
            }
        }

        private static JObject BuildSelectedItemsEvidence(ImportJob job)
        {
            return new JObject
            {
                ["observed"] = job.selectedItemsObserved,
                ["items"] = job.selectedItems == null ? null : JArray.FromObject(job.selectedItems),
                ["observedUtc"] = job.selectedItemsObservedUtc?.ToString("O"),
                ["meaning"] = "selected_items_not_written_assets",
                ["attribution"] = "active_started_job_without_callback_identity",
            };
        }

        private static void OnImportCompleted(string packageName)
        {
            ImportJob job = ActiveJobForEvent(packageName);
            if (job == null)
            {
                return;
            }
            // Persist the matched Unity terminal event before refresh can reload Core.
            job.importTimingMs["callbackAt"] = job.ElapsedMs;
            job.importCompletedObserved = true;
            job.importCompletedObservedUtc = job.importCompletedObservedUtc ?? DateTime.UtcNow;
            job.importCompletionEvidence = "matched_import_package_completed_event";
            job.status = "readback_pending";
            job.readbackAttemptedUtc = DateTime.UtcNow;
            PersistJob(job);
            try
            {
                job.Measure("callbackRefresh", () =>
                    AssetDatabase.Refresh(ImportAssetOptions.ForceSynchronousImport | ImportAssetOptions.ForceUpdate));
                if (EditorApplication.isCompiling || EditorApplication.isUpdating)
                {
                    return;
                }
                CompleteExpectedReadback(job);
            }
            catch (Exception exception)
            {
                RecordPendingReadbackFailure(job, "unitypackage_async_readback_failed", exception);
            }
        }

        private static void OnImportFailed(string packageName, string errorMessage)
        {
            var job = ActiveJobForEvent(packageName);
            if (job != null)
            {
                CompleteFailedJob(job, "unitypackage_async_failed", errorMessage);
            }
        }

        private static void OnImportCancelled(string packageName)
        {
            var job = ActiveJobForEvent(packageName);
            if (job != null)
            {
                CompleteFailedJob(job, "unitypackage_async_cancelled", "Unity reported that the package import was cancelled.");
            }
        }

        private static ImportJob ActiveJobForEvent(string packageName)
        {
            lock (JobLock)
            {
                ImportJob job;
                return !string.IsNullOrEmpty(activeJobId)
                    && Jobs.TryGetValue(activeJobId, out job)
                    && job.startedForThisJob
                    && string.Equals(job.importEventPackageName, packageName ?? "", StringComparison.Ordinal)
                    ? job
                    : null;
            }
        }

        private static void CompleteFailedJob(ImportJob job, string reason, string message, string archiveCleanupError = null)
        {
            var result = new JObject
            {
                ["ok"] = false,
                ["pending"] = false,
                ["status"] = "error",
                ["jobId"] = job.jobId,
                ["reason"] = reason,
                ["error"] = message,
                ["retryable"] = false,
                ["mutationStarted"] = job.mutationStarted,
                ["committed"] = job.mutationStarted,
                ["commitState"] = job.mutationStarted ? "unknown" : "not_started",
                ["checkpointRecoveryRequired"] = job.mutationStarted,
            };
            if (archiveCleanupError != null) result["temporaryArchiveCleanupError"] = archiveCleanupError;
            result.Merge(AssetReadbackEvidence.Record(new JObject { ["jobId"] = job.jobId,
                ["unityMessage"] = message, ["temporaryArchiveCleanupError"] = archiveCleanupError },
                reason, message));
            CompleteJob(job, "error", result);
        }

        private static void CompleteJob(ImportJob job, string status, JObject result, bool cleanupArchive = true)
        {
            lock (JobLock)
            {
                job.status = status;
                job.completedUtc = DateTime.UtcNow;
                job.importTimingMs["terminalAt"] = job.ElapsedMs;
                result["importTimingMs"] = job.importTimingMs.DeepClone();
                result["createdUtc"] = job.createdUtc.ToString("O");
                result["completedUtc"] = job.completedUtc.Value.ToString("O");
                result["importCompletedObserved"] = job.importCompletedObserved;
                result["importCompletedObservedUtc"] = job.importCompletedObservedUtc?.ToString("O");
                result["importCompletionEvidence"] = job.importCompletionEvidence;
                result["completedReadbackFailureCount"] = job.completedReadbackFailureCount;
                result["selectedItemsEvidence"] = BuildSelectedItemsEvidence(job);
                job.result = result;
                if (string.Equals(activeJobId, job.jobId, StringComparison.Ordinal))
                {
                    activeJobId = "";
                    SessionState.EraseString(ActiveJobSessionKey);
                }
            }
            if (cleanupArchive && job.ownsImportArchive)
            {
                try
                {
                    job.archiveLease?.Dispose();
                    var staged = ImportArchivePath(job);
                    File.Delete(staged);
                    Directory.Delete(Path.GetDirectoryName(staged));
                    job.ownsImportArchive = false;
                }
                catch (IOException ex) { result["temporaryArchiveCleanupError"] = ex.Message; }
                catch (UnauthorizedAccessException ex) { result["temporaryArchiveCleanupError"] = ex.Message; }
            }
            PersistJob(job);
        }

        private static void CompleteExpectedReadback(ImportJob job, string source = null, bool cleanupArchive = true)
        {
            JArray assets = null;
            job.Measure("assetReadback", () => assets = JArray.FromObject(ReadExpectedAssets(job.expectedAssetPaths)));
            var result = new JObject
            {
                ["ok"] = true,
                ["pending"] = false,
                ["status"] = "completed",
                ["jobId"] = job.jobId,
                ["projectPath"] = job.projectPath,
                ["unityPackagePath"] = job.unityPackagePath,
                ["expectedAssetPaths"] = JArray.FromObject(job.expectedAssetPaths ?? new List<string>()),
                ["expectedAssets"] = assets,
                ["mutationStarted"] = true,
                ["committed"] = true,
                ["commitState"] = "complete",
                ["checkpointRecoveryRequired"] = false,
            };
            if (source != null) result["completionSource"] = source;
            CompleteJob(job, "completed", result, cleanupArchive);
        }

        private static void RestorePersistedActiveJob()
        {
            var jobId = (SessionState.GetString(ActiveJobSessionKey, "") ?? "")
                .Trim()
                .ToLowerInvariant();
            Guid parsed;
            if (!Guid.TryParseExact(jobId, "N", out parsed))
            {
                SessionState.EraseString(ActiveJobSessionKey);
                return;
            }
            var persisted = LoadPersistedJob(jobId);
            ImportJob job;
            try
            {
                job = persisted == null ? null : persisted.ToObject<ImportJob>();
            }
            catch
            {
                job = null;
            }
            if (job == null
                || !string.Equals(job.jobId, jobId, StringComparison.Ordinal)
                || job.result != null
                || !job.mutationStarted
                || (job.status != "pending"
                    && job.status != "running"
                    && job.status != "readback_pending")
                || !string.Equals(job.projectPath, CheckpointPrepareTool.ProjectRoot(), StringComparison.Ordinal)
                || string.IsNullOrWhiteSpace(job.expectedEventPackageName))
            {
                SessionState.EraseString(ActiveJobSessionKey);
                return;
            }
            lock (JobLock)
            {
                // In the previous implementation, only a matched completed callback
                // could start async readback before any domain reload. Do not infer
                // completion for restored/running jobs whose event may have been lost.
                if (!job.importCompletedObserved
                    && !job.restoredAfterDomainReload
                    && job.status == "readback_pending"
                    && job.startedForThisJob
                    && !string.IsNullOrWhiteSpace(job.importEventPackageName)
                    && job.readbackAttemptedUtc.HasValue
                    && !string.IsNullOrWhiteSpace(job.readbackFailurePath)
                    && job.expectedAssetPaths != null
                    && job.expectedAssetPaths.Contains(job.readbackFailurePath)
                    && (job.readbackFailureCode == "unitypackage_async_readback_failed"
                        || job.readbackFailureCode == "unitypackage_async_readback_pending"))
                {
                    job.importCompletedObserved = true;
                    // This is the time evidence was recovered, not a fabricated
                    // timestamp for the historical completed callback.
                    job.importCompletionEvidence = "legacy_non_restored_async_readback";
                    job.completedReadbackFailureCount = 0;
                }
                job.restoredAfterDomainReload = true;
                job.restoredUtc = DateTime.UtcNow;
                activeJobId = job.jobId;
                Jobs[job.jobId] = job;
            }
            PersistJob(job);
        }

        private static void TryCompletePendingReadback(ImportJob job)
        {
            if (!job.mutationStarted
                || job.result != null
                || EditorApplication.isCompiling
                || EditorApplication.isUpdating)
            {
                return;
            }
            var now = DateTime.UtcNow;
            var restoredReadbackReady = job.restoredAfterDomainReload
                && job.restoredUtc.HasValue
                && now - job.restoredUtc.Value >= TimeSpan.FromSeconds(2);
            var pendingReadbackReady = string.Equals(job.status, "readback_pending", StringComparison.Ordinal)
                && job.readbackAttemptedUtc.HasValue
                && now - job.readbackAttemptedUtc.Value >= TimeSpan.FromMilliseconds(500);
            if (!restoredReadbackReady && !pendingReadbackReady)
            {
                return;
            }
            try
            {
                CompleteExpectedReadback(job, restoredReadbackReady
                    ? "restored_expected_asset_readback" : "pending_expected_asset_readback");
            }
            catch (Exception exception)
            {
                RecordPendingReadbackFailure(
                    job,
                    restoredReadbackReady
                        ? "unitypackage_restored_readback_pending"
                        : "unitypackage_async_readback_pending",
                    exception);
            }
        }

        private static void RecordPendingReadbackFailure(ImportJob job, string code, Exception exception)
        {
            lock (JobLock)
            {
                job.status = "readback_pending";
                job.readbackAttemptedUtc = DateTime.UtcNow;
                job.readbackFailureCode = code ?? "unitypackage_readback_pending";
                job.readbackFailureReason = exception?.Message ?? "UnityPackage asset readback is incomplete.";
                job.readbackFailurePath = (exception as AssetReadbackException)?.AssetPath ?? "";
                job.readbackDiagnostic = (exception as AssetReadbackException)?.Receipt ?? AssetReadbackEvidence.Record(
                    new JObject { ["exception"] = exception?.ToString() }, job.readbackFailureCode, job.readbackFailureReason);
                if (job.importCompletedObserved
                    && !EditorApplication.isCompiling && !EditorApplication.isUpdating)
                {
                    job.completedReadbackFailureCount++;
                }
            }
            PersistJob(job);
            if (job.importCompletedObserved
                && job.completedReadbackFailureCount >= MaxCompletedReadbackFailures)
            {
                // Unity has finished this import. Failed verification does not mean
                // zero changes, successful commit, cancellation, or approval to retry.
                var failure = BuildPendingPayload(job);
                failure["ok"] = false;
                failure["pending"] = false;
                failure["status"] = "error";
                failure["reason"] = CompletedReadbackFailed;
                failure["retryable"] = false;
                failure["committed"] = JValue.CreateNull();
                failure["commitState"] = "unknown";
                failure["checkpointRecoveryRequired"] = true;
                CompleteJob(job, "error", failure);
            }
        }

        private static void PersistJob(ImportJob job)
        {
            var payload = new JObject
            {
                ["schema"] = "vrcforge.unitypackage-import-job.v1",
                ["timingOrigin"] = job.timingOrigin,
                ["importTimingMs"] = job.importTimingMs.DeepClone(),
                ["jobId"] = job.jobId,
                ["projectPath"] = job.projectPath,
                ["unityPackagePath"] = job.unityPackagePath,
                ["ownsImportArchive"] = job.ownsImportArchive,
                ["readbackDiagnostic"] = job.readbackDiagnostic,
                ["expectedAssetPaths"] = JArray.FromObject(job.expectedAssetPaths ?? new List<string>()),
                ["expectedEventPackageName"] = job.expectedEventPackageName,
                ["mutationStarted"] = job.mutationStarted,
                ["startedForThisJob"] = job.startedForThisJob,
                ["importEventPackageName"] = job.importEventPackageName,
                ["status"] = job.status,
                ["createdUtc"] = job.createdUtc.ToString("O"),
                ["completedUtc"] = job.completedUtc?.ToString("O"),
                ["result"] = job.result == null ? null : job.result.DeepClone(),
                ["restoredAfterDomainReload"] = job.restoredAfterDomainReload,
                ["restoredUtc"] = job.restoredUtc?.ToString("O"),
                ["readbackFailurePath"] = job.readbackFailurePath,
                ["readbackFailureCode"] = job.readbackFailureCode,
                ["readbackFailureReason"] = job.readbackFailureReason,
                ["readbackAttemptedUtc"] = job.readbackAttemptedUtc?.ToString("O"),
                ["importCompletedObserved"] = job.importCompletedObserved,
                ["importCompletedObservedUtc"] = job.importCompletedObservedUtc?.ToString("O"),
                ["importCompletionEvidence"] = job.importCompletionEvidence,
                ["completedReadbackFailureCount"] = job.completedReadbackFailureCount,
                ["selectedItemsObserved"] = job.selectedItemsObserved,
                ["selectedItems"] = job.selectedItems == null ? null : JArray.FromObject(job.selectedItems),
                ["selectedItemsObservedUtc"] = job.selectedItemsObservedUtc?.ToString("O"),
            };
            SessionState.SetString(JobSessionPrefix + job.jobId, payload.ToString(Newtonsoft.Json.Formatting.None));
        }

        private static JObject LoadPersistedJob(string jobId)
        {
            var raw = SessionState.GetString(JobSessionPrefix + jobId, "");
            if (string.IsNullOrWhiteSpace(raw))
            {
                return null;
            }
            try
            {
                var payload = JObject.Parse(raw);
                return string.Equals(payload["schema"]?.ToString(), "vrcforge.unitypackage-import-job.v1", StringComparison.Ordinal)
                    && string.Equals(payload["jobId"]?.ToString(), jobId, StringComparison.Ordinal)
                    ? payload
                    : null;
            }
            catch
            {
                return null;
            }
        }

        private static bool IsLowerHex(string value)
        {
            foreach (var character in value)
            {
                if ((character < '0' || character > '9') && (character < 'a' || character > 'f'))
                {
                    return false;
                }
            }
            return true;
        }

        private static string ImportArchivePath(ImportJob job)
        {
            var id = Guid.ParseExact(job.jobId, "N");
            return Path.Combine(Path.GetTempPath(), "VRCForge-import-" + id.ToString("N"), Path.GetFileName(job.unityPackagePath));
        }

        private static bool SafeArchivePath(string name)
        {
            return name.Split('/').All(part => part.Length > 0 && part != "." && part != ".."
                && !part.EndsWith(".", StringComparison.Ordinal) && !part.EndsWith(" ", StringComparison.Ordinal)
                && !part.Contains("\\") && !part.Contains(":") && part.IndexOfAny(Path.GetInvalidFileNameChars()) < 0
                && !System.Text.RegularExpressions.Regex.IsMatch(part.Split('.')[0],
                    @"^(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])$", System.Text.RegularExpressions.RegexOptions.IgnoreCase));
        }

        private static long? AvailableFreeSpace(string root)
        {
            try { return new DriveInfo(root).AvailableFreeSpace; }
            catch (Exception ex) when (ex is IOException || ex is UnauthorizedAccessException
                || ex is ArgumentException || ex is NotSupportedException || ex is System.Security.SecurityException)
            {
                return null;
            }
        }

        private static void PrepareImportArchive(
            string source, string destination, IEnumerable<string> approvedPaths, ImportUnityPackageParameters parameters,
            string projectRoot)
        {
            var library = Assembly.LoadFrom(Path.Combine(EditorApplication.applicationContentsPath,
                "Resources/PackageManager/Server/bin/ICSharpCode.SharpZipLib.dll"));
            var inputType = library.GetType("ICSharpCode.SharpZipLib.Tar.TarInputStream", true);
            var outputType = library.GetType("ICSharpCode.SharpZipLib.Tar.TarOutputStream", true);
            var entryType = library.GetType("ICSharpCode.SharpZipLib.Tar.TarEntry", true);
            var nextEntry = inputType.GetMethod("GetNextEntry", Type.EmptyTypes);
            var createEntry = entryType.GetMethod("CreateTarEntry", new[] { typeof(string) });
            var putEntry = outputType.GetMethod("PutNextEntry", new[] { entryType });
            var closeEntry = outputType.GetMethod("CloseEntry", Type.EmptyTypes);
            var nameProperty = entryType.GetProperty("Name");
            var sizeProperty = entryType.GetProperty("Size");
            var headerProperty = entryType.GetProperty("TarHeader");
            var flagProperty = headerProperty.PropertyType.GetProperty("TypeFlag");
            var approved = new HashSet<string>(approvedPaths, StringComparer.Ordinal);
            var visited = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            var assets = new HashSet<string>(StringComparer.Ordinal);
            var buffer = new byte[65536];
            var created = false;
            ExceptionDispatchInfo failure = null;
            // Exception filters run before using scopes dispose their streams.
            bool RememberFailure(Exception exception)
            {
                failure ??= ExceptionDispatchInfo.Capture(exception is TargetInvocationException invocation
                    && invocation.InnerException != null ? invocation.InnerException : exception);
                return true;
            }

            try
            {
                if (parameters.estimatedTarBytes < 0)
                    throw new InvalidDataException("The previewed expanded UnityPackage size is invalid.");
                var temporarySpaceRequired = parameters.estimatedTarBytes > 0
                    ? checked(parameters.estimatedTarBytes * 2)
                    : 0;
                var tempDrive = Path.GetPathRoot(Path.GetFullPath(destination));
                var targetDrive = Path.GetPathRoot(Path.GetFullPath(projectRoot));
                var targetSpaceRequired = parameters.estimatedTarBytes;
                var sharedVolume = string.Equals(tempDrive, targetDrive, StringComparison.OrdinalIgnoreCase);
                var temporaryFree = AvailableFreeSpace(tempDrive);
                var targetFree = sharedVolume ? temporaryFree : AvailableFreeSpace(targetDrive);
                if ((sharedVolume && temporarySpaceRequired + targetSpaceRequired > temporaryFree)
                    || (!sharedVolume && (temporarySpaceRequired > temporaryFree || targetSpaceRequired > targetFree)))
                    throw new IOException($"UnityPackage import needs {temporarySpaceRequired} temporary bytes and {targetSpaceRequired} target bytes; available are {temporaryFree?.ToString() ?? "unknown"} and {targetFree?.ToString() ?? "unknown"}.");
                using (var sourceFile = new FileStream(source, FileMode.Open, FileAccess.Read, FileShare.Read))
                using (var decoded = new FileStream(destination + ".tar", FileMode.CreateNew, FileAccess.ReadWrite,
                    FileShare.None, buffer.Length, FileOptions.DeleteOnClose))
                {
                    if (parameters.expectedMtimeUnixTicks is long previewTime &&
                        (sourceFile.Length != parameters.expectedSize ||
                         File.GetLastWriteTimeUtc(source).Ticks - new DateTime(1970, 1, 1).Ticks != previewTime))
                    {
                        using (var sha = SHA256.Create())
                        {
                            var actual = BitConverter.ToString(sha.ComputeHash(sourceFile)).Replace("-", "");
                            if (!string.Equals(actual, parameters.expectedSha256, StringComparison.OrdinalIgnoreCase))
                                throw new InvalidDataException("包在预览后被换过");
                        }
                        sourceFile.Position = 0;
                    }
                    using (var gzip = new GZipStream(sourceFile, CompressionMode.Decompress))
                    {
                        int read;
                        while ((read = gzip.Read(buffer, 0, buffer.Length)) != 0)
                        {
                            if (decoded.Position + read > MaxUnityPackageBytes)
                                throw new InvalidDataException("UnityPackage exceeds the 20 GiB decompression limit.");
                            decoded.Write(buffer, 0, read);
                        }
                    }
                    decoded.Position = 0;
                    using (var input = (Stream)Activator.CreateInstance(inputType, decoded, Encoding.UTF8))
                    using (var file = new FileStream(destination, FileMode.CreateNew, FileAccess.Write, FileShare.None))
                    {
                        created = true;
                        using (var gzip = new GZipStream(file, CompressionMode.Compress))
                        using (var output = (Stream)Activator.CreateInstance(outputType, gzip, Encoding.UTF8))
                        {
                            object entry;
                            int count = 0;
                            while ((entry = nextEntry.Invoke(input, null)) != null)
                            {
                                if (++count > 200000) throw new InvalidDataException("UnityPackage exceeds the archive member budget.");
                                var name = (string)nameProperty.GetValue(entry);
                                if (name.StartsWith("./", StringComparison.Ordinal)) name = name.Substring(2);
                                var flag = (byte)flagProperty.GetValue(headerProperty.GetValue(entry));
                                if (flag == (byte)'5' && (name == "." || name == "")) continue;
                                name = name.TrimEnd('/');
                                if (!SafeArchivePath(name) || !visited.Add(name) || (flag != 0 && flag != '0' && flag != '5'))
                                    throw new InvalidDataException("Unsafe, duplicate or linked UnityPackage member.");
                                var size = (long)sizeProperty.GetValue(entry);
                                var directory = flag == '5';
                                var clean = createEntry.Invoke(null, new object[] { directory ? name + "/" : name });
                                sizeProperty.SetValue(clean, directory ? 0L : size);
                                if (!directory && name.EndsWith("/pathname", StringComparison.OrdinalIgnoreCase))
                                {
                                    if (size > 32768) throw new InvalidDataException("Invalid UnityPackage asset pathname.");
                                    using (var value = new MemoryStream())
                                    {
                                        input.CopyTo(value);
                                        var path = new UTF8Encoding(false, true).GetString(value.ToArray()).TrimEnd('\r', '\n');
                                        if (!SafeArchivePath(path) || !approved.Contains(path) || !assets.Add(path))
                                            throw new InvalidDataException($"UnityPackage asset targets changed since approval: {name} => {path}.");
                                        ImportAbsolutePath(path);
                                        value.Position = 0;
                                        putEntry.Invoke(output, new[] { clean });
                                        value.CopyTo(output);
                                    }
                                }
                                else
                                {
                                    putEntry.Invoke(output, new[] { clean });
                                    if (!directory) input.CopyTo(output);
                                }
                                closeEntry.Invoke(output, null);
                            }
                            if (!assets.SetEquals(approved)) throw new InvalidDataException("Approved UnityPackage assets are missing.");
                        }
                    }
                }
            }
            catch (Exception exception) when (RememberFailure(exception))
            {
                try { if (created) File.Delete(destination); }
                catch (Exception cleanup) when (cleanup is IOException || cleanup is UnauthorizedAccessException)
                {
                    failure.SourceException.Data["temporaryArchiveCleanupError"] = cleanup.Message;
                }
                failure.Throw();
            }
        }

        internal static string ImportAbsolutePath(string path)
        {
            if (path.StartsWith("Assets/", StringComparison.Ordinal))
                return SceneObjectCopyCore.ToAbsoluteAssetPath(path);
            if (!path.StartsWith("Packages/", StringComparison.Ordinal) || !SafeArchivePath(path))
                throw new InvalidDataException($"Invalid embedded package destination: {path}");
            var project = CheckpointPrepareTool.ProjectRoot();
            var absolute = Path.GetFullPath(Path.Combine(project, path));
            SceneObjectCopyCore.ValidateRecoveryDiskPath(absolute, project, allowAbsent: true);
            SceneObjectCopyCore.ValidateRecoveryDiskPath(absolute + ".meta", project, allowAbsent: true);
            return absolute;
        }

        private static List<string> ValidateExpectedAssetPaths(IEnumerable<string> expectedPaths)
        {
            var paths = new List<string>();
            var seen = new HashSet<string>(StringComparer.Ordinal);
            foreach (var rawPath in expectedPaths ?? Array.Empty<string>())
            {
                var assetPath = (rawPath ?? string.Empty).Replace("\\", "/").Trim();
                if (!SafeArchivePath(assetPath) || !seen.Add(assetPath))
                {
                    throw new InvalidOperationException($"expectedAssetPaths contains an invalid or duplicate path: {assetPath}");
                }
                paths.Add(assetPath);
            }
            var packagePaths = paths.Where(p => !p.StartsWith("Assets/", StringComparison.Ordinal)).ToList();
            if (packagePaths.Count > 0 && packagePaths.Count != paths.Count)
                throw new InvalidOperationException("Embedded package additions require a separate import from Assets writes.");
            foreach (var path in packagePaths)
            {
                var parts = path.Split('/');
                if (parts.Length < 2 || parts[0] != "Packages"
                    || !System.Text.RegularExpressions.Regex.IsMatch(parts[1], @"^[a-z0-9][a-z0-9._-]*$")
                    || parts[1].EndsWith(".json", StringComparison.Ordinal)
                    || !seen.Contains($"Packages/{parts[1]}/package.json"))
                    throw new InvalidOperationException($"Unapproved package destination without an embedded manifest: {path}");
                var target = ImportAbsolutePath(path);
                if (File.Exists(target) || File.Exists(target + ".meta"))
                    throw new InvalidOperationException($"Embedded package import would overwrite an existing file or metadata: {path}");
            }
            if (paths.Count == 0)
            {
                throw new InvalidOperationException(
                    "expectedAssetPaths must include at least one approved asset path so UnityPackage import can be verified.");
            }
            return paths;
        }

        private sealed class AssetReadbackException : InvalidOperationException
        {
            internal string AssetPath { get; }
            internal JObject Receipt { get; }

            internal AssetReadbackException(string assetPath, JObject receipt)
                : base((string)receipt["decision"]["summary"])
            {
                AssetPath = assetPath;
                Receipt = receipt;
            }
        }

        private static List<object> ReadExpectedAssets(IEnumerable<string> expectedPaths)
        {
            var paths = (expectedPaths ?? Array.Empty<string>()).ToList();
            if (paths.Count == 0)
            {
                throw new InvalidOperationException(
                    "expected asset path inventory is empty; UnityPackage import completion cannot be verified.");
            }
            var receipts = new List<object>();
            var failures = new List<JObject>();
            foreach (var assetPath in paths)
            {
                try { receipts.Add(ReadExpectedAsset(assetPath)); }
                catch (AssetReadbackException ex) { failures.Add(ex.Receipt); }
                catch (Exception ex)
                {
                    failures.Add(AssetReadbackEvidence.Failure(assetPath, () => ImportAbsolutePath(assetPath),
                        new JObject { ["exception"] = ex.ToString() }, "asset_readback_error"));
                }
            }
            if (failures.Count > 0)
            {
                var first = failures[0];
                if (failures.Count > 1)
                {
                    var facts = (JObject)first["facts"].DeepClone();
                    facts["exceptionItems"] = JArray.FromObject(failures);
                    first = AssetReadbackEvidence.Record(facts, (string)first["decision"]["code"],
                        $"{failures.Count} failed asset checks. First: {first["decision"]["summary"]}");
                }
                throw new AssetReadbackException((string)first["facts"]["assetPath"], first);
            }
            return receipts;
        }

        private static object ReadExpectedAsset(string assetPath)
        {
            var diskPath = ImportAbsolutePath(assetPath);
            if (!File.Exists(diskPath) && !(Directory.Exists(diskPath) && AssetDatabase.IsValidFolder(assetPath)))
                throw new AssetReadbackException(assetPath, AssetReadbackEvidence.Failure(assetPath, () => diskPath,
                    new JObject { ["loadAttempted"] = false, ["isValidFolder"] = AssetDatabase.IsValidFolder(assetPath) },
                    "asset_inventory_mismatch"));

            var assetType = AssetDatabase.GetMainAssetTypeAtPath(assetPath);
            var guid = (AssetDatabase.AssetPathToGUID(assetPath) ?? string.Empty).Trim().ToLowerInvariant();
            var asset = AssetReadbackEvidence.Load(assetPath, out var observation);
            if (asset == null || assetType == null || guid.Length != 32 || !IsLowerHex(guid))
            {
                observation["assetType"] = assetType?.FullName;
                observation["guid"] = guid;
                throw new AssetReadbackException(assetPath, AssetReadbackEvidence.Failure(assetPath, () => diskPath,
                    observation, asset == null ? "unity_asset_unloadable" : "asset_identity_incomplete"));
            }
            var row = new JObject { ["assetPath"] = assetPath, ["guid"] = guid,
                ["assetType"] = assetType.FullName ?? assetType.Name };
            if (observation["messages"]?.HasValues == true)
                row.Merge(AssetReadbackEvidence.Record(new JObject { ["assetPath"] = assetPath, ["unityReadback"] = observation },
                    "asset_loaded_with_messages", "Unity returned the asset and emitted diagnostics during loading."));
            return row;
        }

    }

    [InitializeOnLoad]
    [VRCForgeCommand(
        toolId: "vrc_refresh_asset_database",
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "When to use: refresh assets, reimport exact files, or restore a null ScriptedImporter reference using the current metadata hash and a bound script GUID. When not to use: reading state, editing source, replacing a non-null script reference, or guessing importer identities. Returns a pollable completion job.",
        UsesContinuation = true,
        ContinuationAction = "vrc_poll_job",
        ContinuationTimeoutSeconds = 300
    )]
    public static class AssetDatabaseRefreshTool
    {
        internal const bool SavesDirtyAssets = false;
        internal const string ToolName = "vrc_refresh_asset_database";
        internal const string AvatarTextureAssetsArgument = "avatarTextureAssets";
        internal static bool HasActiveWrite => !string.IsNullOrEmpty(UnityAsyncJobRegistry.GetActive(ToolName));
        private const double RefreshResponseGraceSeconds = 0.25d;
        private static bool refreshScheduled;
        private static double refreshNotBefore;
        private static string scheduledRequestId = string.Empty;
        private const string ResolveStateKey = "VRCForge.Refresh.PackageResolve";
        // Unity's Package Manager UI uses this native field for the manifest
        // request, which can legitimately differ from the resolved version.
        private static readonly System.Reflection.PropertyInfo ProjectDependencyEntry =
            typeof(UpmPackageInfo).GetProperty("projectDependenciesEntry",
                System.Reflection.BindingFlags.Instance | System.Reflection.BindingFlags.Public | System.Reflection.BindingFlags.NonPublic);
        private static double nextPackageReadback;

        static AssetDatabaseRefreshTool()
        {
            var jobId = UnityAsyncJobRegistry.GetActive(ToolName);
            if (string.IsNullOrEmpty(jobId))
            {
                return;
            }
            var current = UnityAsyncJobRegistry.Poll(jobId);
            var status = current?.Value<string>("status") ?? string.Empty;
            var operation = UnityAsyncJobRegistry.ReadOperation(jobId);
            if (status == "queued" || (status == "running" && operation?.Value<long?>("package_resolve_deadline") != null
                && !SessionState.GetBool(ResolveStateKey + ".RefreshIssued", false)))
            {
                refreshScheduled = true;
                refreshNotBefore = EditorApplication.timeSinceStartup + RefreshResponseGraceSeconds;
                scheduledRequestId = jobId;
                EditorApplication.update -= RunScheduledRefresh;
                EditorApplication.update += RunScheduledRefresh;
            }
            else if (status == "running")
            {
                EditorApplication.update -= TryCompleteScheduledRefresh;
                EditorApplication.update += TryCompleteScheduledRefresh;
            }
        }

        public class Parameters
        {
            [VRCForgeInput("Optional exact active Unity project root.", IsRequired = false)] public string projectPath { get; set; } = "";
            [VRCForgeInput("Request Package Manager resolution and verify the resolved dependency graph against packages registered in the Editor.", IsRequired = false)] public bool? resolvePackages { get; set; } = false;
            [VRCForgeInput("Bounded Package Manager resolve timeout in seconds.", IsRequired = false)] public int? packageResolveTimeoutSeconds { get; set; } = 120;
            [VRCForgeInput("Optional exact existing Assets files or embedded package C# scripts to force reimport. Requires GUID and matching importer. Cannot combine with resolvePackages.", IsRequired = false)]
            public ReimportAsset[] reimportAssets { get; set; }
        }

        public class ReimportAsset
        {
            [VRCForgeInput("Exact Assets file or embedded Packages/<packageId> C# script path. Package source, metadata and manifest must remain unchanged.", IsRequired = true)] public string assetPath { get; set; }
            [VRCForgeInput("Exact asset GUID.", IsRequired = true)] public string guid { get; set; }
            [VRCForgeInput("Exact registered override importer, or default importer when no override is set.", IsRequired = true)] public string expectedImporterType { get; set; }
            [VRCForgeInput("Optional exact restoration of a null ScriptedImporter reference on an Assets file. Requires current metadata hash and a bound MonoScript GUID.", IsRequired = false)] public ScriptedImporterReference restoreScriptedImporterReference { get; set; }
        }

        public class ScriptedImporterReference
        {
            [VRCForgeInput("GUID of the MonoScript whose loaded class is the registered importer.", IsRequired = true)] public string scriptGuid { get; set; }
            [VRCForgeInput("SHA256 of current metadata containing exactly one null script reference.", IsRequired = true)] public string expectedMetadataSha256 { get; set; }
        }

        private static JArray PrepareReimportAssets(JToken token, bool persisted = false)
        {
            if (token == null) return null;
            if (token.Type != JTokenType.Array || token.Count() < 1)
                throw new InvalidOperationException("reimportAssets must contain at least one item.");
            var root = CheckpointPrepareTool.ProjectRoot();
            var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            var result = new JArray();
            foreach (var item in token.Children<JObject>())
            {
                if (item.Properties().Any(property => property.Name != "assetPath" && property.Name != "guid"
                    && property.Name != "expectedImporterType" && property.Name != "restoreScriptedImporterReference"
                    && !(persisted && property.Name == "before")))
                    throw new InvalidOperationException("reimportAssets item contains an unknown field.");
                foreach (var key in new[] { "assetPath", "guid", "expectedImporterType" })
                    if (item[key]?.Type != JTokenType.String)
                        throw new InvalidOperationException($"reimportAssets {key} must be a string.");
                var path = item.Value<string>("assetPath") ?? string.Empty;
                var guid = (item.Value<string>("guid") ?? string.Empty).Trim().ToLowerInvariant();
                var expectedImporter = item.Value<string>("expectedImporterType");
                var packageScript = path.StartsWith("Packages/", StringComparison.Ordinal);
                if ((!path.StartsWith("Assets/", StringComparison.Ordinal) && !packageScript) || path.Contains("\\") || path.Contains("..")
                    || path.Contains(":") || path.Contains("//") || path.Contains("/./") || path.IndexOf('\0') >= 0
                    || path.EndsWith(".meta", StringComparison.OrdinalIgnoreCase) || (packageScript && !path.EndsWith(".cs", StringComparison.Ordinal))
                    || expectedImporter.Length < 1 || expectedImporter.Length > 512)
                    throw new InvalidOperationException("reimportAssets requires exact Assets files or embedded Packages C# script paths.");
                if (!seen.Add(path) || guid.Length != 32 || !IsLowerHex(guid))
                    throw new InvalidOperationException("reimportAssets contains a duplicate or invalid identity.");
                var absolute = Path.GetFullPath(Path.Combine(root, path.Replace('/', Path.DirectorySeparatorChar)));
                if (!absolute.StartsWith(Path.GetFullPath(root) + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase) || !File.Exists(absolute))
                    throw new InvalidOperationException($"reimportAssets source is unavailable: {path}");
                MaterialShaderTool.EnsureNoReparseBoundary(Path.GetFullPath(Path.Combine(root, packageScript ? "Packages" : "Assets")), absolute);
                EnsureOrdinarySource(absolute);
                var packageIdentity = ReadPackageScriptIdentity(root, path, absolute, guid);
                var actualGuid = (AssetDatabase.AssetPathToGUID(path) ?? string.Empty).Trim().ToLowerInvariant();
                var type = AssetDatabase.GetMainAssetTypeAtPath(path);
                var importer = AssetImporter.GetAtPath(path);
                var registered = AssetDatabase.GetImporterOverride(path) ?? AssetDatabase.GetDefaultImporter(path);
                var reference = ReadScriptedImporterReference(path, absolute, guid, registered, item["restoreScriptedImporterReference"], false, out _, out _);
                if (actualGuid != guid || type == null || registered == null || registered.FullName != expectedImporter
                    || !typeof(AssetImporter).IsAssignableFrom(registered)
                    || (reference == null ? importer == null || importer.GetType() != registered : importer != null))
                    throw new InvalidOperationException($"reimportAssets preflight identity failed: {path}");
                if (packageScript && (type != typeof(MonoScript) || !(importer is MonoImporter)))
                    throw new InvalidOperationException($"Embedded package reimport requires a MonoScript and its MonoImporter: {path}");
                if (persisted && (item["before"] is not JObject prior || prior.Value<string>("guid") != guid
                    || prior.Value<string>("assetType") != type.FullName
                    || prior.Value<string>("registeredImporterType") != expectedImporter
                    || !JToken.DeepEquals(prior["scriptedImporterReference"] as JObject, reference)
                    || !JToken.DeepEquals(prior["packageScriptIdentity"] as JObject, packageIdentity)))
                    throw new InvalidOperationException($"reimportAssets queued identity drifted: {path}");
                var prepared = new JObject { ["assetPath"] = path, ["guid"] = guid,
                    ["expectedImporterType"] = expectedImporter, ["before"] = persisted ? item["before"].DeepClone()
                        : new JObject { ["guid"] = actualGuid, ["assetType"] = type.FullName,
                            ["importerType"] = importer?.GetType().FullName, ["registeredImporterType"] = expectedImporter,
                            ["scriptedImporterReference"] = reference, ["packageScriptIdentity"] = packageIdentity } };
                if (reference != null) prepared["restoreScriptedImporterReference"] = item["restoreScriptedImporterReference"].DeepClone();
                result.Add(prepared);
            }
            if (result.Count != token.Count()) throw new InvalidOperationException("reimportAssets items must be objects.");
            return result;
        }

        private static string SourceSha256(string path)
        {
            using (var stream = File.Open(path, FileMode.Open, FileAccess.Read, FileShare.Read))
            using (var sha = SHA256.Create()) return BitConverter.ToString(sha.ComputeHash(stream)).Replace("-", string.Empty).ToLowerInvariant();
        }

        private static JObject ReadScriptedImporterReference(string path, string absolute, string assetGuid, Type registered,
            JToken request, bool restored, out byte[] original, out byte[] replacement)
        {
            original = null;
            replacement = null;
            if (request == null) return null;
            if (request is not JObject spec || spec["scriptGuid"]?.Type != JTokenType.String
                || spec["expectedMetadataSha256"]?.Type != JTokenType.String
                || !path.StartsWith("Assets/", StringComparison.Ordinal) || registered == null
                || !typeof(UnityEditor.AssetImporters.ScriptedImporter).IsAssignableFrom(registered)
                || AssetDatabase.GetImporterOverride(path) != null)
                throw new InvalidOperationException("Reference restoration requires an Assets file and its default ScriptedImporter.");
            var scriptGuid = spec.Value<string>("scriptGuid");
            var beforeHash = spec.Value<string>("expectedMetadataSha256");
            if (scriptGuid.Length != 32 || beforeHash.Length != 64 || !IsLowerHex(scriptGuid) || !IsLowerHex(beforeHash))
                throw new InvalidOperationException("Reference restoration identities are invalid.");
            var scriptPath = AssetDatabase.GUIDToAssetPath(scriptGuid);
            var script = AssetDatabase.LoadAssetAtPath<MonoScript>(scriptPath);
            if (script == null || script.GetClass() != registered || AssetDatabase.AssetPathToGUID(scriptPath) != scriptGuid)
                throw new InvalidOperationException("Reference restoration requires the exact bound MonoScript class.");
            original = ReadMetadataBytes(absolute + ".meta");
            if (!restored && BytesSha256(original) != beforeHash) throw new InvalidOperationException("Metadata hash changed.");
            var encoding = new UTF8Encoding(false, true);
            var text = encoding.GetString(original);
            var lines = text.Split('\n').Select(line => line.TrimEnd('\r')).ToArray();
            var nullLine = "  script: {instanceID: 0}";
            var restoredLine = "  script: {fileID: 11500000, guid: " + scriptGuid + ", type: 3}";
            if (lines.Count(line => line == "guid: " + assetGuid) != 1 || lines.Count(line => line == "ScriptedImporter:") != 1
                || lines.Count(line => line.StartsWith("  script:", StringComparison.Ordinal)) != 1
                || (restored ? !HasRestoredScriptReference(lines, scriptGuid) : !lines.Contains(nullLine)))
                throw new InvalidOperationException("Only an exact null ScriptedImporter reference may be restored.");
            if (!restored)
            {
                var match = System.Text.RegularExpressions.Regex.Match(text, @"(?m)^  script: \{instanceID: 0\}(?=\r?$)");
                if (!match.Success) throw new InvalidOperationException("The null reference is not an exact metadata line.");
                replacement = encoding.GetBytes(text.Substring(0, match.Index) + restoredLine + text.Substring(match.Index + match.Length));
            }
            return new JObject { ["scriptGuid"] = scriptGuid, ["scriptPath"] = scriptPath,
                ["scriptClass"] = registered.AssemblyQualifiedName };
        }

        private static bool HasRestoredScriptReference(string[] lines, string scriptGuid)
        {
            var reference = lines.Single(line => line.StartsWith("  script:", StringComparison.Ordinal));
            var body = reference.Substring("  script:".Length).Trim();
            if (!body.StartsWith("{", StringComparison.Ordinal) || !body.EndsWith("}", StringComparison.Ordinal)) return false;
            var fields = body.Substring(1, body.Length - 2).Split(',').Select(field =>
                string.Join(":", field.Split(':').Select(value => value.Trim()))).ToArray();
            return fields.Length == 3 && fields.Contains("fileID:11500000") && fields.Contains("type:3")
                && fields.Contains("guid:" + scriptGuid);
        }

        private static string BytesSha256(byte[] bytes)
        {
            using (var sha = SHA256.Create()) return BitConverter.ToString(sha.ComputeHash(bytes)).Replace("-", "").ToLowerInvariant();
        }

        private static byte[] ReadMetadataBytes(string path)
        {
            using (var stream = File.Open(path, FileMode.Open, FileAccess.Read, FileShare.Read))
            using (var reader = new BinaryReader(stream))
            {
                if (stream.Length < 1 || stream.Length > 65536) throw new InvalidOperationException("Metadata exceeds the restoration limit.");
                return reader.ReadBytes((int)stream.Length);
            }
        }

        private static void ReplaceMetadata(string path, byte[] bytes, string expectedHash)
        {
            var temporary = path + ".vrcforge-" + Guid.NewGuid().ToString("N") + ".tmp";
            var created = false;
            try
            {
                using (var stream = File.Open(temporary, FileMode.CreateNew, FileAccess.Write, FileShare.None))
                {
                    created = true;
                    stream.Write(bytes, 0, bytes.Length);
                }
                EnsureOrdinarySource(path.Substring(0, path.Length - 5));
                if (SourceSha256(path) != expectedHash) throw new InvalidOperationException("Metadata changed before atomic replacement.");
                File.Replace(temporary, path, null);
            }
            catch (Exception failure)
            {
                if (created && File.Exists(temporary))
                {
                    if (SourceSha256(temporary) != BytesSha256(bytes))
                        throw new IOException("Temporary metadata changed; preserved: " + temporary, failure);
                    File.Delete(temporary);
                }
                throw;
            }
        }

        private static string ReferenceWritesKey(string jobId) => ResolveStateKey + ".ReferenceWrites." + jobId;

        private static void RestoreScriptedImporterReferences(string jobId, JArray targets)
        {
            var written = new JArray();
            foreach (var item in targets)
            {
                var spec = item["restoreScriptedImporterReference"];
                if (spec == null) continue;
                var path = item.Value<string>("assetPath");
                var absolute = Path.Combine(CheckpointPrepareTool.ProjectRoot(), path);
                ReadScriptedImporterReference(path, absolute, item.Value<string>("guid"),
                    AssetDatabase.GetDefaultImporter(path), spec, false, out _, out var bytes);
                ReplaceMetadata(absolute + ".meta", bytes, spec.Value<string>("expectedMetadataSha256"));
                written.Add(path);
                SessionState.SetString(ReferenceWritesKey(jobId), written.ToString(Newtonsoft.Json.Formatting.None));
            }
        }

        private static JArray CaptureReferenceRollback(JArray targets)
        {
            var records = new JArray();
            foreach (var item in targets ?? new JArray())
            {
                if (item["restoreScriptedImporterReference"] is not JObject spec) continue;
                var path = item.Value<string>("assetPath");
                var absolute = Path.Combine(CheckpointPrepareTool.ProjectRoot(), path);
                ReadScriptedImporterReference(path, absolute, item.Value<string>("guid"), AssetDatabase.GetDefaultImporter(path),
                    spec, false, out var bytes, out var replacement);
                records.Add(new JObject { ["assetPath"] = path, ["originalBase64"] = Convert.ToBase64String(bytes),
                    ["beforeSha256"] = spec["expectedMetadataSha256"], ["restoredSha256"] = BytesSha256(replacement) });
            }
            // Private async operation storage survives domain reload; bytes are excluded from public job payloads.
            return records;
        }

        private static void FailRefresh(string jobId, string code, Exception failure)
        {
            var records = UnityAsyncJobRegistry.ReadOperation(jobId)?["reference_rollback"] as JArray;
            var written = JArray.Parse(SessionState.GetString(ReferenceWritesKey(jobId), "[]"));
            SessionState.EraseString(ReferenceWritesKey(jobId));
            var recovery = new JObject { ["metadataCompensated"] = true, ["checkpointRecoveryRequired"] = records != null && records.Count > 0 };
            var results = new JArray();
            foreach (var record in (records ?? new JArray()).Reverse())
            {
                var entry = new JObject { ["assetPath"] = record["assetPath"] };
                try
                {
                    var path = Path.Combine(CheckpointPrepareTool.ProjectRoot(), record.Value<string>("assetPath")) + ".meta";
                    var original = Convert.FromBase64String(record.Value<string>("originalBase64"));
                    var current = SourceSha256(path);
                    if (current != record.Value<string>("beforeSha256"))
                    {
                        if (current != record.Value<string>("restoredSha256") || !written.Values<string>().Contains(record.Value<string>("assetPath")))
                            throw new InvalidOperationException("Metadata is not an exact job-owned write; preserved for checkpoint recovery.");
                        if (BytesSha256(original) != record.Value<string>("beforeSha256")) throw new InvalidOperationException("Rollback bytes failed verification.");
                        ReplaceMetadata(path, original, current);
                        current = SourceSha256(path);
                    }
                    entry["metadataSha256"] = current;
                    entry["restoredOriginal"] = entry.Value<string>("metadataSha256") == record.Value<string>("beforeSha256");
                    if (!entry.Value<bool>("restoredOriginal")) throw new InvalidOperationException("Metadata compensation readback failed.");
                }
                catch (Exception error) { recovery["metadataCompensated"] = false; entry["error"] = error.Message; }
                results.Add(entry);
            }
            recovery["files"] = results;
            UnityAsyncJobRegistry.Fail(jobId, code, failure.Message, false, () =>
            {
                var snapshot = ReadSnapshot();
                if (records != null && records.Count > 0) snapshot["referenceRestorationRecovery"] = recovery;
                return snapshot;
            });
        }

        private static JObject ReadPackageScriptIdentity(string root, string path, string absolute, string guid)
        {
            if (!path.StartsWith("Packages/", StringComparison.Ordinal)) return null;
            var parts = path.Split('/');
            if (parts.Length < 3 || !path.EndsWith(".cs", StringComparison.Ordinal))
                throw new InvalidOperationException("Only C# scripts in physical embedded packages can be reimported.");
            var manifest = Path.Combine(root, "Packages", parts[1], "package.json");
            if ((File.GetAttributes(manifest) & FileAttributes.Directory) != 0)
                throw new InvalidOperationException("Embedded package manifest must be an ordinary file.");
            JObject package;
            using (var stream = File.Open(manifest, FileMode.Open, FileAccess.Read, FileShare.Read))
            {
                if (stream.Length < 1 || stream.Length > 65536)
                    throw new InvalidOperationException("Embedded package manifest must contain 1..65536 bytes.");
                using (var reader = new StreamReader(stream)) package = JObject.Parse(reader.ReadToEnd());
            }
            if (package["name"]?.Type != JTokenType.String || package.Value<string>("name") != parts[1])
                throw new InvalidOperationException("Embedded package manifest name must match its project directory.");
            var guidLines = File.ReadLines(absolute + ".meta").Where(line => line.StartsWith("guid:", StringComparison.Ordinal)).ToArray();
            if (guidLines.Length != 1 || !string.Equals(guidLines[0].Substring(5).Trim(), guid, StringComparison.OrdinalIgnoreCase))
                throw new InvalidOperationException("Embedded script metadata no longer names the requested asset GUID.");
            return new JObject { ["packageName"] = parts[1], ["packageVersion"] = package["version"]?.DeepClone() };
        }

        private static void EnsureOrdinarySource(string path)
        {
            foreach (var file in new[] { path, path + ".meta" })
                if (!File.Exists(file) || (File.GetAttributes(file) & FileAttributes.Directory) != 0)
                    throw new InvalidOperationException("Reimport source and metadata must be ordinary files.");
        }

        private static JArray PrepareAvatarTextureAssets(JToken token, bool imported = false)
        {
            if (token == null) return null;
            if (!(token is JArray paths) || paths.Count == 0)
                throw new InvalidOperationException("avatarTextureAssets requires exact newly imported PNG or JPEG paths.");

            var assetsRoot = Path.GetFullPath(Path.Combine(CheckpointPrepareTool.ProjectRoot(), "Assets"));
            var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            foreach (var item in paths)
            {
                var path = item.Type == JTokenType.String ? item.Value<string>() : null;
                if (string.IsNullOrEmpty(path) || !path.StartsWith("Assets/", StringComparison.Ordinal)
                    || path.Contains("\\") || path.Contains(":")
                    || path.Split('/').Any(segment => segment.Length == 0
                        || segment.EndsWith(".", StringComparison.Ordinal)
                        || segment.EndsWith(" ", StringComparison.Ordinal)
                        || segment.IndexOfAny(Path.GetInvalidFileNameChars()) >= 0)
                    || !seen.Add(path))
                    throw new InvalidOperationException("avatarTextureAssets requires unique canonical paths under Assets.");

                var extension = Path.GetExtension(path).ToLowerInvariant();
                if (extension != ".png" && extension != ".jpg" && extension != ".jpeg")
                    throw new InvalidOperationException($"Avatar texture must be a PNG or JPEG: {path}");
                var absolute = Path.GetFullPath(Path.Combine(assetsRoot, path.Substring("Assets/".Length)));
                if (!File.Exists(absolute))
                    throw new InvalidOperationException($"New avatar texture file is unavailable: {path}");
                MaterialShaderTool.EnsureNoReparseBoundary(assetsRoot, absolute);
                if (imported || File.Exists(absolute + ".meta"))
                    EnsureOrdinarySource(absolute);
            }
            return (JArray)paths.DeepClone();
        }

        private static JArray ConfigureImportedAvatarTextures(JArray paths)
        {
            var importers = new List<TextureImporter>(paths.Count);
            foreach (var path in PrepareAvatarTextureAssets(paths, imported: true).Values<string>())
            {
                if (!(AssetImporter.GetAtPath(path) is TextureImporter importer)
                    || AssetDatabase.LoadAssetAtPath<UnityEngine.Texture2D>(path) == null)
                    throw new InvalidOperationException($"New avatar texture did not import as Texture2D: {path}");
                importers.Add(importer);
            }

            foreach (var importer in importers)
            {
                if (!importer.mipmapEnabled || importer.streamingMipmaps) continue;
                importer.streamingMipmaps = true;
                importer.SaveAndReimport();
            }

            var readback = new JArray();
            foreach (var path in paths.Values<string>())
            {
                var importer = AssetImporter.GetAtPath(path) as TextureImporter;
                var texture = AssetDatabase.LoadAssetAtPath<UnityEngine.Texture2D>(path);
                if (importer == null || texture == null || (importer.mipmapEnabled && !importer.streamingMipmaps)
                    || (texture.mipmapCount > 1 && !texture.streamingMipmaps))
                    throw new InvalidOperationException($"Avatar texture mipmap streaming readback failed: {path}");
                readback.Add(new JObject
                {
                    ["assetPath"] = path,
                    ["mipmapEnabled"] = importer.mipmapEnabled,
                    ["streamingMipmaps"] = importer.streamingMipmaps,
                    ["mipmapCount"] = texture.mipmapCount,
                });
            }
            return readback;
        }

        private static bool IsLowerHex(string value)
        {
            foreach (var c in value) if (!(c >= '0' && c <= '9') && !(c >= 'a' && c <= 'f')) return false;
            return true;
        }

        private static JArray ReadReimportResults(JArray targets)
        {
            var results = new JArray();
            foreach (var item in targets ?? new JArray())
            {
                var path = item.Value<string>("assetPath");
                var absolute = Path.GetFullPath(Path.Combine(CheckpointPrepareTool.ProjectRoot(), path.Replace('/', Path.DirectorySeparatorChar)));
                var type = AssetDatabase.GetMainAssetTypeAtPath(path);
                var guid = (AssetDatabase.AssetPathToGUID(path) ?? string.Empty).Trim().ToLowerInvariant();
                MaterialShaderTool.EnsureNoReparseBoundary(Path.GetFullPath(Path.Combine(CheckpointPrepareTool.ProjectRoot(), path.StartsWith("Packages/", StringComparison.Ordinal) ? "Packages" : "Assets")), absolute);
                EnsureOrdinarySource(absolute);
                var packageIdentity = ReadPackageScriptIdentity(CheckpointPrepareTool.ProjectRoot(), path, absolute, guid);
                var importer = AssetImporter.GetAtPath(path);
                var registered = AssetDatabase.GetImporterOverride(path) ?? AssetDatabase.GetDefaultImporter(path);
                var reference = ReadScriptedImporterReference(path, absolute, guid, registered, item["restoreScriptedImporterReference"], true, out _, out _);
                if (reference != null && (item["before"]?["scriptedImporterReference"] is not JObject priorReference
                    || !JToken.DeepEquals(priorReference, reference)))
                    throw new InvalidOperationException("Restored script identity changed after native import.");
                if (guid != item.Value<string>("guid") || type == null || importer == null
                    || item["before"] == null || item["before"]["guid"]?.Value<string>() != guid
                    || item["before"]["assetType"]?.Value<string>() != type.FullName
                    || !JToken.DeepEquals(item["before"]["packageScriptIdentity"] as JObject, packageIdentity)
                    || registered == null || registered.FullName != item.Value<string>("expectedImporterType")
                    || item.Value<string>("expectedImporterType") != importer.GetType().FullName)
                    throw new InvalidOperationException($"reimportAssets readback verification failed: {path}");
                results.Add(new JObject { ["assetPath"] = path, ["before"] = item["before"], ["after"] = new JObject { ["guid"] = guid, ["assetType"] = type.FullName, ["importerType"] = importer.GetType().FullName, ["registeredImporterType"] = registered.FullName, ["scriptedImporterReference"] = reference, ["packageScriptIdentity"] = packageIdentity } });
            }
            return results;
        }

        public static object HandleCommand(JObject @params)
        {
            try
            {
                CheckpointPrepareTool.ValidateProject(@params);
                CheckpointPrepareTool.EnsureEditorReady();
                var reimportAssets = PrepareReimportAssets(@params?["reimportAssets"]);
                var avatarTextureAssets = PrepareAvatarTextureAssets(@params?[AvatarTextureAssetsArgument]);
                var resolvePackages = @params?["resolvePackages"]?.Value<bool?>() ?? false;
                if (resolvePackages && reimportAssets != null)
                    throw new InvalidOperationException("resolvePackages cannot be combined with reimportAssets.");
                if (avatarTextureAssets != null && (resolvePackages || reimportAssets != null))
                    throw new InvalidOperationException("avatarTextureAssets requires a loose import refresh.");
                var packageResolveTimeoutSeconds = Math.Max(
                    5,
                    Math.Min(@params?["packageResolveTimeoutSeconds"]?.Value<int?>() ?? 120, 300));
                var existingJobId = UnityAsyncJobRegistry.GetActive(ToolName);
                if (!string.IsNullOrEmpty(existingJobId))
                {
                    return VRCForgeToolResult.RejectedBeforeMutation(
                        "asset_database_refresh_already_running",
                        "Another AssetDatabase refresh job is already active.",
                        "unity_asset_database",
                        "refresh_precondition",
                        true,
                        new { job_id = existingJobId });
                }

                var refreshBefore = ReadSnapshot();
                refreshBefore["observedAtUtc"] = DateTime.UtcNow.ToString("O");
                var job = UnityAsyncJobRegistry.Create(
                    ToolName,
                    CheckpointPrepareTool.ProjectRoot(),
                    refreshBefore,
                    new JObject
                    {
                        ["resolve_packages"] = resolvePackages,
                        ["package_resolve_timeout_seconds"] = packageResolveTimeoutSeconds,
                        ["package_resolve_deadline"] = resolvePackages ? DateTime.UtcNow.AddSeconds(packageResolveTimeoutSeconds).Ticks : (long?)null,
                        ["reimport_assets"] = reimportAssets,
                        ["avatar_texture_assets"] = avatarTextureAssets,
                        ["reference_rollback"] = CaptureReferenceRollback(reimportAssets),
                    },
                    TimeSpan.FromSeconds(300));
                var jobId = job.Value<string>("job_id");
                UnityAsyncJobRegistry.SetActive(ToolName, jobId);
                if (resolvePackages)
                {
                    nextPackageReadback = 0;
                    SessionState.EraseString(ResolveStateKey);
                    SessionState.SetBool(ResolveStateKey + ".RefreshIssued", false);
                }
                refreshScheduled = true;
                refreshNotBefore = EditorApplication.timeSinceStartup + RefreshResponseGraceSeconds;
                scheduledRequestId = jobId;
                EditorApplication.update -= RunScheduledRefresh;
                EditorApplication.update += RunScheduledRefresh;

                var scheduled = new
                {
                    status = "scheduled",
                    completionKnown = false,
                    verificationTool = "vrc_get_compile_errors"
                };
                job["requestId"] = jobId;
                job["projectPath"] = CheckpointPrepareTool.ProjectRoot();
                job["packageResolve"] = new JObject { ["requested"] = resolvePackages, ["completed"] = false, ["status"] = resolvePackages ? "queued" : "not_requested" };
                job["scheduledStatus"] = scheduled.status;
                job["completionKnown"] = scheduled.completionKnown;
                job["verificationTool"] = scheduled.verificationTool;
                return VRCForgeToolResult.Waiting(
                    "Scheduled a Unity AssetDatabase refresh after the tool response is released.",
                    RefreshResponseGraceSeconds,
                    job);
            }
            catch (Exception ex)
            {
                return VRCForgeToolResult.FailedWithException($"AssetDatabase refresh failed: {ex.Message}", ex);
            }
        }

        private static void RunScheduledRefresh()
        {
            if (!refreshScheduled || EditorApplication.timeSinceStartup < refreshNotBefore)
            {
                return;
            }

            EditorApplication.update -= RunScheduledRefresh;
            var requestId = scheduledRequestId;
            refreshScheduled = false;
            refreshNotBefore = 0d;
            scheduledRequestId = string.Empty;
            try
            {
                UnityAsyncJobRegistry.MarkRunning(requestId);
                // A refresh may compile and domain-reload this same Core. It must
                // therefore run only after the MCP response has been released;
                // otherwise the caller and Unity can wait on each other forever.
                var operation = UnityAsyncJobRegistry.ReadOperation(requestId);
                if (operation?.Value<bool>("resolve_packages") == true)
                {
                    if (SessionState.GetString(ResolveStateKey, "") != requestId)
                    {
                        var manifestPath = Path.Combine(CheckpointPrepareTool.ProjectRoot(), "Packages", "manifest.json");
                        SessionState.SetString(ResolveStateKey + ".Manifest", JObject.Parse(File.ReadAllText(manifestPath)).ToString(Newtonsoft.Json.Formatting.None));
                        SessionState.SetString(ResolveStateKey, requestId);
                        Client.Resolve();
                    }
                    SessionState.SetBool(ResolveStateKey + ".RefreshIssued", true);
                }
                var reimportAssets = operation?["reimport_assets"] as JArray;
                if (reimportAssets != null)
                {
                    var checkedTargets = PrepareReimportAssets(reimportAssets, true);
                    RestoreScriptedImporterReferences(requestId, checkedTargets);
                    foreach (var item in checkedTargets)
                        AssetDatabase.ImportAsset(item.Value<string>("assetPath"), ImportAssetOptions.ForceUpdate | ImportAssetOptions.ForceSynchronousImport);
                }
                else
                {
                    AssetDatabase.Refresh();
                }
                UnityEngine.Debug.Log($"[VRCForge] AssetDatabase refresh returned; checking Editor state ({requestId}).");
                EditorApplication.update -= TryCompleteScheduledRefresh;
                EditorApplication.update += TryCompleteScheduledRefresh;
            }
            catch (Exception ex)
            {
                FailRefresh(requestId, "asset_database_refresh_failed", ex);
                UnityEngine.Debug.LogError(
                    $"[VRCForge] Scheduled AssetDatabase refresh failed ({requestId}): "
                    + $"{ex.GetType().FullName}: {ex.Message}\n{ex.StackTrace}");
            }
        }

        // Resolve() has no handle, and Unity emits no registration event for
        // a no-op. Read the currently registered graph after submission,
        // without issuing a second, potentially overlapping Client operation.
        private static JObject ReadPackageResolution(string jobId)
        {
            var readback = new JObject
            {
                ["requested"] = true, ["completed"] = false, ["status"] = "awaiting_registration",
                ["verificationBasis"] = "manifest_and_registered_dependency_graph", ["nativeRequestCompletionKnown"] = false,
            };
            if (SessionState.GetString(ResolveStateKey, "") != jobId)
            {
                readback["status"] = "unverified";
                return readback;
            }
            try
            {
                var packageRoot = Path.Combine(CheckpointPrepareTool.ProjectRoot(), "Packages");
                var manifest = JObject.Parse(File.ReadAllText(Path.Combine(packageRoot, "manifest.json")));
                var dependencies = manifest["dependencies"] as JObject ?? new JObject();
                var packages = UpmPackageInfo.GetAllRegisteredPackages();
                if (packages == null) throw new InvalidOperationException("UPM did not return its registered package graph.");
                var registered = packages.ToDictionary(p => p.name, StringComparer.Ordinal);
                var mismatched = new JArray();
                foreach (var dependency in dependencies.Properties())
                {
                    registered.TryGetValue(dependency.Name, out var package);
                    if (package?.source == PackageSource.Embedded) continue;
                    var entry = package == null ? null : ProjectDependencyEntry?.GetValue(package) as string;
                    var request = dependency.Value.Value<string>();
                    var matches = string.IsNullOrEmpty(entry) ? package?.packageId == dependency.Name + "@" + request : entry == request;
                    if (package == null || !package.isDirectDependency || !matches) mismatched.Add(dependency.Name);
                }
                foreach (var package in packages)
                    if (package.isDirectDependency && package.source != PackageSource.Embedded && dependencies.Property(package.name) == null)
                        mismatched.Add(package.name);

                var expected = new HashSet<string>(StringComparer.Ordinal);
                var pending = new Stack<string>(dependencies.Properties().Select(p => p.Name)
                    .Concat(packages.Where(p => p.source == PackageSource.Embedded).Select(p => p.name)));
                var errors = new JArray();
                while (pending.Count > 0)
                {
                    var name = pending.Pop();
                    if (!expected.Add(name) || !registered.TryGetValue(name, out var package)) continue;
                    foreach (var error in package.errors ?? Array.Empty<Error>()) errors.Add(name + ": " + error.message);
                    foreach (var dependency in package.resolvedDependencies)
                    {
                        pending.Push(dependency.name);
                        if (registered.TryGetValue(dependency.name, out var target) && target.version != dependency.version)
                            errors.Add(name + ": registered version differs from UPM's resolved dependency " + dependency.name);
                    }
                    if (package.source == PackageSource.Local || package.source == PackageSource.Embedded)
                    {
                        var disk = JObject.Parse(File.ReadAllText(Path.Combine(package.resolvedPath, "package.json")));
                        var declared = new JObject(package.dependencies.Select(d => new JProperty(d.name, d.version)));
                        if (!JToken.DeepEquals(disk["dependencies"] ?? new JObject(), declared))
                            errors.Add(name + ": local package dependencies differ from UPM's declaration");
                    }
                }
                var missing = new JArray(expected.Except(registered.Keys).OrderBy(id => id, StringComparer.Ordinal));
                var extra = new JArray(registered.Keys.Except(expected).OrderBy(id => id, StringComparer.Ordinal));
                var beforeManifest = SessionState.GetString(ResolveStateKey + ".Manifest", "");
                var manifestUnchanged = !string.IsNullOrEmpty(beforeManifest) && JToken.DeepEquals(JObject.Parse(beforeManifest), manifest);
                readback["manifestUnchanged"] = manifestUnchanged;
                readback["manifestDependencyCount"] = dependencies.Count;
                readback["mismatchedManifestDependencies"] = mismatched;
                readback["expectedCount"] = expected.Count;
                readback["registeredCount"] = registered.Count;
                readback["missing"] = missing;
                readback["extra"] = extra;
                readback["errors"] = errors;
                if (manifestUnchanged && mismatched.Count == 0 && missing.Count == 0 && extra.Count == 0 && errors.Count == 0)
                {
                    readback["status"] = "verified";
                    readback["completed"] = true;
                }
            }
            catch (Exception exception)
            {
                readback["graphError"] = exception.Message;
            }
            return readback;
        }

        private static void TryCompleteScheduledRefresh()
        {
            EditorApplication.update -= TryCompleteScheduledRefresh;
            var jobId = UnityAsyncJobRegistry.GetActive(ToolName);
            if (string.IsNullOrEmpty(jobId))
            {
                return;
            }
            var current = UnityAsyncJobRegistry.Poll(jobId);
            if (current == null || current.Value<string>("status") == "expired")
            {
                UnityAsyncJobRegistry.ClearActive(ToolName, jobId);
                return;
            }
            if (EditorApplication.isCompiling || EditorApplication.isUpdating)
            {
                EditorApplication.update += TryCompleteScheduledRefresh;
                return;
            }
            var operation = UnityAsyncJobRegistry.ReadOperation(jobId);
            var reimportAssets = operation?["reimport_assets"] as JArray;
            var avatarTextureAssets = operation?["avatar_texture_assets"] as JArray;
            try
            {
                if (avatarTextureAssets == null)
                {
                    var resolveRequested = operation?.Value<bool>("resolve_packages") == true;
                    if (resolveRequested && EditorApplication.timeSinceStartup < nextPackageReadback)
                    {
                        EditorApplication.update += TryCompleteScheduledRefresh;
                        return;
                    }
                    var resolve = resolveRequested ? ReadPackageResolution(jobId) : null;
                    if (resolve != null && !resolve.Value<bool>("completed"))
                    {
                        if (resolve.Value<string>("status") == "awaiting_registration" &&
                            DateTime.UtcNow.Ticks < operation.Value<long?>("package_resolve_deadline"))
                        {
                            nextPackageReadback = EditorApplication.timeSinceStartup + 0.5;
                            EditorApplication.update += TryCompleteScheduledRefresh;
                            return;
                        }
                        UnityAsyncJobRegistry.Fail(jobId, "package_resolution_unverified",
                            "Refresh returned, but the resolved package graph could not be confirmed in the Editor. See the package readback.", false, () =>
                            {
                                var snapshot = ReadSnapshot();
                                snapshot["packageResolve"] = resolve;
                                return snapshot;
                            });
                        return;
                    }
                    UnityAsyncJobRegistry.Complete(jobId, () =>
                    {
                        var snapshot = ReadSnapshot(reimportAssets);
                        if (resolve != null) snapshot["packageResolve"] = resolve;
                        return snapshot;
                    });
                    SessionState.EraseString(ReferenceWritesKey(jobId));
                }
                else
                {
                    var readback = ConfigureImportedAvatarTextures(avatarTextureAssets);
                    UnityAsyncJobRegistry.Complete(jobId, () =>
                    {
                        var snapshot = ReadSnapshot();
                        snapshot["avatarTextureReadback"] = readback;
                        return snapshot;
                    });
                }
            }
            catch (Exception ex)
            {
                FailRefresh(jobId, avatarTextureAssets == null
                    ? "asset_database_reimport_readback_failed" : "avatar_texture_import_readback_failed", ex);
            }
        }

        internal static JObject ReadSnapshot() { return ReadSnapshot(null); }

        internal static JObject ReadSnapshot(JArray reimportAssets)
        {
            var snapshot = new JObject
            {
                ["project_path"] = CheckpointPrepareTool.ProjectRoot(),
                ["is_compiling"] = EditorApplication.isCompiling,
                ["is_updating"] = EditorApplication.isUpdating,
                ["asset_path_count"] = (AssetDatabase.GetAllAssetPaths() ?? Array.Empty<string>()).Length,
                ["compile"] = CompileErrorMonitor.ReadCoreInfoSnapshot(120),
            };
            if (reimportAssets != null) snapshot["reimportResults"] = ReadReimportResults(reimportAssets);
            return snapshot;
        }
    }
}
