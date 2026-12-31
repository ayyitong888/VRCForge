using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.IO;
using System.Globalization;
using System.Linq;
using System.Net;
using System.Net.Sockets;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEngine;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    public static partial class VRCForgeMcpCoreServer
    {
        private const int InvocationQueueTimeoutMilliseconds = 120000;
        private static readonly ConcurrentQueue<PendingInvocation> ReadInvocations = new ConcurrentQueue<PendingInvocation>();
        private static readonly ConcurrentQueue<PendingInvocation> WriteInvocations = new ConcurrentQueue<PendingInvocation>();
        private static readonly ConcurrentDictionary<string, PendingInvocation> McpWriteSubmissions =
            new ConcurrentDictionary<string, PendingInvocation>(StringComparer.Ordinal);
        private static readonly object SubmissionGate = new object();
        private static bool executingWrite;
        // The editor thread owns these records. Socket threads read an immutable snapshot.
        private static readonly Dictionary<string, JObject> ActiveWriteOwners = new Dictionary<string, JObject>();
        private static JObject publishedWriteOwner;
        internal static void ResumeWriteOwner(string tool, JObject owner)
        {
            ActiveWriteOwners[tool] = owner;
            Volatile.Write(ref publishedWriteOwner, owner);
        }
        internal static JObject CurrentWriteOwner => Volatile.Read(ref publishedWriteOwner);

        private enum InvocationLane
        {
            DirectRead,
            AppPreview,
            AppSafetyControl,
            AppJobPoll,
            ApprovedWrite,
            ExternalMcpWrite,
        }

        private sealed class PendingInvocation
        {
            public string ToolName;
            public JObject Arguments;
            public JObject ExecutionContext;
            public InvocationLane Lane;
            public string SessionToken;
            public bool Modern;
            public bool AsyncWrite;
            public string ExecutionId;
            public string JobId;
            public long QueueEditorTick;
            public readonly ManualResetEventSlim Completion = new ManualResetEventSlim(false);
            public JObject Response;
            public int State;
        }

        private static int mainThreadId;
        internal static bool SimulateIsCompilingForTesting;
        private static SynchronizationContext editorSynchronizationContext;
        private static long editorUpdateTick;

        [InitializeOnLoadMethod]
        private static void RegisterEditorDomainInvocationPump()
        {
            mainThreadId = Thread.CurrentThread.ManagedThreadId;
            LoadSessionStateOnMainThread(allowCreateInstanceId: false);
            EnsureInvocationPumpRegistered();
            EditorApplication.quitting -= HandleEditorQuitting;
            EditorApplication.quitting += HandleEditorQuitting;
            EditorApplication.playModeStateChanged -= HandlePlayModeStateChanged;
            EditorApplication.playModeStateChanged += HandlePlayModeStateChanged;
        }

        private static void HandlePlayModeStateChanged(PlayModeStateChange state)
        {
            // Enter/exit Play Mode can replace Editor callbacks without a C#
            // domain reload. Rebind the Core pump on the next editor turn so
            // the listener cannot remain alive while Unity calls stop draining.
            ScheduleInvocationPumpRegistration();
        }

        internal static void EnsureInvocationPumpRegistered()
        {
            if (SynchronizationContext.Current != null)
            {
                editorSynchronizationContext = SynchronizationContext.Current;
            }
            // The main-thread pump belongs to the Unity editor domain, not to
            // any listener instance. Register it before Bootstrap can start a
            // listener from an update callback, so a successful Start never
            // depends on mutating the update delegate during its dispatch.
            EditorApplication.update -= OnEditorUpdate;
            EditorApplication.update += OnEditorUpdate;
        }

        private static void OnEditorUpdate()
        {
            Interlocked.Increment(ref editorUpdateTick);
            DrainInvocations();
        }

        internal static void ScheduleInvocationPumpRegistration()
        {
            EditorApplication.delayCall -= EnsureInvocationPumpRegistered;
            EditorApplication.delayCall += EnsureInvocationPumpRegistered;
        }

        internal static bool TryPostToEditor(Action callback)
        {
            if (callback == null)
            {
                return false;
            }
            var context = editorSynchronizationContext;
            if (context == null)
            {
                return false;
            }
            try
            {
                context.Post(_ => callback(), null);
                return true;
            }
            catch (InvalidOperationException)
            {
                return false;
            }
        }

        private static void RequestInvocationDrain()
        {
            var context = editorSynchronizationContext;
            if (context == null)
            {
                return;
            }
            try
            {
                context.Post(_ => DrainInvocations(), null);
            }
            catch (InvalidOperationException)
            {
                // The editor update registration remains the bounded fallback
                // if Unity is replacing its synchronization context.
            }
        }

        private static JObject QueueInvocation(
            string toolName,
            JObject arguments,
            JObject executionContext,
            InvocationLane lane,
            TcpClient client,
            string sessionToken,
            bool modern,
            bool asyncWrite = false)
        {
            var pending = new PendingInvocation
            {
                ToolName = toolName,
                Arguments = (JObject)arguments.DeepClone(),
                ExecutionContext = executionContext == null ? null : (JObject)executionContext.DeepClone(),
                Lane = lane,
                SessionToken = sessionToken,
                Modern = modern,
                AsyncWrite = asyncWrite,
            };
            if (asyncWrite)
                return QueueMcpWriteExecution(pending);

            var queue = lane == InvocationLane.DirectRead || lane == InvocationLane.AppJobPoll
                ? ReadInvocations : WriteInvocations;
            queue.Enqueue(pending);
            RequestInvocationDrain();
            var deadline = DateTime.UtcNow.AddMilliseconds(InvocationQueueTimeoutMilliseconds);
            while (!pending.Completion.Wait(50))
            {
                if ((stopping || DateTime.UtcNow >= deadline || PeerDisconnected(client))
                    && Interlocked.CompareExchange(ref pending.State, 3, 0) == 0)
                {
                    return QueuedInvocationError(modern, lane);
                }
            }
            return pending.Response ?? QueuedInvocationError(modern, lane);
        }

        private static JObject QueuedInvocationError(bool modern, InvocationLane lane)
        {
            var result = ToolError("cancelled_before_dispatch", "The queued Unity request did not start.", modern, true);
            var owner = Volatile.Read(ref publishedWriteOwner);
            if (owner != null && lane != InvocationLane.DirectRead && lane != InvocationLane.AppJobPoll)
            {
                var content = (JObject)result["structuredContent"];
                content["writeOwner"] = owner.DeepClone();
                result["content"][0]["text"] = content.ToString(Formatting.None);
            }
            return result;
        }

        private static bool PeerDisconnected(TcpClient client)
        {
            if (client == null) return false;
            try { return client.Client == null || (client.Client.Poll(0, SelectMode.SelectRead) && client.Client.Available == 0); }
            catch (SocketException) { return true; }
            catch (ObjectDisposedException) { return true; }
        }

        private static bool IsEditorCompiling()
        {
            return SimulateIsCompilingForTesting || EditorApplication.isCompiling;
        }

        private static JObject RefreshWriteOwner()
        {
            JObject owner = null;
            foreach (var descriptor in tools)
            {
                if (descriptor.HasActiveWrite == null) continue;
                if (!descriptor.HasActiveWrite())
                {
                    ActiveWriteOwners.Remove(descriptor.Name);
                    continue;
                }
                if (owner == null)
                    owner = ActiveWriteOwners.TryGetValue(descriptor.Name, out var known)
                        ? known
                        : new JObject { ["source"] = "unity", ["tool"] = descriptor.Name };
            }
            Volatile.Write(ref publishedWriteOwner, owner);
            return owner;
        }

        private static JObject InvocationWriteOwner(PendingInvocation pending)
        {
            var owner = new JObject
            {
                ["source"] = "unity",
                ["tool"] = pending.ToolName,
                ["startedAt"] = DateTimeOffset.UtcNow.ToString("o", CultureInfo.InvariantCulture),
            };
            foreach (var key in new[] { "chatId", "sessionId", "turnId", "clientTurnId" })
            {
                if (pending.ExecutionContext?[key]?.Type == JTokenType.String)
                    owner[key] = pending.ExecutionContext[key].DeepClone();
            }
            return owner;
        }

        internal static int PendingInvocationCountForTesting => ReadInvocations.Count + WriteInvocations.Count;

        internal static void DrainForTesting()
        {
            Interlocked.Increment(ref editorUpdateTick);
            DrainInvocations();
        }

        private static void DrainInvocations()
        {
            if (executingWrite) return;
            // Expired requests are no longer queued work, even while an async write owns Unity.
            lock (SubmissionGate)
            {
                while (WriteInvocations.TryPeek(out var expired) && Volatile.Read(ref expired.State) == 3
                    && WriteInvocations.TryDequeue(out var dropped))
                    dropped.Completion.Set();
            }
            // Bound the batch so sustained reads cannot starve the editor or
            // the next eligible write. Neither queued nor waiting writes own the read lane.
            for (var count = 0; count < 16 && ReadInvocations.TryDequeue(out var read); count++)
                ExecuteInvocation(read, false);
            if (!WriteInvocations.TryPeek(out var next)
                || IsEditorCompiling() || RefreshWriteOwner() != null
                || (next.AsyncWrite && next.QueueEditorTick >= editorUpdateTick)
                || !WriteInvocations.TryDequeue(out var write)) return;
            ExecuteInvocation(write, true);
        }

        private static void ExecuteInvocation(PendingInvocation pending, bool writeLane)
        {
            // Publish before claiming the queue entry. Once claimed, queued cancellation
            // can no longer win, even during revalidation or before MarkRunning returns.
            JObject owner = null;
            var batch = pending.ToolName == ExecuteTransactionTool.ToolName ? pending.Arguments :
                pending.ToolName == RuntimeObservationStartTool.ToolName ? pending.Arguments["stateBatch"] as JObject : null;
            if (writeLane && batch != null)
            {
                owner = InvocationWriteOwner(pending);
                var stop = new RuntimeObservation.BatchStop();
                // Annotations stay in-process and cannot be supplied in the wire JSON.
                batch.AddAnnotation(stop);
                owner.AddAnnotation(stop);
                Volatile.Write(ref publishedWriteOwner, owner);
            }
            if (Interlocked.CompareExchange(ref pending.State, 1, 0) != 0)
            {
                if (owner != null) RefreshWriteOwner();
                pending.Completion.Set();
                return;
            }
            var handlerStarted = false;
            var consoleCursor = 0L;
            VRCForgeToolDescriptor descriptor = null;
            bool deferred = false;
            executingWrite = writeLane;
            try
            {
                if (!writeLane && pending.ToolName == EngramRead.Method)
                {
                    pending.Response = IsSessionTokenAuthorized(pending.SessionToken)
                        ? EngramRead.Read(pending.Arguments) : new JObject { ["error"] = "session_expired" };
                    return;
                }
                descriptor = FindTool(pending.ToolName);
                if (!IsInvocationStillAuthorized(pending, descriptor))
                {
                    pending.Response = ToolError(
                        "invocation_revalidation_failed",
                        "VRCForge tool authorization changed before execution. reason=" + LastAuthorizationFailure,
                        pending.Modern,
                        true);
                    return;
                }
                if (pending.AsyncWrite)
                    UnityAsyncJobRegistry.MarkRunning(pending.JobId);
                consoleCursor = InvocationConsoleCapture.Begin();
                handlerStarted = true;
                var compiling = !writeLane && IsEditorCompiling();
                if (!writeLane) owner = RefreshWriteOwner();
                else if (owner == null)
                {
                    owner = InvocationWriteOwner(pending);
                    Volatile.Write(ref publishedWriteOwner, owner);
                }
                var result = descriptor.Handler.Invoke(null, new object[] { pending.Arguments });
                if (writeLane && result is UnityEditPlan plan)
                {
                    deferred = true;
                    EditorApplication.delayCall += () =>
                    {
                        try { pending.Response = ToolResult(plan.FinishBacking(), pending.Modern); }
                        finally { Complete(); }
                    };
                    return;
                }
                pending.Response = ToolResult(result, pending.Modern);
                if (!writeLane && (compiling || owner != null || !WriteInvocations.IsEmpty))
                {
                    var content = (JObject)pending.Response["structuredContent"];
                    content["editorState"] = new JObject
                    {
                        ["isCompiling"] = compiling,
                        ["writeInProgress"] = owner != null,
                        ["writeQueued"] = !WriteInvocations.IsEmpty,
                    };
                    if (owner != null) content["editorState"]["writeOwner"] = owner.DeepClone();
                    pending.Response["content"][0]["text"] = content.ToString(Formatting.None);
                }
            }
            catch (Exception exception)
            {
                pending.Response = ToolError(
                    handlerStarted ? "tool_handler_exception" : "invocation_not_started",
                    handlerStarted ? "VRCForge tool execution failed in the Unity tool handler." : "The queued Unity tool handler did not start.",
                    pending.Modern, !handlerStarted, exception);
            }
            finally { if (!deferred) Complete(); }

            void Complete()
            {
                if (handlerStarted) AttachInvocationConsole(pending.Response, consoleCursor);
                if (writeLane && handlerStarted && descriptor.HasActiveWrite?.Invoke() == true)
                {
                    var jobId = pending.Response?["structuredContent"]?["data"]?["jobId"];
                    if (jobId?.Type == JTokenType.String) owner = new JObject(owner) { ["jobId"] = jobId.DeepClone() };
                    ActiveWriteOwners[descriptor.Name] = owner;
                }
                executingWrite = false;
                if (writeLane) RefreshWriteOwner();
                if (pending.AsyncWrite)
                    PersistQueuedWriteResult(pending);
                else if (handlerStarted && (pending.Lane == InvocationLane.ApprovedWrite || pending.Lane == InvocationLane.ExternalMcpWrite))
                    UnityAsyncJobRegistry.AttachMcpWriteRestoreWarning(pending.Response);
                Volatile.Write(ref pending.State, 2);
                pending.Completion.Set();
            }
        }

        private static void AttachInvocationConsole(JObject response, long cursor)
        {
            var structured = (JObject)response["structuredContent"];
            var payload = structured["data"] as JObject ?? structured;
            JObject console;
            try { console = InvocationConsoleCapture.End(cursor); }
            catch (Exception) { console = new JObject { ["available"] = false }; }
            if (console["entries"] is JArray entries && entries.Count == 0 && console.Value<bool>("truncated") == false)
                return;
            payload["invocationConsole"] = console;
            response["content"][0]["text"] = structured.ToString(Formatting.None);
        }

        private static JObject RequestBuildTestStop(JObject parameters, VRCForgeMcpConnectionSession session)
        {
            var context = parameters?["_meta"]?[ApprovedExecutionMetaKey] as JObject;
            var owner = Volatile.Read(ref publishedWriteOwner);
            var requested = IsSessionTokenAuthorized(session.SessionToken)
                && ValidateManagedAppInstanceContext(context)
                && (string)owner?["tool"] is string tool
                && new[] { "sessionId", "turnId", "clientTurnId" }.All(key =>
                    HasNonEmptyString(parameters, key) && JToken.DeepEquals(parameters[key], owner[key]))
                && ((string)owner["jobId"] is string jobId
                    ? BuildTestJobs.RequestStop(tool, jobId)
                    : owner.Annotation<RuntimeObservation.BatchStop>()?.Request() == true);
            return new JObject { ["stopRequested"] = requested };
        }

        private static JObject WaitForBuildTest(JObject parameters, TcpClient client, VRCForgeMcpConnectionSession session)
        {
            var context = parameters?["_meta"]?[ApprovedExecutionMetaKey] as JObject;
            var jobId = (string)parameters?["jobId"];
            if (!IsSessionTokenAuthorized(session.SessionToken) || !ValidateManagedAppInstanceContext(context)
                || !Guid.TryParseExact(jobId, "N", out _))
                return new JObject { ["status"] = "unavailable" };
            var completion = BuildTestJobs.CompletionFor(jobId);
            if (completion == null) return new JObject { ["status"] = "unavailable" };
            var elapsed = System.Diagnostics.Stopwatch.StartNew();
            while (!completion.Wait(100))
            {
                if (stopping || PeerDisconnected(client)) return new JObject { ["status"] = "unavailable" };
                if (elapsed.Elapsed >= TimeSpan.FromMinutes(3)) return new JObject { ["status"] = "timed_out" };
            }
            var result = completion.Result;
            return result == null ? new JObject { ["status"] = "unavailable" }
                : new JObject { ["status"] = "completed", ["result"] = result.DeepClone() };
        }

        private static JObject QueueMcpWriteExecution(PendingInvocation pending)
        {
            pending.ExecutionId = (string)pending.ExecutionContext["executionId"];
            lock (SubmissionGate)
            {
                if (stopping)
                    return ToolError("cancelled_before_dispatch", "The Unity Core is stopping; the request did not start.", pending.Modern, true);
                var existing = UnityAsyncJobRegistry.ReadMcpWriteSnapshot(pending.ExecutionId);
                if (existing != null)
                    return AsyncWriteSubmissionResponse(existing);
                JObject operation;
                try
                {
                    // This is a plain journal write. The Unity handler remains on
                    // the editor thread and takes the same FIFO as synchronous writes.
                    operation = UnityAsyncJobRegistry.CreateMcpWrite(pending.ToolName, pending.ExecutionId, descriptorProjectPath);
                }
                catch (Exception exception) when (exception is IOException || exception is UnauthorizedAccessException)
                {
                    return ToolError("write_receipt_unavailable", "The Unity write receipt could not be saved.", pending.Modern, true, exception);
                }

                pending.JobId = (string)operation["jobId"];
                pending.QueueEditorTick = Interlocked.Read(ref editorUpdateTick);
                McpWriteSubmissions[pending.ExecutionId] = pending;
                WriteInvocations.Enqueue(pending);
                RequestInvocationDrain();
                return AsyncWriteSubmissionResponse(operation);
            }
        }

        private static void PersistQueuedWriteResult(PendingInvocation pending)
        {
            try
            {
                UnityAsyncJobRegistry.CompleteMcpWrite(pending.JobId, pending.Response);
            }
            catch (Exception persistenceFailure)
            {
                UnityAsyncJobRegistry.MarkMcpWriteUnknown(
                    pending.ExecutionId,
                    "The Unity call completed but its receipt could not be persisted (" + persistenceFailure.GetType().Name + ").");
            }
            finally
            {
                McpWriteSubmissions.TryRemove(pending.ExecutionId, out _);
            }
        }

        private static JObject CancelMcpWriteOperation(JObject parameters)
        {
            var snapshot = ReadMcpWriteOperation(parameters);
            var executionId = (string)snapshot["executionId"];
            var jobId = (string)snapshot["jobId"];
            if ((string)snapshot["status"] == "queued"
                && McpWriteSubmissions.TryGetValue(executionId, out var pending)
                && string.Equals(jobId, pending.JobId, StringComparison.Ordinal))
            {
                CancelQueuedWrite(pending);
                return ReadMcpWriteOperation(parameters);
            }
            return snapshot;
        }

        private static void CancelQueuedWrite(PendingInvocation pending)
        {
            if (Interlocked.CompareExchange(ref pending.State, 3, 0) != 0) return;
            ConsumeApprovedExecutionId(pending.ExecutionId);
            pending.Response = ToolError("cancelled_by_user", "The queued Unity write was cancelled before the handler started.", pending.Modern, true);
            PersistQueuedWriteResult(pending);
        }

        private static JObject ReadMcpWriteOperation(JObject parameters)
        {
            if (parameters == null
                || !HasNonEmptyString(parameters, "executionId")
                || ((string)parameters["executionId"]).Length > 128
                || (parameters["jobId"] != null
                    && (parameters["jobId"].Type != JTokenType.String
                        || !UnityAsyncJobRegistry.IsValidJobId((string)parameters["jobId"]))))
                return AsyncWriteUnknownResponse(string.Empty, null);
            var snapshot = UnityAsyncJobRegistry.ReadMcpWriteSnapshot((string)parameters["executionId"]);
            if (snapshot == null || (parameters["jobId"] != null
                && !string.Equals((string)parameters["jobId"], (string)snapshot["jobId"], StringComparison.Ordinal)))
                return AsyncWriteUnknownResponse((string)parameters["executionId"], (string)parameters["jobId"]);
            if (string.Equals((string)snapshot["status"], "queued", StringComparison.Ordinal)) snapshot["retryAfterMs"] = 100;
            return snapshot;
        }

        private static JObject AsyncWriteSubmissionResponse(JObject snapshot)
        {
            var response = new JObject
            {
                ["schema"] = "vrcforge.write-operation.v1",
                ["jobId"] = snapshot["jobId"]?.DeepClone() ?? JValue.CreateNull(),
                ["executionId"] = snapshot["executionId"]?.DeepClone() ?? JValue.CreateNull(),
                ["status"] = snapshot["status"]?.DeepClone() ?? new JValue("unknown"),
            };
            if (string.Equals((string)snapshot["status"], "queued", StringComparison.Ordinal)) response["retryAfterMs"] = 100;
            if (ToolFailureGuidance.IsFailure(response))
                ToolFailureGuidance.Attach(response, snapshot);
            return response;
        }

        private static JObject AsyncWriteUnknownResponse(string executionId, string jobId)
        {
            var response = new JObject
            {
                ["schema"] = "vrcforge.write-operation.v1",
                ["jobId"] = jobId == null ? JValue.CreateNull() : new JValue(jobId),
                ["executionId"] = executionId ?? string.Empty,
                ["status"] = "unknown",
                ["why"] = "The Core has no matching confirmed write receipt.",
            };
            return response;
        }

        private static void CancelPendingInvocations()
        {
            lock (SubmissionGate)
            {
                while (ReadInvocations.TryDequeue(out var read))
                {
                    Interlocked.Exchange(ref read.State, 3);
                    read.Completion.Set();
                }
                while (WriteInvocations.TryDequeue(out var write))
                {
                    if (write.AsyncWrite)
                        CancelQueuedWrite(write);
                    else
                    {
                        Interlocked.Exchange(ref write.State, 3);
                        write.Completion.Set();
                    }
                }
            }
        }
    }
}
