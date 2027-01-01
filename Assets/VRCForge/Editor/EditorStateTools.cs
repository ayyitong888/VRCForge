using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Reflection;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEngine;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    internal static class SceneWritePreflight
    {
        internal static VRCForgeToolResult CheckEditMode()
        {
            var playing = EditorApplication.isPlaying;
            var playingOrPending = EditorApplication.isPlayingOrWillChangePlaymode;
            if (!playing && !playingOrPending) return null;

            return VRCForgeToolResult.RejectedBeforeMutation("edit_mode_required",
                "This scene write requires stable Edit Mode. Unity is playing or changing Play Mode. Nothing was changed.",
                "unity_editor_state", "play_mode_precondition",
                details: new { isPlaying = playing, isPlayingOrWillChangePlaymode = playingOrPending });
        }
    }

    [VRCForgeCommand(
        toolId: "vrc_select_scene_object",
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "Select and ping one exact loaded-scene GameObject in the Unity Editor without changing scene data."
    )]
    public static class SelectSceneObjectTool
    {
        public class Parameters
        {
            [VRCForgeInput("Exact loaded-scene hierarchy path.")] public string gameObjectPath { get; set; } = "";
        }

        public static object HandleCommand(JObject @params)
        {
            var requestedPath = @params?["gameObjectPath"]?.ToString() ?? string.Empty;
            if (string.IsNullOrEmpty(requestedPath))
            {
                return VRCForgeToolResult.FailedWithCode(
                    "gameobject_path_required",
                    "gameObjectPath is required.",
                    NoMutation());
            }

            GameObject target;
            try
            {
                target = ComponentCrudCore.ResolveGameObject(requestedPath);
            }
            catch (ComponentCrudCore.GameObjectNotFoundException exception)
            {
                return VRCForgeToolResult.FailedWithCode(
                    "gameobject_not_found",
                    exception.Message,
                    NoMutation(new { gameObjectPath = requestedPath }));
            }
            catch (Exception exception)
            {
                return VRCForgeToolResult.FailedWithException("scene_object_selection_rejected",
                    exception.Message,
                    exception,
                    NoMutation(new { gameObjectPath = requestedPath }));
            }

            var canonicalPath = ComponentCrudCore.GetHierarchyPath(target.transform);
            var before = Selection.activeGameObject
                ? ComponentCrudCore.GetHierarchyPath(Selection.activeGameObject.transform)
                : string.Empty;
            var hierarchyReveal = ClearHierarchySearchFilters();
            Selection.activeGameObject = target;
            EditorGUIUtility.PingObject(target);
            var after = Selection.activeGameObject
                ? ComponentCrudCore.GetHierarchyPath(Selection.activeGameObject.transform)
                : string.Empty;
            if (!string.Equals(after, canonicalPath, StringComparison.Ordinal))
            {
                return VRCForgeToolResult.FailedWithCode(
                    "scene_object_selection_readback_failed",
                    $"Unity did not retain the requested editor selection: {canonicalPath}",
                    new
                    {
                        gameObjectPath = canonicalPath,
                        selectedBefore = before,
                        selectedAfter = after,
                        mutationStarted = true,
                        committed = false,
                        commitState = "unknown"
                    });
            }

            if (hierarchyReveal.FilterWasPresent && !hierarchyReveal.FilterCleared)
            {
                return VRCForgeToolResult.FailedWithCode(
                    "scene_object_hierarchy_reveal_failed",
                    "Unity selected the requested object, but an existing Hierarchy search filter could not be cleared; the object may remain hidden in the editor UI.",
                    new
                    {
                        gameObjectPath = canonicalPath,
                        selectedBefore = before,
                        selectedAfter = after,
                        hierarchyReveal = hierarchyReveal.ToResult(),
                        persistent = false,
                        sceneDirty = false,
                        mutationStarted = true,
                        committed = false,
                        commitState = "editor_state_partial"
                    });
            }

            return VRCForgeToolResult.Completed(
                hierarchyReveal.FilterCleared
                    ? $"Selected and revealed scene object: {canonicalPath}"
                    : $"Selected scene object: {canonicalPath}",
                new
                {
                    gameObjectPath = canonicalPath,
                    selectedBefore = before,
                    selectedAfter = after,
                    hierarchyReveal = hierarchyReveal.ToResult(),
                    persistent = false,
                    sceneDirty = false,
                    mutationStarted = true,
                    committed = true,
                    commitState = "editor_state_applied"
                });
        }

        private static HierarchyRevealResult ClearHierarchySearchFilters()
        {
            var result = new HierarchyRevealResult();
            try
            {
                var editorAssembly = typeof(EditorWindow).Assembly;
                var hierarchyWindowType = editorAssembly.GetType("UnityEditor.SceneHierarchyWindow", throwOnError: false);
                var searchableWindowType = editorAssembly.GetType("UnityEditor.SearchableEditorWindow", throwOnError: false);
                if (hierarchyWindowType == null || searchableWindowType == null)
                {
                    result.Error = "Unity Hierarchy search types are unavailable in this Editor version.";
                    return result;
                }

                var flags = BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic;
                var searchFilterProperty = searchableWindowType.GetProperty("searchFilter", flags);
                var searchFilterField = searchableWindowType.GetField("m_SearchFilter", flags);
                var setSearchFilter = searchableWindowType
                    .GetMethods(flags)
                    .Where(method => method.Name == "SetSearchFilter")
                    .Where(method =>
                    {
                        var parameters = method.GetParameters();
                        return parameters.Length > 0 && parameters[0].ParameterType == typeof(string);
                    })
                    .OrderBy(method => method.GetParameters().Length)
                    .FirstOrDefault();

                if (setSearchFilter == null)
                {
                    result.Error = "Unity Hierarchy search setter is unavailable in this Editor version.";
                    return result;
                }

                foreach (var candidate in Resources.FindObjectsOfTypeAll(hierarchyWindowType))
                {
                    if (!(candidate is EditorWindow window))
                    {
                        continue;
                    }

                    result.WindowCount++;
                    var before = ReadSearchFilter(window, searchFilterProperty, searchFilterField);
                    if (string.IsNullOrEmpty(before))
                    {
                        continue;
                    }

                    result.FilterWasPresent = true;
                    result.FilterBefore = before;
                    var parameters = setSearchFilter.GetParameters();
                    var arguments = new object[parameters.Length];
                    arguments[0] = string.Empty;
                    for (var index = 1; index < parameters.Length; index++)
                    {
                        arguments[index] = DefaultArgument(parameters[index]);
                    }

                    setSearchFilter.Invoke(window, arguments);
                    window.Repaint();
                    var after = ReadSearchFilter(window, searchFilterProperty, searchFilterField);
                    result.FilterAfter = after;
                    result.FilterCleared = string.IsNullOrEmpty(after);
                    if (!result.FilterCleared)
                    {
                        result.Error = $"Hierarchy search filter remained active after clear request: {after}";
                        return result;
                    }
                }

                return result;
            }
            catch (Exception exception)
            {
                result.Error = exception.GetBaseException().Message;
                return result;
            }
        }

        private static string ReadSearchFilter(EditorWindow window, PropertyInfo property, FieldInfo field)
        {
            if (property != null && property.PropertyType == typeof(string))
            {
                return property.GetValue(window, null) as string ?? string.Empty;
            }

            if (field != null && field.FieldType == typeof(string))
            {
                return field.GetValue(window) as string ?? string.Empty;
            }

            return string.Empty;
        }

        private static object DefaultArgument(ParameterInfo parameter)
        {
            if (parameter.HasDefaultValue)
            {
                return parameter.DefaultValue;
            }

            if (parameter.ParameterType == typeof(bool))
            {
                return false;
            }

            if (parameter.ParameterType.IsEnum)
            {
                var names = Enum.GetNames(parameter.ParameterType);
                var all = names.FirstOrDefault(name => string.Equals(name, "All", StringComparison.OrdinalIgnoreCase));
                return Enum.Parse(parameter.ParameterType, all ?? names[0]);
            }

            return parameter.ParameterType.IsValueType
                ? Activator.CreateInstance(parameter.ParameterType)
                : null;
        }

        private sealed class HierarchyRevealResult
        {
            internal int WindowCount;
            internal bool FilterWasPresent;
            internal bool FilterCleared;
            internal string FilterBefore = string.Empty;
            internal string FilterAfter = string.Empty;
            internal string Error = string.Empty;

            internal object ToResult()
            {
                return new
                {
                    hierarchyWindowCount = WindowCount,
                    filterWasPresent = FilterWasPresent,
                    filterCleared = FilterCleared,
                    filterBefore = FilterBefore,
                    filterAfter = FilterAfter,
                    error = Error
                };
            }
        }

        private static object NoMutation(object details = null)
        {
            return new
            {
                details,
                mutationStarted = false,
                committed = false,
                commitState = "not_started"
            };
        }
    }

    [VRCForgeCommand(
        toolId: "vrc_set_play_mode",
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "Request one explicit Unity Editor Play Mode state and report whether a transition was scheduled."
    )]
    public static class SetPlayModeTool
    {
        public class Parameters
        {
            [VRCForgeInput("True to enter Play Mode; false to exit Play Mode.")] public bool? isPlaying { get; set; }
            [VRCForgeInput("For a conditional exit, pass the entry receipt's playModeTransitionId. Empty preserves pre-existing Play.")] public string playModeTransitionId { get; set; }
        }

        public static object HandleCommand(JObject @params)
        {
            var targetToken = @params?["isPlaying"];
            if (targetToken == null || targetToken.Type == JTokenType.Null)
            {
                return VRCForgeToolResult.RejectedBeforeMutation(
                    "play_mode_target_required",
                    "isPlaying is required.",
                    "unity_editor_state",
                    "argument_validation");
            }

            bool requested;
            try
            {
                requested = targetToken.Value<bool>();
            }
            catch (Exception)
            {
                return VRCForgeToolResult.RejectedBeforeMutation(
                    "play_mode_target_invalid",
                    "isPlaying must be a boolean.",
                    "unity_editor_state",
                    "argument_validation");
            }

            var before = EditorApplication.isPlaying;
            var isTransitioning = EditorApplication.isPlayingOrWillChangePlaymode != before;
            var entryBlockedByEditorWork = requested && (EditorApplication.isCompiling || EditorApplication.isUpdating);
            if (entryBlockedByEditorWork || isTransitioning)
            {
                return VRCForgeToolResult.RejectedBeforeMutation(
                    "editor_play_mode_busy",
                    requested
                        ? "Unity is compiling, updating, or already changing Play Mode; wait and read status before retrying."
                        : "Unity is already changing Play Mode; wait and read status before retrying.",
                    "unity_editor_state",
                    "play_mode_precondition",
                    true,
                    new
                    {
                        requested,
                        isPlaying = before,
                        isPlayingOrWillChangePlaymode = EditorApplication.isPlayingOrWillChangePlaymode,
                        isCompiling = EditorApplication.isCompiling,
                        isUpdating = EditorApplication.isUpdating
                    });
            }

            var sceneDirtyBefore = UnityEngine.SceneManagement.SceneManager.GetActiveScene().isDirty;
            var condition = @params["playModeTransitionId"];
            if (condition != null && (requested || condition.Type != JTokenType.String))
                return VRCForgeToolResult.RejectedBeforeMutation(
                    "invalid_play_mode_transition", "Only an exit accepts a string playModeTransitionId.",
                    "unity_editor_state", "argument_validation");
            var preserve = before && condition != null && (condition.Value<string>() == "" || EditorApplication.isPaused);
            if (before == requested || preserve)
            {
                return VRCForgeToolResult.Completed(
                    preserve ? "Kept existing Play or Pause state." :
                    requested ? "Unity is already in Play Mode." : "Unity is already outside Play Mode.",
                    new
                    {
                        requested,
                        before,
                        playModePreserved = preserve,
                        isPaused = EditorApplication.isPaused,
                        transitionScheduled = false,
                        verificationRequired = false,
                        persistent = false,
                        sceneDirty = sceneDirtyBefore,
                        mutationStarted = false,
                        committed = true,
                        commitState = "no_change"
                    });
            }

            if (condition != null && condition.Value<string>() != GestureManagerRuntimeBridge.CurrentPlayTransitionId())
                return VRCForgeToolResult.RejectedBeforeMutation(
                    "play_mode_transition_changed", "The requested entry no longer owns the current Play session.",
                    "unity_editor_state", "play_mode_precondition");

            if (requested)
            {
                EditorApplication.EnterPlaymode();
            }
            else
            {
                EditorApplication.ExitPlaymode();
            }

            return VRCForgeToolResult.Completed(
                requested ? "Unity Play Mode entry was scheduled." : "Unity Play Mode exit was scheduled.",
                new
                {
                    requested,
                    before,
                    transitionScheduled = true,
                    verificationRequired = true,
                    persistent = false,
                    sceneDirtyBefore,
                    mutationStarted = true,
                    committed = false,
                    commitState = "transition_scheduled"
                });
        }

        private static object NoMutation(object details = null)
        {
            return new
            {
                details,
                mutationStarted = false,
                committed = false,
                commitState = "not_started"
            };
        }
    }

    [InitializeOnLoad]
    internal static class UnityAsyncJobRegistry
    {
        private const string Schema = "vrcforge.async-job.v1";
        private const string IndexKey = "VRCForge.AsyncJob.Index.v1";
        private const string RecordPrefix = "VRCForge.AsyncJob.Record.v1.";
        private const string ActivePrefix = "VRCForge.AsyncJob.Active.v1.";
        private static readonly TimeSpan TerminalRetention = TimeSpan.FromMinutes(15);
        private static readonly object Sync = new object();
        private static readonly Dictionary<string, JObject> McpWriteSnapshots = new Dictionary<string, JObject>(StringComparer.Ordinal);
        private static readonly Dictionary<string, JObject> McpWriteJobs = new Dictionary<string, JObject>(StringComparer.Ordinal);
        private const string McpWriteRestoreWarning =
            "Some previous write receipts could not be restored.";
        private const string McpWriteMemoryWarning =
            "Write receipts are available only in this Editor session because the journal directory was unavailable at startup.";
        private static string mcpWriteReceiptDirectory;
        private static bool mcpWriteRestoreWarningPending;
        private static bool mcpWriteReceiptMemoryOnly;

        static UnityAsyncJobRegistry()
        {
            Sweep(DateTime.UtcNow);
        }

        internal static void RestoreMcpWriteReceipts(string projectPath)
        {
            lock (Sync)
            {
                if (mcpWriteReceiptDirectory != null) return;
                var directory = Path.Combine(projectPath, "Library", "VRCForge", "WriteReceipts");
                McpWriteSnapshots.Clear();
                McpWriteJobs.Clear();
                var unavailable = new List<string>();
                try
                {
                    Directory.CreateDirectory(directory);
                    foreach (var path in Directory.EnumerateFiles(directory, "*.json").ToArray())
                    {
                        var jobId = Path.GetFileNameWithoutExtension(path);
                        JObject record = null;
                        try
                        {
                            if (IsValidJobId(jobId))
                                record = ParseRecord(File.ReadAllText(path), jobId);
                        }
                        catch (Exception exception) when (exception is IOException || exception is UnauthorizedAccessException)
                        {
                            // Try to move the unreadable file aside below.
                        }
                        var executionId = record == null ? null : McpWriteExecutionId(record);
                        if (string.IsNullOrWhiteSpace(executionId))
                        {
                            try
                            {
                                var quarantined = path + "." + Guid.NewGuid().ToString("N") + ".unreadable";
                                File.Move(path, quarantined);
                                unavailable.Add(Path.GetFileName(path) + " moved aside");
                            }
                            catch (Exception exception) when (exception is IOException || exception is UnauthorizedAccessException)
                            {
                                unavailable.Add(Path.GetFileName(path) + " could not be moved (" + exception.GetType().Name + ")");
                            }
                            continue;
                        }
                        // Keep interrupted receipts on disk and project their uncertainty.
                        if (!IsTerminal(record.Value<string>("status")))
                            MarkMcpWriteUnknown(record, "editor_restarted", "The Editor restarted before the write result was persisted; execution state is unknown.");
                        CacheMcpWriteReceipt(record, executionId, jobId);
                    }
                }
                catch (Exception exception) when (exception is IOException || exception is UnauthorizedAccessException)
                {
                    mcpWriteReceiptMemoryOnly = true;
                    unavailable.Add("journal directory unavailable (" + exception.GetType().Name + ")");
                }

                mcpWriteReceiptDirectory = directory;
                mcpWriteRestoreWarningPending = unavailable.Count != 0;
                if (mcpWriteRestoreWarningPending)
                    Debug.LogWarning("[VRCForge MCP] " + McpWriteRestoreWarning + " "
                        + string.Join(", ", unavailable) + ".");
            }
        }

        internal static void AttachMcpWriteRestoreWarning(JObject envelope)
        {
            lock (Sync)
            {
                if (!mcpWriteRestoreWarningPending) return;
                AppendMcpWriteWarnings(envelope, new JArray(McpWriteRestoreWarning));
                mcpWriteRestoreWarningPending = false;
            }
        }

        private static void AppendMcpWriteWarnings(JObject envelope, JArray warnings)
        {
            if (!(envelope["structuredContent"] is JObject content) || warnings.Count == 0) return;
            content["journalWarnings"] = warnings.DeepClone();
            envelope["content"] = new JArray(new JObject
            {
                ["type"] = "text",
                ["text"] = content.ToString(Newtonsoft.Json.Formatting.None),
            });
        }

        internal static JObject CreateMcpWrite(string toolName, string executionId, string projectPath)
        {
            if (string.IsNullOrWhiteSpace(executionId)) throw new ArgumentException("executionId is required.", nameof(executionId));
            lock (Sync)
            {
                if (McpWriteSnapshots.TryGetValue(executionId, out var existing)) return PublicMcpWriteSnapshot(existing);
                if (mcpWriteReceiptDirectory == null) throw new IOException("The Unity write receipt journal has not been initialized.");
                var jobId = Guid.NewGuid().ToString("N").ToLowerInvariant();
                var now = DateTime.UtcNow;
                var record = new JObject
                {
                    ["schema"] = Schema,
                    ["job_id"] = jobId,
                    ["tool"] = toolName,
                    ["project_path"] = projectPath ?? string.Empty,
                    ["status"] = "queued",
                    ["before"] = new JObject(),
                    ["after"] = JValue.CreateNull(),
                    ["error"] = JValue.CreateNull(),
                    ["created_utc"] = now.ToString("O"),
                    ["started_utc"] = JValue.CreateNull(),
                    ["completed_utc"] = JValue.CreateNull(),
                    ["operation"] = new JObject
                    {
                        ["kind"] = "mcp_write",
                        ["execution_id"] = executionId,
                    },
                };
                var warnings = new JArray();
                if (mcpWriteRestoreWarningPending) warnings.Add(McpWriteRestoreWarning);
                if (mcpWriteReceiptMemoryOnly) warnings.Add(McpWriteMemoryWarning);
                if (warnings.Count != 0) record["journal_warnings"] = warnings;
                SaveRecordLocked(record);
                mcpWriteRestoreWarningPending = false;
                return PublicMcpWriteSnapshot(record);
            }
        }

        internal static JObject ReadMcpWriteSnapshot(string executionId)
        {
            lock (Sync)
            {
                var record = McpWriteSnapshots.TryGetValue(executionId ?? string.Empty, out var value) ? value : null;
                return record == null ? null : PublicMcpWriteSnapshot(record);
            }
        }

        internal static void MarkMcpWriteUnknown(string executionId, string reason)
        {
            lock (Sync)
            {
                if (!McpWriteSnapshots.TryGetValue(executionId ?? string.Empty, out var cached) || cached == null) return;
                MarkMcpWriteUnknown(cached, "result_persistence_unknown",
                    reason ?? "The write result could not be persisted; execution state is unknown.");
            }
        }

        private static void MarkMcpWriteUnknown(JObject record, string code, string reason)
        {
            record["status"] = "unknown";
            record["after"] = JValue.CreateNull();
            record["error"] = new JObject { ["code"] = code, ["message"] = reason };
            record["completed_utc"] = DateTime.UtcNow.ToString("O");
            record.Remove("purge_after_utc");
        }

        internal static JObject Create(
            string toolName,
            string projectPath,
            JObject before,
            JObject operation,
            TimeSpan timeout)
        {
            if (string.IsNullOrWhiteSpace(toolName))
            {
                throw new ArgumentException("toolName is required.", nameof(toolName));
            }
            if (before == null)
            {
                throw new ArgumentNullException(nameof(before));
            }
            if (timeout <= TimeSpan.Zero)
            {
                throw new ArgumentOutOfRangeException(nameof(timeout));
            }

            lock (Sync)
            {
                SweepLocked(DateTime.UtcNow);
                string jobId = null;
                for (var attempt = 0; attempt < 3; attempt += 1)
                {
                    var candidate = Guid.NewGuid().ToString("N").ToLowerInvariant();
                    if (LoadRecordLocked(candidate) == null)
                    {
                        jobId = candidate;
                        break;
                    }
                }
                if (string.IsNullOrEmpty(jobId))
                {
                    throw new InvalidOperationException("Unable to allocate a unique async job id.");
                }

                var now = DateTime.UtcNow;
                var record = new JObject
                {
                    ["schema"] = Schema,
                    ["job_id"] = jobId,
                    ["tool"] = toolName,
                    ["project_path"] = projectPath ?? string.Empty,
                    ["status"] = "queued",
                    ["before"] = before.DeepClone(),
                    ["after"] = JValue.CreateNull(),
                    ["error"] = JValue.CreateNull(),
                    ["created_utc"] = now.ToString("O"),
                    ["started_utc"] = JValue.CreateNull(),
                    ["completed_utc"] = JValue.CreateNull(),
                    ["expires_utc"] = now.Add(timeout).ToString("O"),
                    ["purge_after_utc"] = JValue.CreateNull(),
                    ["operation"] = operation == null ? new JObject() : operation.DeepClone(),
                };
                SaveRecordLocked(record);
                return PublicPayload(record);
            }
        }

        internal static JObject MarkRunning(string jobId)
        {
            lock (Sync)
            {
                var record = LoadRequiredMutableLocked(jobId);
                if (IsTerminal(record.Value<string>("status")))
                {
                    return PublicPayload(record);
                }
                if (string.Equals(record.Value<string>("status"), "queued", StringComparison.Ordinal))
                {
                    record["status"] = "running";
                    record["started_utc"] = DateTime.UtcNow.ToString("O");
                    SaveRecordLocked(record);
                }
                return PublicPayload(record);
            }
        }

        internal static JObject CompleteMcpWrite(string jobId, JObject originalToolResult)
        {
            if (originalToolResult == null) throw new ArgumentNullException(nameof(originalToolResult));
            return SetTerminal(jobId, "done", originalToolResult, null);
        }

        internal static JObject Complete(string jobId, Func<JObject> readAfter)
        {
            if (readAfter == null)
            {
                throw new ArgumentNullException(nameof(readAfter));
            }
            var after = readAfter();
            if (after == null)
            {
                throw new InvalidOperationException("Async job after readback returned null.");
            }
            return SetTerminal(jobId, "done", after, null);
        }

        internal static JObject Fail(
            string jobId,
            string code,
            string message,
            bool retryable,
            Func<JObject> readAfter = null)
        {
            JObject after = null;
            if (readAfter != null)
            {
                try
                {
                    after = readAfter();
                }
                catch
                {
                    after = null;
                }
            }
            var error = new JObject
            {
                ["code"] = string.IsNullOrWhiteSpace(code) ? "async_job_failed" : code,
                ["message"] = message ?? string.Empty,
                ["retryable"] = retryable,
            };
            return SetTerminal(jobId, "failed", after, error);
        }

        internal static JObject Poll(string jobId)
        {
            lock (Sync)
            {
                SweepLocked(DateTime.UtcNow);
                var record = LoadRecordLocked(NormalizeJobId(jobId));
                return record == null ? null : PublicPayload(record);
            }
        }

        internal static JObject ReadOperation(string jobId)
        {
            lock (Sync)
            {
                var record = LoadRecordLocked(NormalizeJobId(jobId));
                return record?["operation"] is JObject operation
                    ? (JObject)operation.DeepClone()
                    : null;
            }
        }

        internal static void SetActive(string toolName, string jobId)
        {
            SessionState.SetString(ActivePrefix + toolName, NormalizeJobId(jobId));
        }

        internal static string GetActive(string toolName)
        {
            return NormalizeJobId(SessionState.GetString(ActivePrefix + toolName, string.Empty));
        }

        internal static void ClearActive(string toolName, string jobId)
        {
            var key = ActivePrefix + toolName;
            if (string.Equals(SessionState.GetString(key, string.Empty), NormalizeJobId(jobId), StringComparison.Ordinal))
            {
                SessionState.EraseString(key);
            }
        }

        internal static void Sweep(DateTime utcNow)
        {
            lock (Sync)
            {
                SweepLocked(utcNow);
            }
        }

        internal static bool IsValidJobId(string value)
        {
            Guid parsed;
            return !string.IsNullOrWhiteSpace(value)
                && Guid.TryParseExact(value.Trim(), "N", out parsed);
        }

        private static JObject SetTerminal(string jobId, string status, JObject after, JObject error)
        {
            lock (Sync)
            {
                var record = LoadRequiredMutableLocked(jobId);
                if (IsTerminal(record.Value<string>("status")))
                {
                    return PublicPayload(record);
                }
                var now = DateTime.UtcNow;
                record["status"] = status;
                record["after"] = after == null ? JValue.CreateNull() : after.DeepClone();
                record["error"] = error == null ? JValue.CreateNull() : error.DeepClone();
                record["completed_utc"] = now.ToString("O");
                var isMcpWrite = !string.IsNullOrEmpty(McpWriteExecutionId(record));
                if (!isMcpWrite)
                    record["purge_after_utc"] = now.Add(TerminalRetention).ToString("O");
                SaveRecordLocked(record);
                if (!isMcpWrite)
                    ClearActive(record.Value<string>("tool"), record.Value<string>("job_id"));
                return PublicPayload(record);
            }
        }

        private static JObject LoadRequiredMutableLocked(string jobId)
        {
            var normalized = NormalizeJobId(jobId);
            var record = LoadRecordLocked(normalized);
            if (record == null)
            {
                throw new InvalidOperationException("Async job was not found: " + normalized);
            }
            return McpWriteJobs.ContainsKey(normalized) ? (JObject)record.DeepClone() : record;
        }

        private static void SweepLocked(DateTime utcNow)
        {
            var retained = new List<string>();
            foreach (var jobId in LoadIndexLocked())
            {
                var record = LoadRecordLocked(jobId);
                if (record == null)
                {
                    continue;
                }
                var status = record.Value<string>("status") ?? string.Empty;
                var isMcpWrite = string.Equals((string)record["operation"]?["kind"], "mcp_write", StringComparison.Ordinal);
                if (!isMcpWrite && !IsTerminal(status)
                    && TryReadUtc(record.Value<string>("expires_utc"), out var deadline)
                    && utcNow >= deadline)
                {
                    record["status"] = "expired";
                    record["after"] = JValue.CreateNull();
                    record["error"] = new JObject
                    {
                        ["code"] = "job_expired",
                        ["message"] = "Async job exceeded its bounded execution window.",
                        ["retryable"] = false,
                    };
                    record["completed_utc"] = utcNow.ToString("O");
                    record["purge_after_utc"] = utcNow.Add(TerminalRetention).ToString("O");
                    SaveRecordValue(record);
                    ClearActive(record.Value<string>("tool"), jobId);
                    status = "expired";
                }
                if (!isMcpWrite && IsTerminal(status)
                    && TryReadUtc(record.Value<string>("purge_after_utc"), out var purgeAfter)
                    && utcNow >= purgeAfter)
                {
                    SessionState.EraseString(RecordPrefix + jobId);
                    continue;
                }
                retained.Add(jobId);
            }
            SaveIndexLocked(retained);
        }

        private static JObject LoadRecordLocked(string jobId)
        {
            if (!IsValidJobId(jobId))
            {
                return null;
            }
            if (McpWriteJobs.TryGetValue(jobId, out var record)) return record;
            return ParseRecord(SessionState.GetString(RecordPrefix + jobId, string.Empty), jobId);
        }

        private static JObject ParseRecord(string raw, string jobId)
        {
            if (string.IsNullOrWhiteSpace(raw))
            {
                return null;
            }
            try
            {
                var record = JObject.Parse(raw);
                var status = record.Value<string>("status") ?? string.Empty;
                return string.Equals(record.Value<string>("schema"), Schema, StringComparison.Ordinal)
                    && string.Equals(record.Value<string>("job_id"), jobId, StringComparison.Ordinal)
                    && (status == "queued" || status == "running" || IsTerminal(status))
                    ? record
                    : null;
            }
            catch
            {
                return null;
            }
        }

        private static void SaveRecordLocked(JObject record)
        {
            SaveRecordValue(record);
            if (!string.IsNullOrEmpty(McpWriteExecutionId(record))) return;
            var jobId = record.Value<string>("job_id");
            var index = LoadIndexLocked();
            if (!index.Contains(jobId))
            {
                index.Add(jobId);
                SaveIndexLocked(index);
            }
        }

        private static void SaveRecordValue(JObject record)
        {
            var jobId = record.Value<string>("job_id");
            var executionId = McpWriteExecutionId(record);
            if (!string.IsNullOrEmpty(executionId))
            {
                if (!mcpWriteReceiptMemoryOnly)
                {
                    VRCForgeMcpCoreServer.WriteJsonAtomically(
                        Path.Combine(mcpWriteReceiptDirectory, jobId + ".json"), record);
                }
                CacheMcpWriteReceipt(record, executionId, jobId);
                return;
            }
            SessionState.SetString(RecordPrefix + jobId, record.ToString(Newtonsoft.Json.Formatting.None));
        }

        private static void CacheMcpWriteReceipt(JObject record, string executionId, string jobId)
        {
            McpWriteSnapshots[executionId] = record;
            McpWriteJobs[jobId] = record;
        }

        private static string McpWriteExecutionId(JObject record)
        {
            var operation = record["operation"] as JObject;
            var kind = operation?["kind"];
            var executionId = operation?["execution_id"];
            return kind?.Type == JTokenType.String && (string)kind == "mcp_write"
                && executionId?.Type == JTokenType.String
                ? (string)executionId : null;
        }

        private static JObject PublicMcpWriteSnapshot(JObject record)
        {
            var result = new JObject
            {
                ["schema"] = "vrcforge.write-operation.v1",
                ["jobId"] = record["job_id"]?.DeepClone() ?? JValue.CreateNull(),
                ["executionId"] = record["operation"]?["execution_id"]?.DeepClone() ?? JValue.CreateNull(),
                ["status"] = record["status"]?.DeepClone() ?? new JValue("unknown"),
                ["toolName"] = record["tool"]?.DeepClone() ?? JValue.CreateNull(),
            };
            if (string.Equals((string)record["status"], "done", StringComparison.Ordinal)) result["result"] = PublicWriteResult(record);
            if (record["error"] != null && record["error"].Type != JTokenType.Null) result["error"] = record["error"].DeepClone();
            return result;
        }

        // A persisted receipt may have been created by an older Core.
        private static JToken PublicWriteResult(JObject record)
        {
            var result = record["after"]?.DeepClone() ?? JValue.CreateNull();
            if (!(result is JObject envelope)) return result;
            if (record["journal_warnings"] is JArray warnings) AppendMcpWriteWarnings(envelope, warnings);
            return result;
        }

        private static List<string> LoadIndexLocked()
        {
            var raw = SessionState.GetString(IndexKey, string.Empty);
            if (string.IsNullOrWhiteSpace(raw))
            {
                return new List<string>();
            }
            try
            {
                return JArray.Parse(raw)
                    .Values<string>()
                    .Select(NormalizeJobId)
                    .Where(IsValidJobId)
                    .Distinct(StringComparer.Ordinal)
                    .ToList();
            }
            catch
            {
                SessionState.EraseString(IndexKey);
                return new List<string>();
            }
        }

        private static void SaveIndexLocked(IEnumerable<string> jobIds)
        {
            var retained = jobIds.Where(IsValidJobId).Distinct(StringComparer.Ordinal).ToArray();
            if (retained.Length == 0)
            {
                SessionState.EraseString(IndexKey);
                return;
            }
            SessionState.SetString(IndexKey, JArray.FromObject(retained).ToString(Newtonsoft.Json.Formatting.None));
        }

        private static JObject PublicPayload(JObject record)
        {
            var payload = new JObject
            {
                ["job_id"] = record["job_id"]?.DeepClone() ?? JValue.CreateNull(),
                ["tool"] = record["tool"]?.DeepClone(),
                ["before"] = record["before"]?.DeepClone() ?? new JObject(),
                ["after"] = PublicWriteResult(record),
                ["status"] = record["status"]?.DeepClone() ?? new JValue("failed"),
            };
            if (record["error"] != null && record["error"].Type != JTokenType.Null)
            {
                payload["error"] = record["error"].DeepClone();
            }
            return payload;
        }

        private static bool IsTerminal(string status)
        {
            return status == "done" || status == "failed" || status == "expired" || status == "unknown";
        }

        private static string NormalizeJobId(string value)
        {
            return (value ?? string.Empty).Trim().ToLowerInvariant();
        }

        private static bool TryReadUtc(string value, out DateTime parsed)
        {
            return DateTime.TryParse(
                value,
                CultureInfo.InvariantCulture,
                DateTimeStyles.RoundtripKind,
                out parsed);
        }
    }

    [VRCForgeCommand(
        toolId: "vrc_poll_job",
        Summary = "When to use: poll a job_id returned by an asynchronous VRCForge Unity tool. When NOT to use: do not start or retry writes, and do not treat a missing job after Editor restart as completion.",
        Access = VRCForgeCommandAccess.ReadOnly,
        Category = "diagnostics"
    )]
    public static class AsyncJobPollTool
    {
        public class Parameters
        {
            [VRCForgeInput("Exact async job id returned by the initiating tool.")]
            public string job_id { get; set; } = string.Empty;
        }

        public static object HandleCommand(JObject @params)
        {
            var jobId = (@params?["job_id"]?.ToString() ?? string.Empty).Trim().ToLowerInvariant();
            if (!UnityAsyncJobRegistry.IsValidJobId(jobId))
            {
                return VRCForgeToolResult.FailedWithCode(
                    "job_id_invalid",
                    "job_id must be exactly 32 hexadecimal characters.",
                    new { job_id = jobId });
            }

            var payload = UnityAsyncJobRegistry.Poll(jobId);
            if (payload == null)
            {
                payload = new JObject
                {
                    ["job_id"] = jobId,
                    ["before"] = JValue.CreateNull(),
                    ["after"] = JValue.CreateNull(),
                    ["status"] = "failed",
                    ["error"] = new JObject
                    {
                        ["code"] = "job_not_found",
                        ["message"] = "Async job was not found in this Unity Editor session.",
                        ["retryable"] = false,
                    },
                };
            }
            return VRCForgeToolResult.Completed("Read async Unity job state.", payload);
        }
    }
}
