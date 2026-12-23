using System;
using System.Collections.Generic;
using System.Linq;
using System.Net.Sockets;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using UnityEngine;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    public static partial class VRCForgeMcpCoreServer
    {
        private const string MinimumProtocolVersion = "2026-07-28";
        private const string MaximumProtocolVersion = "2026-07-28";
        private const string ApprovedExecutionMetaKey = "io.vrcforge/approvedExecution";
        private const int MaxConsumedExecutionIds = 4096;
        private static readonly HashSet<string> ConsumedExecutionIds =
            new HashSet<string>(StringComparer.Ordinal);
        private static readonly Queue<string> ConsumedExecutionOrder =
            new Queue<string>();
        private static VRCForgeToolDescriptor[] tools = new VRCForgeToolDescriptor[0];
        private static VRCForgeToolDescriptor[] SnapshotTools()
        {
            return VRCForgeMcpToolContract.Snapshot(
                issue => Debug.LogWarning("[VRCForge MCP] Tool registration: " + issue));
        }

        private static JObject InvokeTool(JObject parameters, TcpClient client, VRCForgeMcpConnectionSession session, bool modern)
        {
            if (parameters == null || parameters["name"] == null || parameters["name"].Type != JTokenType.String
                || (parameters["arguments"] != null && !(parameters["arguments"] is JObject)))
            {
                throw new VRCForgeMcpProtocolException();
            }
            var toolName = (string)parameters["name"];
            var arguments = parameters["arguments"] as JObject ?? new JObject();
            VRCForgeToolDescriptor descriptor;
            try
            {
                descriptor = FindTool(toolName);
            }
            catch (KeyNotFoundException)
            {
                return ToolError("unknown_tool", "Unknown VRCForge tool: " + toolName, modern, true);
            }

            if (IsRegisteredRead(descriptor, arguments))
            {
                return QueueInvocation(toolName, arguments, null, InvocationLane.DirectRead, client, null, modern);
            }

            var metadata = parameters["_meta"] as JObject;
            // Pre-204 Apps expect preview digests and cannot bind a GUID-only copy.
            if (toolName == SceneAssetDuplicateTool.ToolName
                && (!int.TryParse(metadata?["io.vrcforge/toolContractVersion"]?.ToString(), out var revision) || revision < 204))
            {
                return ToolError("unity_app_upgrade_required",
                    "场景复制契约 204 是破坏性升级。请更新 VRCForge App，并同步更新配套的 Unity 插件 VRCForge.unitypackage。", modern, true);
            }
            var executionContext = metadata == null ? null : metadata[ApprovedExecutionMetaKey] as JObject;
            if (executionContext == null)
            {
                return ToolError("managed_write_required", "This tool requires a one-use managed write authorization.", modern, true);
            }
            var explicitMetaToken = metadata != null && metadata["io.vrcforge/sessionToken"]?.Type == JTokenType.String
                ? (string)metadata["io.vrcforge/sessionToken"]
                : null;
            var explicitContextToken = executionContext["sessionToken"]?.Type == JTokenType.String
                ? (string)executionContext["sessionToken"]
                : null;
            var requestSessionToken = explicitMetaToken ?? explicitContextToken ?? session?.SessionToken ?? string.Empty;
            if (!IsSessionTokenAuthorized(requestSessionToken))
            {
                return ToolError("managed_peer_ineligible", "The authenticated loopback backend peer does not have a valid paired Core session token.", modern, true);
            }

            var laneName = (string)executionContext["lane"];
            InvocationLane lane;
            if (string.Equals(laneName, "app_preview", StringComparison.Ordinal))
            {
                lane = InvocationLane.AppPreview;
                if (!HasAllowedPreviewRequest(descriptor, arguments))
                {
                    return ToolError("preview_not_allowed", "The App preview request is not allowed.", modern, true);
                }
            }
            else if (string.Equals(laneName, "app_safety_control", StringComparison.Ordinal))
            {
                lane = InvocationLane.AppSafetyControl;
                if (!IsSafetyControlRequest(descriptor, arguments))
                {
                    return ToolError("safety_control_not_allowed", "The App safety-control tool is not allowed.", modern, true);
                }
            }
            else if (descriptor.JobPollLane != null && string.Equals(laneName, descriptor.JobPollLane, StringComparison.Ordinal))
            {
                lane = InvocationLane.AppJobPoll;
                if (!IsJobPollRequest(arguments) || !ValidateManagedAppInstanceContext(executionContext))
                {
                    return ToolError(laneName.Substring("app_".Length) + "_not_allowed",
                        "The App job poll requires a job ID for the paired Unity instance.", modern, true);
                }
            }
            else if (string.Equals(laneName, "approved_write", StringComparison.Ordinal))
            {
                lane = InvocationLane.ApprovedWrite;
                if (!ValidateManagedWriteExecutionContext(executionContext, descriptor, false, out _))
                {
                    return ToolError("approved_execution_invalid", "The approved execution context is invalid.", modern, true);
                }
            }
            else if (string.Equals(laneName, "external_mcp_write", StringComparison.Ordinal))
            {
                lane = InvocationLane.ExternalMcpWrite;
                if (!ValidateManagedWriteExecutionContext(executionContext, descriptor, true, out var externalExecutionFailure))
                {
                    return ToolError(
                        "external_mcp_execution_" + externalExecutionFailure,
                        "The external MCP execution context was rejected before the Unity tool started.",
                        modern,
                        true);
                }
            }
            else
            {
                return ToolError("app_lane_invalid", "The VRCForge App execution lane is invalid.", modern, true);
            }

            var asyncWrite = modern
                && metadata != null
                && metadata["io.vrcforge/asyncWrite"] != null
                && metadata["io.vrcforge/asyncWrite"].Type == JTokenType.Boolean
                && metadata["io.vrcforge/asyncWrite"].Value<bool>()
                && (lane == InvocationLane.ApprovedWrite || lane == InvocationLane.ExternalMcpWrite);
            return QueueInvocation(toolName, arguments, executionContext, lane, client, requestSessionToken, modern, asyncWrite);
        }

        private static bool IsRegisteredRead(VRCForgeToolDescriptor descriptor, JObject arguments)
        {
            if (descriptor.Permission == VRCForgeCommandAccess.ReadOnly)
                return true;

            var reportOnly = arguments["outputPath"]?.Type == JTokenType.String
                && string.IsNullOrEmpty(arguments.Value<string>("outputPath"))
                && HasCanonicalControl(arguments, "outputPath");
            var noRefresh = HasBooleanValue(arguments, "refreshAssets", false);
            switch (descriptor.ReadMode)
            {
                case VRCForgeReadMode.ReportOnly:
                    return reportOnly;
                case VRCForgeReadMode.ReportWithoutRefresh:
                    return reportOnly && noRefresh;
                case VRCForgeReadMode.PayloadOnly:
                    return reportOnly && noRefresh && HasBooleanValue(arguments, "returnPayloadOnly", true);
                case VRCForgeReadMode.AnimationReport:
                    return reportOnly && noRefresh
                        && (!AnimationBindingReadSelection.Requested(arguments)
                            || AnimationBindingReadSelection.ValidReadArguments(arguments));
                case VRCForgeReadMode.StatusOnly:
                    return HasBooleanValue(arguments, "statusOnly", true);
                default:
                    return false;
            }
        }

        private static bool HasNonEmptyString(JObject arguments, string name)
        {
            return arguments[name]?.Type == JTokenType.String
                && !string.IsNullOrWhiteSpace(arguments.Value<string>(name));
        }

        private static bool HasBooleanValue(JObject arguments, string name, bool value)
        {
            return arguments[name]?.Type == JTokenType.Boolean && arguments.Value<bool>(name) == value
                && HasCanonicalControl(arguments, name);
        }

        private static bool HasCanonicalControl(JObject arguments, string name)
        {
            // Typed command DTOs bind names case-insensitively. An alternate
            // spelling could override a checked routing control in a handler.
            return !arguments.Properties().Any(property => property.Name != name
                && string.Equals(property.Name, name, StringComparison.OrdinalIgnoreCase));
        }

        private static bool HasAllowedPreviewRequest(VRCForgeToolDescriptor descriptor, JObject arguments)
        {
            if (descriptor.PreviewMode == VRCForgePreviewMode.None || !HasBooleanValue(arguments, "preview", true))
                return false;
            var jobId = arguments["jobId"];
            if (descriptor.JobPollLane != null && (!HasCanonicalControl(arguments, "jobId")
                || (jobId != null && (jobId.Type != JTokenType.String || !string.IsNullOrWhiteSpace((string)jobId)))))
                return false;
            return descriptor.PreviewMode != VRCForgePreviewMode.RestoreBackup
                || (HasOptionalFalseControl(arguments, "allowProjectMismatch")
                    && HasOptionalFalseControl(arguments, "allowOverwriteChanged"));
        }

        private static bool HasOptionalFalseControl(JObject arguments, string name)
        {
            return arguments[name] == null ? HasCanonicalControl(arguments, name) : HasBooleanValue(arguments, name, false);
        }

        private static bool IsSafetyControlRequest(VRCForgeToolDescriptor descriptor, JObject arguments)
        {
            if (!HasNonEmptyString(arguments, "projectPath"))
                return false;
            if (descriptor.SafetyControl == VRCForgeSafetyControl.PrepareCheckpoint)
            {
                return (arguments["persistOpenScenes"] == null && arguments["sceneNameStem"] == null)
                    || (HasBooleanValue(arguments, "persistOpenScenes", true)
                        && HasNonEmptyString(arguments, "sceneNameStem"));
            }
            if (descriptor.SafetyControl != VRCForgeSafetyControl.RestoreCheckpoint || !HasNonEmptyString(arguments, "phase"))
                return false;
            switch (arguments.Value<string>("phase"))
            {
                case "prepare_restore":
                    return true;
                case "reload":
                    return arguments["scenePaths"] is JArray scenes
                        && scenes.All(scene => scene.Type == JTokenType.String)
                        && arguments["activeScenePath"]?.Type == JTokenType.String
                        && arguments["refreshAssets"]?.Type == JTokenType.Boolean;
                case "rollback_scene":
                    return HasNonEmptyString(arguments, "journalEntryId")
                        || (arguments["journalEntryIds"] is JArray ids && ids.Count > 0);
                default:
                    return false;
            }
        }

        private static bool IsJobPollRequest(JObject arguments)
        {
            return arguments["jobId"]?.Type == JTokenType.String
                && Guid.TryParseExact(arguments.Value<string>("jobId"), "N", out _)
                && HasCanonicalControl(arguments, "jobId");
        }

        private static VRCForgeToolDescriptor FindTool(string name)
        {
            foreach (var descriptor in tools)
            {
                if (string.Equals(descriptor.Name, name, StringComparison.Ordinal))
                {
                    return descriptor;
                }
            }
            throw new KeyNotFoundException();
        }

        private static bool IsInvocationStillAuthorized(
            PendingInvocation pending,
            VRCForgeToolDescriptor descriptor)
        {
            if (pending.Lane == InvocationLane.DirectRead)
                return IsRegisteredRead(descriptor, pending.Arguments);

            if (!IsSessionTokenAuthorized(pending.SessionToken))
            {
                LastAuthorizationFailure = "session-token-invalid";
                return false;
            }
            switch (pending.Lane)
            {
                case InvocationLane.AppPreview:
                    return HasAllowedPreviewRequest(descriptor, pending.Arguments);
                case InvocationLane.AppSafetyControl:
                    return IsSafetyControlRequest(descriptor, pending.Arguments);
                case InvocationLane.AppJobPoll:
                    return IsJobPollRequest(pending.Arguments)
                        && ValidateManagedAppInstanceContext(pending.ExecutionContext);
                case InvocationLane.ApprovedWrite:
                case InvocationLane.ExternalMcpWrite:
                    if (!ValidateManagedWriteExecutionContext(pending.ExecutionContext, descriptor,
                        pending.Lane == InvocationLane.ExternalMcpWrite, out LastAuthorizationFailure))
                        return false;
                    if (ConsumeApprovedExecutionId((string)pending.ExecutionContext["executionId"]))
                        return true;
                    LastAuthorizationFailure = "replayed";
                    return false;
                default:
                    return false;
            }
        }

        private static bool ValidateManagedAppInstanceContext(JObject context)
        {
            return context != null
                && context["projectId"]?.Type == JTokenType.String
                && context["instanceId"]?.Type == JTokenType.String
                && string.Equals(context.Value<string>("projectId"), descriptorProjectId, StringComparison.Ordinal)
                && string.Equals(context.Value<string>("instanceId"), descriptorInstanceId, StringComparison.Ordinal);
        }

        private static string LastAuthorizationFailure = "never-run";

        private static bool ValidateManagedWriteExecutionContext(
            JObject context,
            VRCForgeToolDescriptor descriptor,
            bool externalMcp,
            out string failureCode)
        {
            failureCode = "context_invalid";
            if (context == null)
            {
                failureCode = "context_missing";
                return false;
            }
            try
            {
                var executionId = RequiredBoundedString(context, "executionId", 128);
                var operationId = externalMcp
                    ? RequiredBoundedString(context, "operationId", 256)
                    : null;
                var approvalId = externalMcp
                    ? null
                    : RequiredBoundedString(context, "approvalId", 256);
                var checkpointRequired = true;
                if (!externalMcp && context["checkpointRequired"] != null)
                {
                    if (context["checkpointRequired"].Type != JTokenType.Boolean)
                    {
                        failureCode = "checkpoint_required_invalid";
                        return false;
                    }
                    checkpointRequired = context["checkpointRequired"].Value<bool>();
                }
                var checkpointId = externalMcp
                    ? null
                    : RequiredBoundedString(context, "checkpointId", 256);
                var targetTool = RequiredBoundedString(context, "targetTool", 128);
                var boundUnityTool = RequiredBoundedString(context, "unityToolName", 128);
                var projectId = RequiredBoundedString(context, "projectId", 64);
                var instanceId = RequiredBoundedString(context, "instanceId", 128);
                if (string.IsNullOrEmpty(executionId)
                    || (externalMcp && string.IsNullOrEmpty(operationId))
                    || (!externalMcp && string.IsNullOrEmpty(approvalId))
                    || (!externalMcp && checkpointRequired && string.IsNullOrEmpty(checkpointId)))
                {
                    failureCode = "identity_invalid";
                    return false;
                }
                if (externalMcp && (context["approvalId"] != null || context["checkpointId"] != null))
                {
                    failureCode = "internal_fields_present";
                    return false;
                }
                if (descriptor.Permission != VRCForgeCommandAccess.RequiresApproval
                    || descriptor.SafetyControl != VRCForgeSafetyControl.None)
                {
                    failureCode = "tool_not_approved";
                    return false;
                }
                if (!string.Equals(targetTool, descriptor.Name, StringComparison.Ordinal)
                    || !string.Equals(boundUnityTool, descriptor.Name, StringComparison.Ordinal))
                {
                    failureCode = "tool_mismatch";
                    return false;
                }
                if (!string.Equals(projectId, descriptorProjectId, StringComparison.Ordinal))
                {
                    failureCode = "project_mismatch";
                    return false;
                }
                if (!string.Equals(instanceId, descriptorInstanceId, StringComparison.Ordinal))
                {
                    failureCode = "instance_mismatch";
                    return false;
                }
                lock (Gate)
                {
                    if (ConsumedExecutionIds.Contains(executionId))
                    {
                        failureCode = "replayed";
                        return false;
                    }
                }
                failureCode = string.Empty;
                return true;
            }
            catch (Exception)
            {
                failureCode = "context_invalid";
                return false;
            }
        }

        private static string RequiredBoundedString(JObject value, string name, int maxLength)
        {
            var tokenValue = value[name];
            if (tokenValue == null || tokenValue.Type != JTokenType.String)
            {
                return null;
            }
            var text = (string)tokenValue;
            return string.IsNullOrWhiteSpace(text) || text.Length > maxLength ? null : text;
        }

        private static bool ConsumeApprovedExecutionId(string executionId)
        {
            if (string.IsNullOrEmpty(executionId))
            {
                return false;
            }
            lock (Gate)
            {
                if (ConsumedExecutionIds.Contains(executionId))
                {
                    return false;
                }
                while (ConsumedExecutionIds.Count >= MaxConsumedExecutionIds
                    && ConsumedExecutionOrder.Count > 0)
                {
                    var oldest = ConsumedExecutionOrder.Dequeue();
                    ConsumedExecutionIds.Remove(oldest);
                }
                ConsumedExecutionIds.Add(executionId);
                ConsumedExecutionOrder.Enqueue(executionId);
                return true;
            }
        }

        private static JObject ToolResult(object value, bool modern)
        {
            var commandResult = value as VRCForgeToolResult;
            var tokenValue = commandResult != null
                ? commandResult.ToStructuredContent()
                : value == null ? JValue.CreateNull() : JToken.FromObject(value);
            var isError = commandResult != null && !commandResult.IsSuccessful;
            var structured = tokenValue as JObject ?? new JObject { ["result"] = tokenValue.DeepClone() };
            if (commandResult == null && ToolFailureGuidance.IsFailure(structured))
            {
                isError = true;
            }
            var result = new JObject
            {
                ["content"] = new JArray
                {
                    new JObject
                    {
                        ["type"] = "text",
                        ["text"] = tokenValue.ToString(Formatting.None),
                    },
                },
                ["structuredContent"] = structured,
                ["isError"] = isError,
            };
            if (modern)
            {
                result["resultType"] = "complete";
            }
            return result;
        }

        private static JObject ToolError(
            string code,
            string message,
            bool modern,
            bool noWriteProven = false,
            Exception exception = null)
        {
            if (exception != null && exception.InnerException != null)
            {
                var root = exception.GetBaseException();
                var rootMessage = root.Message ?? string.Empty;
                var context = message ?? string.Empty;
                message = root.GetType().Name + ": "
                    + rootMessage.Substring(0, Math.Min(800, rootMessage.Length))
                    + " Context: " + context.Substring(0, Math.Min(1600, context.Length));
            }
            var structured = new JObject
            {
                ["success"] = false,
                ["code"] = code,
                ["errorCode"] = code,
                ["error"] = message,
                ["failureLayer"] = noWriteProven ? "unity_core_pre_route" : "unity_tool_handler",
                ["failurePhase"] = noWriteProven ? "before_tool_routing" : "tool_handler_exception",
                ["toolRoutingStarted"] = !noWriteProven,
                ["mutationStarted"] = noWriteProven ? new JValue(false) : JValue.CreateNull(),
                ["committed"] = noWriteProven ? new JValue(false) : JValue.CreateNull(),
                ["commitState"] = noWriteProven ? "not_started" : "unknown",
                ["requestMayHaveCommitted"] = !noWriteProven,
                ["checkpointRecoveryRequired"] = false,
                ["temporaryCleanupRequired"] = false,
            };
            if (exception != null)
            {
                // Keep the handler's exact failure facts available to both
                // internal and external agents.  The bounded chain is enough
                // to diagnose reflection/TargetInvocationException wrappers
                // without returning an unbounded Unity stack trace.
                var chain = new JArray();
                var current = exception;
                var depth = 0;
                while (current != null && depth++ < 6)
                {
                    chain.Add(new JObject
                    {
                        ["type"] = current.GetType().FullName ?? current.GetType().Name,
                        ["message"] = (current.Message ?? string.Empty).Substring(0, Math.Min(800, (current.Message ?? string.Empty).Length)),
                    });
                    current = current.InnerException;
                }
                structured["handlerException"] = new JObject
                {
                    ["type"] = exception.GetType().FullName ?? exception.GetType().Name,
                    ["message"] = (exception.Message ?? string.Empty).Substring(0, Math.Min(800, (exception.Message ?? string.Empty).Length)),
                    ["innerChain"] = chain,
                };
                structured["diagnostics"] = new JObject
                {
                    ["schema"] = "vrcforge.unity_tool_handler_diagnostics.v1",
                    ["handlerException"] = structured["handlerException"].DeepClone(),
                };
                structured["failureCause"] = new JObject
                {
                    ["code"] = code,
                    ["message"] = (exception.Message ?? message).Substring(0, Math.Min(800, (exception.Message ?? message).Length)),
                    ["failureLayer"] = "unity_tool_handler",
                    ["failurePhase"] = "tool_handler_exception",
                };
                structured["rootCause"] = structured["failureCause"].DeepClone();
                var rootException = exception.GetBaseException();
                structured["rootCause"]["type"] = rootException.GetType().FullName ?? rootException.GetType().Name;
                structured["rootCause"]["message"] = (rootException.Message ?? message).Substring(
                    0, Math.Min(800, (rootException.Message ?? message).Length));
                structured["failedStep"] = "unity_tool_handler";
            }
            var result = new JObject
            {
                ["content"] = new JArray
                {
                    new JObject { ["type"] = "text", ["text"] = structured.ToString(Newtonsoft.Json.Formatting.None) },
                },
                ["structuredContent"] = structured,
                ["isError"] = true,
            };
            if (modern)
            {
                result["resultType"] = "complete";
            }
            return result;
        }

        private static bool IsPlanningTool(VRCForgeToolDescriptor descriptor)
        {
            return descriptor.Permission == VRCForgeCommandAccess.ReadOnly || descriptor.ReadMode != VRCForgeReadMode.None;
        }

        private static JObject ToolsListResult(bool modern, string exposureLayer)
        {
            var result = new JArray();
            var orderedTools = new List<VRCForgeToolDescriptor>(tools);
            orderedTools.Sort((left, right) => string.CompareOrdinal(left.Name, right.Name));
            foreach (var descriptor in orderedTools)
            {
                if (string.Equals(exposureLayer, "planning", StringComparison.Ordinal)
                    && !IsPlanningTool(descriptor))
                {
                    continue;
                }
                var annotations = new JObject();
                if (descriptor.Permission == VRCForgeCommandAccess.ReadOnly)
                {
                    annotations["readOnlyHint"] = true;
                }
                else
                {
                    annotations["destructiveHint"] = true;
                }
                var writeTool = descriptor.Permission != VRCForgeCommandAccess.ReadOnly;
                var planningCapable = IsPlanningTool(descriptor);
                var whenToUse = descriptor.Description;
                var whenNotToUse = writeTool && planningCapable
                    ? "During planning, do not request an output path or any project mutation; output-producing variants require a managed execution lane."
                    : writeTool
                    ? "Do not use while planning, for hypothetical or quoted requests, or without an explicit project change request and a managed execution lane."
                    : "Do not use for general questions, quoted examples, hypothetical requests, or when the user explicitly forbids project inspection.";
                var negativeExample = writeTool && planningCapable
                    ? "Negative example: Run " + descriptor.Name + " during planning and save its report into Assets."
                    : writeTool
                    ? "Negative example: Explain " + descriptor.Name + " conceptually, but do not modify the Unity project."
                    : "Negative example: Mention " + descriptor.Name + " without inspecting the current Unity project.";
                var description = "When to use: " + whenToUse + "\nWhen NOT to use: "
                    + whenNotToUse + "\n" + negativeExample;
                var metadata = new JObject
                {
                    ["permission"] = descriptor.Permission.ToString(),
                    ["group"] = descriptor.Group,
                    ["whenToUse"] = whenToUse,
                    ["doNotUse"] = whenNotToUse + " " + negativeExample,
                    ["negativeExample"] = negativeExample.Substring("Negative example: ".Length),
                    ["exposureLayer"] = planningCapable
                        ? "planning" : "execution",
                    ["poll"] = descriptor.RequiresPolling
                        ? new JObject { ["action"] = descriptor.PollAction, ["maxSeconds"] = descriptor.MaxPollSeconds }
                        : JValue.CreateNull()
                };
                if (writeTool && descriptor.SafetyControl == VRCForgeSafetyControl.None && !descriptor.RequiresPolling)
                    metadata["io.vrcforge/asyncWrite"] = true;
                result.Add(new JObject
                {
                    ["name"] = descriptor.Name,
                    ["description"] = description,
                    ["inputSchema"] = descriptor.Name == GetPropertyTool.ToolName
                        ? UnityComponentPropertyBatch.CreateInputSchema(descriptor.CreateInputSchema())
                        : descriptor.CreateInputSchema(),
                    ["annotations"] = annotations,
                    ["_meta"] = metadata
                });
            }
            var response = new JObject { ["tools"] = result, ["enabledModules"] = new JArray(VRCForgeMcpToolContract.EnabledModules), ["exposureLayer"] = exposureLayer };
            if (modern)
            {
                response["ttlMs"] = 3000;
                response["cacheScope"] = "private";
            }
            return response;
        }
    }
}
