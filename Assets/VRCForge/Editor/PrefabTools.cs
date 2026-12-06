using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Security.Cryptography;
using System.Text;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEngine;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    [VRCForgeCommand(
        toolId: "vrc_restore_safe_backup",
        PreviewMode = VRCForgePreviewMode.RestoreBackup,
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "Preview or restore files from a VRCForge-created backup snapshot with project identity and overwrite checks."
    )]
    public static class PrefabTools
    {
        public const string RestoreSafeBackupToolName = "vrc_restore_safe_backup";
        public const string DefaultBackupRoot = "Library/VRCForge/Backups";

        public class RestoreSafeBackupParameters
        {
            [VRCForgeInput("Absolute or project-relative path to a VRCForge backup folder.", IsRequired = false)]
            public string backupPath { get; set; } = "";

            [VRCForgeInput("Backup id under backupRoot. Used when backupPath is empty.", IsRequired = false)]
            public string backupId { get; set; } = "";

            [VRCForgeInput("Project-relative or absolute folder containing backup snapshots.", IsRequired = false)]
            public string backupRoot { get; set; } = DefaultBackupRoot;

            [VRCForgeInput("Optional subset of asset paths to restore from the manifest.", IsRequired = false)]
            public List<string> assetPaths { get; set; } = new List<string>();

            [VRCForgeInput("Return the planned changes without copying files.", IsRequired = false)]
            public bool? preview { get; set; } = true;

            [VRCForgeInput("Allow restore when the project identity does not match the backup manifest.", IsRequired = false)]
            public bool? allowProjectMismatch { get; set; } = false;

            [VRCForgeInput("Allow overwriting files that changed since the backup was created.", IsRequired = false)]
            public bool? allowOverwriteChanged { get; set; } = false;

            [VRCForgeInput("Refresh the Unity AssetDatabase after files are restored.", IsRequired = false)]
            public bool? refreshAssets { get; set; } = true;
        }

        public static object HandleCommand(JObject @params)
        {
            var parameters = (@params ?? new JObject()).ToObject<RestoreSafeBackupParameters>()
                ?? new RestoreSafeBackupParameters();

            try
            {
                var payload = PreviewOrRestore(parameters);
                var action = payload.confirmed ? "Restored" : "Previewed";
                return VRCForgeToolResult.Completed(
                    $"{action} safe backup '{payload.backup_id}': {payload.summary.restoredCount} restored, {payload.summary.skippedCount} skipped.",
                    payload);
            }
            catch (RestoreSelectionException ex)
            {
                return VRCForgeToolResult.FailedWithCode(ex.Code, ex.Message, ex.Details);
            }
            catch (RestoreTransactionException ex)
            {
                if (ex.Payload.rollback_verified)
                    return VRCForgeToolResult.Failed($"Safe backup restore failed and was rolled back: {ex.Message}",
                        new { result = ex.Payload, commitState = "rolled_back", commitStateKnown = true,
                            committed = false, restored = true, checkpointRecoveryRequired = false, cleanupRequired = false });
                return VRCForgeToolResult.Failed($"Safe backup restore failed: {ex.Message}", ex.Payload);
            }
            catch (Exception ex)
            {
                return VRCForgeToolResult.FailedWithException($"Safe backup restore failed: {ex.Message}\n{ex.StackTrace}", ex);
            }
        }

        private static RestorePayload PreviewOrRestore(RestoreSafeBackupParameters parameters)
        {
            var projectRoot = GetProjectRoot();
            var backupPath = ResolveBackupPath(parameters, projectRoot);
            var manifestPath = Path.Combine(backupPath, "backup.json").Replace("\\", "/");
            if (!File.Exists(manifestPath))
            {
                throw new InvalidOperationException($"VRCForge backup manifest was not found: {manifestPath}");
            }

            var manifest = JObject.Parse(File.ReadAllText(manifestPath, Encoding.UTF8));
            if (!string.Equals((string)manifest["type"], "vrcforge_safe_backup", StringComparison.OrdinalIgnoreCase))
            {
                throw new InvalidOperationException("Backup manifest is not a VRCForge safe backup.");
            }

            var warnings = new List<string>();
            var skipped = new List<RestoreSkippedItem>();
            var planned = new List<RestorePlanItem>();
            var restored = new List<RestorePlanItem>();
            var identity = manifest["project_identity"];
            var storedRoot = (string)identity?["project_root"];
            var projectMatches = string.IsNullOrWhiteSpace(storedRoot)
                ? string.Equals((string)identity?["project_root_hash"], StableHash(projectRoot.Replace("\\", "/").ToLowerInvariant()), StringComparison.OrdinalIgnoreCase)
                : Path.IsPathRooted(storedRoot) && string.Equals(Path.GetFullPath(storedRoot).TrimEnd('/', '\\'), Path.GetFullPath(projectRoot).TrimEnd('/', '\\'),
                    Path.DirectorySeparatorChar == '\\' ? StringComparison.OrdinalIgnoreCase : StringComparison.Ordinal);

            if (!projectMatches)
            {
                var message = "Backup project identity does not match the currently open Unity project.";
                warnings.Add(message);
                if (!(parameters.allowProjectMismatch ?? false))
                {
                    throw new InvalidOperationException(message + " Re-run with allowProjectMismatch=true only after manual review.");
                }
            }

            var requestedPaths = parameters.assetPaths ?? new List<string>();
            var invalidIndices = Enumerable.Range(0, requestedPaths.Count)
                .Where(index => string.IsNullOrWhiteSpace(requestedPaths[index])).ToArray();
            if (invalidIndices.Length > 0)
                throw new RestoreSelectionException("backup_asset_selection_invalid", "assetPaths contains a blank or null path; it cannot mean restore all.",
                    new { ok = false, invalidAssetPathIndices = invalidIndices, backupPath, manifestPath,
                        mutationStarted = false, committed = false, commitState = "not_started",
                        nextAction = "Replace every blank/null assetPaths entry with an exact path from vrcforge_preview_restore_backup. Omit assetPaths only when restoring the entire backup is intended, then preview before restoring. No requested file was restored." });
            var requestedSubset = new HashSet<string>(requestedPaths.Select(NormalizeRequestedAssetPath), StringComparer.OrdinalIgnoreCase);
            var files = manifest["files"] as JArray ?? new JArray();
            if (requestedSubset.Count > 0)
            {
                var available = files.OfType<JObject>().Select(file =>
                {
                    return TryNormalizeManifestRelativePath((string)file["project_relative_path"], out var path, out _)
                        && (path.StartsWith("Assets/", StringComparison.OrdinalIgnoreCase) || path.Equals("Assets", StringComparison.OrdinalIgnoreCase))
                        ? path : null;
                }).Where(path => path != null).Distinct(StringComparer.OrdinalIgnoreCase).ToArray();
                var missing = requestedSubset.Where(requested => !available.Any(path => ShouldRestore(path,
                    new HashSet<string>(new[] { requested }, StringComparer.OrdinalIgnoreCase)))).ToArray();
                if (missing.Length > 0)
                    throw new RestoreSelectionException("backup_asset_selection_missing", "Requested asset path(s) are not present in this backup: " + string.Join(", ", missing),
                        new { ok = false, missingAssetPaths = missing, availableAssetPaths = available.Take(50).ToArray(),
                            availableAssetPathCount = available.Length, backupPath, manifestPath,
                            mutationStarted = false, committed = false, commitState = "not_started",
                            nextAction = "Use vrcforge_preview_restore_backup with this backupPath and without assetPaths to inspect its entries. Choose exact paths from this backup or select the correct backup, then preview the corrected subset before restoring. No requested file was restored." });
            }
            foreach (var file in files.OfType<JObject>())
            {
                var rawRelativePath = (string)file["project_relative_path"] ?? "";
                var rawBackupRelativePath = (string)file["backup_relative_path"] ?? "";
                var originalSha = ((string)file["sha256"] ?? "").Trim();
                var relativePathOk = TryNormalizeManifestRelativePath(rawRelativePath, out var relativePath, out var relativePathError);
                var backupRelativePathOk = TryNormalizeManifestRelativePath(rawBackupRelativePath, out var backupRelativePath, out var backupRelativePathError);
                if (!relativePathOk || !backupRelativePathOk)
                {
                    skipped.Add(new RestoreSkippedItem
                    {
                        project_relative_path = NormalizeAssetPath(rawRelativePath),
                        reason = !string.IsNullOrWhiteSpace(relativePathError)
                            ? relativePathError
                            : !string.IsNullOrWhiteSpace(backupRelativePathError)
                                ? backupRelativePathError
                                : "Manifest entry is missing project_relative_path or backup_relative_path."
                    });
                    continue;
                }

                if (!ShouldRestore(relativePath, requestedSubset))
                {
                    continue;
                }

                if (!relativePath.StartsWith("Assets/", StringComparison.OrdinalIgnoreCase)
                    && !string.Equals(relativePath, "Assets", StringComparison.OrdinalIgnoreCase))
                {
                    skipped.Add(new RestoreSkippedItem
                    {
                        project_relative_path = relativePath,
                        reason = "Only Assets/ files can be restored by this tool."
                    });
                    continue;
                }

                var backupFilePath = ResolveContainedPath(backupPath, backupRelativePath, "Backup file");
                var targetPath = ResolveContainedPath(projectRoot, relativePath, "Restore target");
                EnsureInsideProject(projectRoot, targetPath);

                if (!File.Exists(backupFilePath))
                {
                    throw new RestoreSelectionException("backup_snapshot_source_missing", "Backup snapshot source is missing for '" + relativePath + "': " + backupFilePath,
                        new { ok = false, missingSnapshotAssetPaths = new[] { relativePath }, missingSnapshotFiles = new[] { backupFilePath },
                            backupPath, manifestPath, mutationStarted = false, committed = false, commitState = "not_started",
                            nextAction = "The backup manifest names this asset but its snapshot file is absent. Select an intact backup or restore the original snapshot file from a trusted copy, then preview again. Do not substitute the current project file for missing snapshot data. No requested file was restored." });
                }

                var backupSha = VerifyBackupIntegrity(backupFilePath, originalSha);
                var targetExists = File.Exists(targetPath);
                var currentSha = targetExists ? ComputeSha256(targetPath) : "";
                var changedSinceBackup = targetExists
                    && !string.IsNullOrWhiteSpace(originalSha)
                    && !string.Equals(currentSha, originalSha, StringComparison.OrdinalIgnoreCase);
                if (changedSinceBackup && !(parameters.allowOverwriteChanged ?? false))
                {
                    skipped.Add(new RestoreSkippedItem
                    {
                        project_relative_path = relativePath,
                        reason = "Current file differs from the backup source hash. Preview skips this file. After review, use the separately approved restore write with allowOverwriteChanged=true only if overwrite is intended."
                    });
                    continue;
                }

                planned.Add(new RestorePlanItem
                {
                    project_relative_path = relativePath,
                    backup_relative_path = backupRelativePath,
                    target_exists = targetExists,
                    changed_since_backup = changedSinceBackup,
                    current_sha256 = currentSha,
                    backup_sha256 = backupSha
                });
            }

            var confirmed = parameters.preview == false;
            if (confirmed)
            {
                var recoveryPath = Path.Combine(backupPath, ".restore-" + Guid.NewGuid().ToString("N"));
                var baselines = new Dictionary<RestorePlanItem, string>();
                var attempted = new List<RestorePlanItem>();
                var written = new HashSet<RestorePlanItem>();
                var createdDirectories = new List<string>();
                var preserveRecovery = false;
                try
                {
                // Capture and verify all original targets before the first write.
                foreach (var item in planned)
                {
                    var target = ResolveContainedPath(projectRoot, item.project_relative_path, "Restore target");
                    if (Directory.Exists(target))
                        throw new IOException("Restore target is a directory: " + item.project_relative_path);
                    if (File.Exists(target) != item.target_exists)
                        throw new IOException("Restore target changed since planning: " + item.project_relative_path);
                    if (item.target_exists)
                    {
                        Directory.CreateDirectory(recoveryPath);
                        var baseline = Path.Combine(recoveryPath, baselines.Count.ToString());
                        File.Copy(target, baseline, false);
                        if (ComputeSha256(baseline) != item.current_sha256)
                            throw new IOException("Restore baseline differs from target: " + item.project_relative_path);
                        baselines.Add(item, baseline);
                    }
                }
                foreach (var item in planned)
                {
                    var backupFilePath = ResolveContainedPath(backupPath, item.backup_relative_path, "Backup file");
                    var targetPath = ResolveContainedPath(projectRoot, item.project_relative_path, "Restore target");
                    var directory = Path.GetDirectoryName(targetPath);
                    if (!string.IsNullOrEmpty(directory))
                    {
                        var missing = new Stack<string>();
                        for (var path = directory; !Directory.Exists(path); path = Path.GetDirectoryName(path))
                            missing.Push(path);
                        foreach (var path in missing)
                        {
                            Directory.CreateDirectory(path);
                            createdDirectories.Add(path);
                        }
                        Directory.CreateDirectory(directory);
                    }

                    try
                    {
                        // Hold the backup snapshot through replacement. An external
                        // edit after planning must not become the restored content.
                        using var backupLease = File.OpenRead(backupFilePath);
                        VerifyBackupIntegrity(backupLease, item.backup_sha256);
                        if (File.Exists(targetPath) != item.target_exists
                            || (item.target_exists && ComputeSha256(targetPath) != item.current_sha256))
                            throw new IOException("Restore target changed since planning: " + item.project_relative_path);
                        attempted.Add(item);
                        File.Copy(backupFilePath, targetPath, item.target_exists);
                        written.Add(item);
                        item.after_exists = File.Exists(targetPath);
                        item.after_sha256 = ComputeSha256(targetPath);
                        if (item.after_sha256 != item.backup_sha256)
                            throw new IOException("Restored file hash does not match the snapshot.");
                        item.status = "succeeded";
                        restored.Add(item);
                    }
                    catch (Exception ex)
                    {
                        item.after_exists = File.Exists(targetPath);
                        item.status = "failed";
                        item.error = ex.Message;
                        throw;
                    }
                }

                if (parameters.refreshAssets ?? true)
                {
                    AssetDatabase.Refresh();
                }
                }
                catch (Exception failure)
                {
                    foreach (var item in attempted.AsEnumerable().Reverse())
                    {
                        try
                        {
                            var target = ResolveContainedPath(projectRoot, item.project_relative_path, "Restore target");
                            var exists = File.Exists(target);
                            var actual = exists ? ComputeSha256(target) : "";
                            item.after_exists = exists;
                            item.after_sha256 = actual;
                            if (Directory.Exists(target))
                                throw new IOException("Restore target became a directory; preserved.");
                            if (exists != item.target_exists || actual != item.current_sha256)
                            {
                                if (!written.Contains(item) || !exists || actual != item.backup_sha256)
                                    throw new IOException("Restore target is not the file written by this operation; preserved.");
                                if (item.target_exists)
                                {
                                    VerifyBackupIntegrity(baselines[item], item.current_sha256);
                                    File.Copy(baselines[item], target, true);
                                    actual = ComputeSha256(target);
                                    if (actual != item.current_sha256) throw new IOException("Rollback hash mismatch.");
                                }
                                else
                                {
                                    File.Delete(target);
                                    actual = "";
                                }
                            }
                            item.after_exists = File.Exists(target);
                            item.after_sha256 = actual;
                            if (item.after_exists != item.target_exists || Directory.Exists(target))
                                throw new IOException("Restore target changed again while verifying rollback; preserved.");
                            item.rolled_back = true;
                        }
                        catch (Exception rollbackError)
                        {
                            preserveRecovery = true;
                            warnings.Add("Rollback failed for " + item.project_relative_path + ": " + rollbackError.Message);
                        }
                    }
                    foreach (var directory in createdDirectories.AsEnumerable().Reverse())
                    {
                        try { Directory.Delete(directory, false); }
                        catch (Exception cleanupError) { preserveRecovery = true; warnings.Add(cleanupError.Message); }
                    }
                    if (!preserveRecovery) preserveRecovery = !DeleteOwnedBaselines(baselines, recoveryPath, warnings);
                    if (preserveRecovery && Directory.Exists(recoveryPath)) warnings.Add("Recovery files preserved at: " + recoveryPath);
                    restored.RemoveAll(item => item.rolled_back);
                    var payload = BuildPayload(manifest, manifestPath, backupPath, projectMatches, confirmed, planned, restored, skipped, warnings);
                    payload.rollback_verified = !preserveRecovery;
                    payload.recovery_path = preserveRecovery && Directory.Exists(recoveryPath) ? recoveryPath : "";
                    throw new RestoreTransactionException(failure.Message, payload);
                }
                DeleteOwnedBaselines(baselines, recoveryPath, warnings);
            }
            else
            {
                warnings.Add("Restore preview only. Apply the approved restore with preview=false.");
            }

            return BuildPayload(manifest, manifestPath, backupPath, projectMatches, confirmed, planned, restored, skipped, warnings);
        }

        private static bool DeleteOwnedBaselines(Dictionary<RestorePlanItem, string> baselines, string recoveryPath, List<string> warnings)
        {
            try
            {
                foreach (var entry in baselines)
                {
                    if (!File.Exists(entry.Value)) continue;
                    if (ComputeSha256(entry.Value) != entry.Key.current_sha256)
                        throw new IOException("Rollback baseline changed; preserved: " + entry.Value);
                    File.Delete(entry.Value);
                }
                if (Directory.Exists(recoveryPath)) Directory.Delete(recoveryPath, false);
                return true;
            }
            catch (Exception error)
            {
                warnings.Add(error.Message);
                return false;
            }
        }

        private static RestorePayload BuildPayload(
            JObject manifest,
            string manifestPath,
            string backupPath,
            bool projectMatches,
            bool confirmed,
            List<RestorePlanItem> planned,
            List<RestorePlanItem> restored,
            List<RestoreSkippedItem> skipped,
            List<string> warnings)
        {
            var transactionItems = planned.Select(item => new
            {
                asset = item.project_relative_path,
                before = new { exists = item.target_exists, sha256 = item.current_sha256 },
                after = item.status == "not_attempted"
                    ? null
                    : new { exists = item.after_exists, sha256 = item.after_sha256 },
                item.status,
                item.error,
                rolled_back = item.rolled_back
            }).ToList();
            return new RestorePayload
            {
                type = "vrcforge_safe_backup_restore",
                version = "0.1",
                backup_id = (string)manifest["backup_id"] ?? Path.GetFileName(backupPath),
                backup_path = backupPath,
                confirmed = confirmed,
                requires_confirmation = !confirmed,
                project_identity_matches = projectMatches,
                planned = planned,
                restored = restored,
                skipped = skipped,
                warnings = warnings,
                transaction = new
                {
                    assets_touched = planned.Count(item => item.status == "succeeded" || item.status == "failed"),
                    items = transactionItems.Take(20).ToArray(),
                    handle = manifestPath
                },
                summary = new RestoreSummary
                {
                    plannedCount = planned.Count,
                    restoredCount = restored.Count,
                    skippedCount = skipped.Count,
                    warningCount = warnings.Count
                }
            };
        }

        private static bool ShouldRestore(string relativePath, HashSet<string> requestedSubset)
        {
            if (requestedSubset.Count == 0)
            {
                return true;
            }

            return requestedSubset.Any(requested =>
                string.Equals(relativePath, requested, StringComparison.OrdinalIgnoreCase)
                || string.Equals(relativePath, requested + ".meta", StringComparison.OrdinalIgnoreCase)
                || relativePath.StartsWith(requested.TrimEnd('/') + "/", StringComparison.OrdinalIgnoreCase));
        }

        private static string ResolveBackupPath(RestoreSafeBackupParameters parameters, string projectRoot)
        {
            if (!string.IsNullOrWhiteSpace(parameters.backupPath))
            {
                return NormalizeFullPath(ResolveProjectPath(parameters.backupPath, projectRoot));
            }

            if (string.IsNullOrWhiteSpace(parameters.backupId))
            {
                throw new InvalidOperationException("backupPath or backupId is required.");
            }

            if (!TryNormalizeManifestRelativePath(parameters.backupId, out var backupId, out var backupIdError))
            {
                throw new InvalidOperationException(backupIdError ?? "backupId must be a safe relative folder name.");
            }

            return ResolveContainedPath(ResolveProjectPath(parameters.backupRoot, projectRoot), backupId, "Backup id");
        }

        private static void EnsureInsideProject(string projectRoot, string targetPath)
        {
            var root = NormalizeFullPath(projectRoot).TrimEnd('/') + "/";
            var target = NormalizeFullPath(targetPath);
            if (!target.StartsWith(root, StringComparison.OrdinalIgnoreCase))
            {
                throw new InvalidOperationException($"Restore target is outside the Unity project: {targetPath}");
            }
        }

        private static string NormalizeAssetPath(string value)
        {
            return (value ?? string.Empty).Replace("\\", "/").Trim().Trim('/');
        }

        private static string NormalizeRequestedAssetPath(string value)
        {
            if (!TryNormalizeManifestRelativePath(value, out var normalized, out var error))
                throw new InvalidOperationException("Invalid restore asset subset: " + error);
            return normalized;
        }

        private static bool TryNormalizeManifestRelativePath(string value, out string normalized, out string error)
        {
            normalized = "";
            error = "";
            var raw = (value ?? string.Empty).Replace("\\", "/").Trim();
            if (string.IsNullOrWhiteSpace(raw))
            {
                error = "Manifest entry is missing project_relative_path or backup_relative_path.";
                return false;
            }

            if (Path.IsPathRooted(raw) || raw.StartsWith("/", StringComparison.Ordinal))
            {
                error = $"Manifest path must be relative: {raw}";
                return false;
            }

            var segments = raw.Trim('/').Split('/');
            var safeSegments = new List<string>();
            foreach (var segment in segments)
            {
                if (string.IsNullOrWhiteSpace(segment) || segment == "." || segment == "..")
                {
                    error = $"Manifest path is not a safe relative path: {raw}";
                    return false;
                }

                safeSegments.Add(segment);
            }

            normalized = string.Join("/", safeSegments);
            return !string.IsNullOrWhiteSpace(normalized);
        }

        private static string ResolveContainedPath(string rootPath, string relativePath, string label)
        {
            var root = NormalizeFullPath(rootPath).TrimEnd('/') + "/";
            var target = NormalizeFullPath(Path.Combine(root, relativePath));
            if (!target.StartsWith(root, StringComparison.OrdinalIgnoreCase))
            {
                throw new InvalidOperationException($"{label} resolved outside its expected root: {relativePath}");
            }

            return target;
        }

        private static string NormalizeFullPath(string path)
        {
            return Path.GetFullPath(path).Replace("\\", "/");
        }

        private static string GetProjectRoot()
        {
            var projectRoot = Directory.GetParent(Application.dataPath);
            if (projectRoot == null)
            {
                throw new InvalidOperationException("Cannot determine Unity project root.");
            }

            return projectRoot.FullName.Replace("\\", "/");
        }

        private static string ResolveProjectPath(string requestedPath, string projectRoot)
        {
            return VRCForgeOutputPathGuard.ResolveManagedProjectPath(
                requestedPath,
                DefaultBackupRoot,
                DefaultBackupRoot,
                "Safe backup root");
        }

        private static string VerifyBackupIntegrity(string fullPath, string expectedSha)
        {
            using var stream = File.OpenRead(fullPath);
            return VerifyBackupIntegrity(stream, expectedSha);
        }

        private static string VerifyBackupIntegrity(FileStream stream, string expectedSha)
        {
            var actualSha = ComputeSha256(stream);
            if (string.IsNullOrWhiteSpace(expectedSha)
                || !string.Equals(actualSha, expectedSha, StringComparison.OrdinalIgnoreCase))
            {
                throw new InvalidOperationException(
                    $"Backup integrity check failed for '{Path.GetFileName(stream.Name)}': snapshot hash does not match the manifest.");
            }
            return actualSha;
        }

        private static string ComputeSha256(string fullPath)
        {
            using var stream = File.OpenRead(fullPath);
            return ComputeSha256(stream);
        }

        private static string ComputeSha256(Stream stream)
        {
            using var sha256 = SHA256.Create();
            var bytes = sha256.ComputeHash(stream);
            return BitConverter.ToString(bytes).Replace("-", "").ToLowerInvariant();
        }

        private static string StableHash(string value)
        {
            using (var sha256 = SHA256.Create())
            {
                var bytes = sha256.ComputeHash(Encoding.UTF8.GetBytes(value ?? ""));
                return BitConverter.ToString(bytes).Replace("-", "").ToLowerInvariant();
            }
        }

        [Serializable]
        private class RestorePayload
        {
            public bool rollback_verified;
            public string recovery_path = "";
            public string type;
            public string version;
            public string backup_id;
            public string backup_path;
            public bool confirmed;
            public bool requires_confirmation;
            public bool project_identity_matches;
            public List<RestorePlanItem> planned;
            public List<RestorePlanItem> restored;
            public List<RestoreSkippedItem> skipped;
            public List<string> warnings;
            public RestoreSummary summary;
            public object transaction;
        }

        [Serializable]
        private class RestorePlanItem
        {
            public bool rolled_back;
            public string project_relative_path;
            public string backup_relative_path;
            public bool target_exists;
            public bool changed_since_backup;
            public string current_sha256;
            public string backup_sha256;
            public bool after_exists;
            public string after_sha256 = "";
            public string status = "not_attempted";
            public string error = "";
        }

        [Serializable]
        private class RestoreSkippedItem
        {
            public string project_relative_path;
            public string reason;
        }

        [Serializable]
        private class RestoreSummary
        {
            public int plannedCount;
            public int restoredCount;
            public int skippedCount;
            public int warningCount;
        }

        private sealed class RestoreSelectionException : Exception
        {
            internal readonly string Code;
            internal readonly object Details;
            internal RestoreSelectionException(string code, string message, object details) : base(message) { Code = code; Details = details; }
        }

        private sealed class RestoreTransactionException : Exception
        {
            public RestoreTransactionException(string message, RestorePayload payload)
                : base(message)
            {
                Payload = payload;
            }

            public RestorePayload Payload { get; }
        }
    }
}
