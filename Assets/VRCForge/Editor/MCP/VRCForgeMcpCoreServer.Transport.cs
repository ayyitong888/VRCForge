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
        private const string TransportSchema = "vrcforge.mcp.transport.v2";
        private const string ModernProtocolVersion = "2026-07-28";
        private const int CoreBindingErrorCode = -33000;
        private const int MaxFrameBytes = 1024 * 1024;
        private const int MaxResponseFrameBytes = 8 * 1024 * 1024;
        private const int MaxClients = 32;
        private const int SocketTimeoutMilliseconds = 15000;
        private const int ThreadJoinMilliseconds = 2000;
        private static readonly object LifecycleGate = new object();
        private static readonly object Gate = new object();
        private static readonly HashSet<TcpClient> ActiveClients = new HashSet<TcpClient>();
        private static readonly HashSet<Thread> ActiveWorkers = new HashSet<Thread>();
        private sealed class VRCForgeMcpProtocolException : Exception { }

        private sealed class VRCForgeMcpMetadataError
        {
            internal int Code;
            internal string Message;
            internal JObject Data;
        }

        private sealed class VRCForgeMcpConnectionSession
        {
            internal bool HandshakeComplete;
            internal string ProtocolVersion;
            internal string SessionToken;
        }

        private const string SessionTokenStateKey = "VRCForge.McpCore.SessionToken";
        private const string DescriptorProjectIdStateKey = "VRCForge.McpCore.DescriptorProjectId";
        private const string DescriptorInstanceIdStateKey = "VRCForge.McpCore.DescriptorInstanceId";

        private static TcpListener listener;
        private static Thread acceptThread;
        private static volatile bool stopping;
        private static byte[] token;
        private static string descriptorPath;
        private static string descriptorInstanceId;
        private static string descriptorProjectId;
        private static string descriptorProjectPath;
        private static string activeSessionToken;
        internal static string CurrentInstanceId
        {
            get { return descriptorInstanceId ?? string.Empty; }
        }

        internal static string CurrentProjectId
        {
            get
            {
                if (string.IsNullOrEmpty(descriptorProjectId) && IsOnMainThread())
                {
                    lock (Gate)
                    {
                        descriptorProjectId = ReadOrCreateDescriptorId(DescriptorProjectIdStateKey, true);
                    }
                }
                return descriptorProjectId ?? string.Empty;
            }
        }

        public static string CurrentSessionToken
        {
            get
            {
                lock (Gate)
                {
                    if (string.IsNullOrEmpty(activeSessionToken) && IsOnMainThread())
                    {
                        activeSessionToken = SessionState.GetString(SessionTokenStateKey, string.Empty);
                    }
                    return activeSessionToken ?? string.Empty;
                }
            }
        }

        public static string EnsureSessionToken()
        {
            lock (Gate)
            {
                if (string.IsNullOrEmpty(activeSessionToken) && IsOnMainThread())
                {
                    activeSessionToken = SessionState.GetString(SessionTokenStateKey, string.Empty);
                }
                if (string.IsNullOrEmpty(activeSessionToken))
                {
                    activeSessionToken = "sess_" + CreateHexToken();
                    PersistSessionState(activeSessionToken);
                }
                return activeSessionToken;
            }
        }

        private static bool IsOnMainThread()
        {
            return (SynchronizationContext.Current == editorSynchronizationContext && editorSynchronizationContext != null)
                || (mainThreadId != 0 && Thread.CurrentThread.ManagedThreadId == mainThreadId);
        }

        private static string CreateHexToken()
        {
            var bytes = CreateToken();
            var sb = new StringBuilder(bytes.Length * 2);
            foreach (var b in bytes)
            {
                sb.Append(b.ToString("x2", CultureInfo.InvariantCulture));
            }
            return sb.ToString();
        }

        private static string ReadOrCreateDescriptorId(string key, bool allowCreate)
        {
            var id = SessionState.GetString(key, string.Empty);
            if (string.IsNullOrWhiteSpace(id) && allowCreate)
            {
                id = Guid.NewGuid().ToString("N");
                SessionState.SetString(key, id);
            }
            return id;
        }

        private static void LoadSessionStateOnMainThread(bool allowCreateInstanceId)
        {
            var storedInstanceId = ReadOrCreateDescriptorId(DescriptorInstanceIdStateKey, allowCreateInstanceId);
            var storedProjectId = ReadOrCreateDescriptorId(DescriptorProjectIdStateKey, allowCreateInstanceId);
            var storedToken = SessionState.GetString(SessionTokenStateKey, string.Empty);
            lock (Gate)
            {
                if (!string.IsNullOrWhiteSpace(storedInstanceId)) descriptorInstanceId = storedInstanceId;
                if (!string.IsNullOrWhiteSpace(storedProjectId)) descriptorProjectId = storedProjectId;
                if (!string.IsNullOrWhiteSpace(storedToken)) activeSessionToken = storedToken;
            }
        }

        private static void PersistSessionState(string sessionToken)
        {
            if (IsOnMainThread())
                SessionState.SetString(SessionTokenStateKey, sessionToken);
            else
                TryPostToEditor(() => SessionState.SetString(SessionTokenStateKey, sessionToken));
        }

        private static bool IsSessionTokenAuthorized(string presentedToken)
        {
            string expected;
            lock (Gate)
            {
                expected = activeSessionToken;
            }
            return !string.IsNullOrEmpty(expected) && ConstantTimeStringEquals(presentedToken, expected);
        }

        private static bool ConstantTimeStringEquals(string left, string right)
        {
            if (string.IsNullOrEmpty(left) || string.IsNullOrEmpty(right))
            {
                return false;
            }
            var leftBytes = Encoding.UTF8.GetBytes(left);
            var rightBytes = Encoding.UTF8.GetBytes(right);
            var difference = leftBytes.Length ^ rightBytes.Length;
            var length = Math.Max(leftBytes.Length, rightBytes.Length);
            for (var i = 0; i < length; i++)
            {
                var l = i < leftBytes.Length ? leftBytes[i] : (byte)0;
                var r = i < rightBytes.Length ? rightBytes[i] : (byte)0;
                difference |= l ^ r;
            }
            return difference == 0;
        }

        private static void HandleEditorQuitting()
        {
            ResetSessionState(clearDescriptorInstanceId: true);
        }

        internal static void SimulateDomainReloadForTesting()
        {
            lock (Gate)
            {
                activeSessionToken = null;
                descriptorInstanceId = null;
            }
            if (IsOnMainThread())
            {
                LoadSessionStateOnMainThread(allowCreateInstanceId: true);
            }
        }

        internal static JObject HandleMessageForTesting(
            JObject message,
            ref object connectionSession,
            TcpClient client = null)
        {
            var typed = connectionSession as VRCForgeMcpConnectionSession;
            if (typed == null)
            {
                typed = new VRCForgeMcpConnectionSession();
                connectionSession = typed;
            }
            return HandleMessage(message, client, typed);
        }

        internal static void ResetSessionStateForTesting(bool clearDescriptorInstanceId = false)
        {
            ResetSessionState(clearDescriptorInstanceId);
        }

        private static void ResetSessionState(bool clearDescriptorInstanceId)
        {
            lock (Gate)
            {
                activeSessionToken = null;
                if (clearDescriptorInstanceId)
                {
                    descriptorInstanceId = null;
                }
            }
            if (IsOnMainThread())
            {
                SessionState.EraseString(SessionTokenStateKey);
                if (clearDescriptorInstanceId)
                {
                    SessionState.EraseString(DescriptorInstanceIdStateKey);
                }
            }
        }

        public static void Start()
        {
            // Startup may be entered from another EditorApplication.update
            // callback before InitializeOnLoadMethod ordering has rebound the
            // invocation pump. Queue a next-turn registration on every start,
            // including an idempotent Start against an existing listener.
            ScheduleInvocationPumpRegistration();
            lock (LifecycleGate)
            {
                StartExclusive();
            }
        }

        public static bool IsReady
        {
            get
            {
                lock (Gate)
                {
                    return listener != null;
                }
            }
        }

        private static void StartExclusive()
        {
            Thread priorAcceptThread = null;
            Thread[] priorWorkers = null;
            string priorDescriptorPath = null;
            string priorDescriptorInstanceId = null;
            var failed = false;
            Exception startupFailure = null;
            lock (Gate)
            {
                if (listener != null)
                {
                    Debug.Log("[VRCForge MCP] Core already ready.");
                    return;
                }

                try
                {
                    if (mainThreadId == 0)
                    {
                        mainThreadId = Thread.CurrentThread.ManagedThreadId;
                    }
                    UnityAsyncJobRegistry.RestoreMcpWriteReceipts(GetProjectRoot());
                    editorVersion = Application.unityVersion;
                    tools = SnapshotTools();
                    token = CreateToken();
                    descriptorPath = GetDescriptorPath();
                    LoadSessionStateOnMainThread(allowCreateInstanceId: true);
                    if (string.IsNullOrWhiteSpace(descriptorInstanceId))
                    {
                        descriptorInstanceId = Guid.NewGuid().ToString("N");
                    }
                    listener = new TcpListener(IPAddress.Loopback, 0);
                    listener.Start(MaxClients);
                    WriteDescriptor((IPEndPoint)listener.LocalEndpoint);
                    stopping = false;
                    acceptThread = new Thread(AcceptLoop);
                    acceptThread.IsBackground = true;
                    acceptThread.Name = "VRCForgeMcpCoreAccept";
                    acceptThread.Start();
                    Debug.Log("[VRCForge MCP] Core Ready (loopback project service).");
                }
                catch (Exception exception)
                {
                    StopLocked(out priorAcceptThread, out priorWorkers, out priorDescriptorPath,
                        out priorDescriptorInstanceId);
                    startupFailure = exception;
                    failed = true;
                }
            }
            if (failed)
            {
                JoinThreads(priorAcceptThread, priorWorkers);
                DeleteOwnedDescriptor(priorDescriptorPath, priorDescriptorInstanceId);
                Debug.LogWarning("[VRCForge MCP] Core failed to start: "
                    + startupFailure.GetType().Name + ": " + startupFailure.Message);
            }
        }

        public static void Stop()
        {
            lock (LifecycleGate)
            {
                StopExclusive();
            }
        }

        private static void StopExclusive()
        {
            Thread priorAcceptThread;
            Thread[] priorWorkers;
            string priorDescriptorPath;
            string priorDescriptorInstanceId;
            lock (Gate)
            {
                StopLocked(out priorAcceptThread, out priorWorkers, out priorDescriptorPath,
                    out priorDescriptorInstanceId);
            }
            JoinThreads(priorAcceptThread, priorWorkers);
            DeleteOwnedDescriptor(priorDescriptorPath, priorDescriptorInstanceId);
        }

        private static void StopLocked(
            out Thread priorAcceptThread,
            out Thread[] priorWorkers,
            out string priorDescriptorPath,
            out string priorDescriptorInstanceId)
        {
            stopping = true;
            if (listener != null)
            {
                try { listener.Stop(); } catch (SocketException) { }
                listener = null;
            }

            foreach (var client in ActiveClients)
            {
                try { client.Close(); } catch (SocketException) { }
            }
            ActiveClients.Clear();
            priorAcceptThread = acceptThread;
            priorWorkers = new List<Thread>(ActiveWorkers).ToArray();
            ActiveWorkers.Clear();
            priorDescriptorPath = descriptorPath;
            priorDescriptorInstanceId = descriptorInstanceId;
            acceptThread = null;
            tools = new VRCForgeToolDescriptor[0];
            ConsumedExecutionIds.Clear();
            ConsumedExecutionOrder.Clear();
            ClearSecret(ref token);
            descriptorPath = null;
            descriptorInstanceId = null;
            descriptorProjectId = null;
            descriptorProjectPath = null;
            CancelPendingInvocations();
        }

        private static void JoinThreads(Thread priorAcceptThread, IEnumerable<Thread> priorWorkers)
        {
            JoinThread(priorAcceptThread);
            if (priorWorkers == null)
            {
                return;
            }
            foreach (var worker in priorWorkers)
            {
                JoinThread(worker);
            }
        }

        private static void JoinThread(Thread thread)
        {
            if (thread == null || thread == Thread.CurrentThread || !thread.IsAlive)
            {
                return;
            }
            try { thread.Join(ThreadJoinMilliseconds); }
            catch (ThreadStateException) { }
        }

        private static void DeleteOwnedDescriptor(string path, string instanceId)
        {
            if (string.IsNullOrEmpty(path) || string.IsNullOrEmpty(instanceId))
            {
                return;
            }
            try
            {
                if (!File.Exists(path))
                {
                    return;
                }
                var document = JObject.Parse(File.ReadAllText(path, Encoding.UTF8));
                if (string.Equals((string)document["instanceId"], instanceId, StringComparison.Ordinal)
                    && (int?)document["processId"] == System.Diagnostics.Process.GetCurrentProcess().Id)
                {
                    File.Delete(path);
                }
            }
            catch (IOException) { }
            catch (UnauthorizedAccessException) { }
            catch (JsonException) { }
            catch (FormatException) { }
            catch (InvalidCastException) { }
            catch (OverflowException) { }
        }

        private static byte[] CreateToken()
        {
            var value = new byte[32];
            using (var rng = new RNGCryptoServiceProvider())
            {
                rng.GetBytes(value);
            }
            return value;
        }

        private static void ClearSecret(ref byte[] value)
        {
            if (value != null)
            {
                Array.Clear(value, 0, value.Length);
                value = null;
            }
        }

        private static void AcceptLoop()
        {
            while (true)
            {
                TcpListener currentListener;
                lock (Gate)
                {
                    if (stopping || listener == null)
                    {
                        return;
                    }
                    currentListener = listener;
                }

                TcpClient client = null;
                try
                {
                    client = currentListener.AcceptTcpClient();
                    lock (Gate)
                    {
                        if (stopping || ActiveClients.Count >= MaxClients)
                        {
                            client.Close();
                            continue;
                        }
                        ActiveClients.Add(client);
                    }
                    var worker = new Thread(HandleClient)
                    {
                        IsBackground = true,
                        Name = "VRCForgeMcpCoreClient"
                    };
                    lock (Gate)
                    {
                        if (stopping)
                        {
                            ActiveClients.Remove(client);
                            client.Close();
                            continue;
                        }
                        ActiveWorkers.Add(worker);
                        try { worker.Start(client); }
                        catch (Exception)
                        {
                            ActiveWorkers.Remove(worker);
                            ActiveClients.Remove(client);
                            client.Close();
                            return;
                        }
                    }
                }
                catch (SocketException)
                {
                    lock (Gate)
                    {
                        if (stopping || listener == null)
                        {
                            return;
                        }
                    }
                    if (client != null) { try { client.Close(); } catch (SocketException) { } }
                }
                catch (ObjectDisposedException)
                {
                    if (client != null) { try { client.Close(); } catch (SocketException) { } }
                    return;
                }
                catch (InvalidOperationException)
                {
                    if (client != null) { try { client.Close(); } catch (SocketException) { } }
                    return;
                }
            }
        }

        private static void HandleClient(object state)
        {
            var client = (TcpClient)state;
            try
            {
                client.ReceiveTimeout = 0;
                client.SendTimeout = SocketTimeoutMilliseconds;
                using (client)
                using (var stream = client.GetStream())
                // Read-ahead belongs to this connection. Write directly to the network
                // so a reply never needs to rewind unread bytes on a non-seekable stream.
                using (var reader = new BufferedStream(stream))
                {
                    var session = new VRCForgeMcpConnectionSession();
                    while (!stopping)
                    {
                        var envelope = ReadEnvelope(reader);
                        var message = envelope["message"] as JObject;
                        AuthenticateEnvelope(envelope, true);
                        JObject response;
                        try
                        {
                            response = HandleMessage(message, client, session);
                        }
                        catch (VRCForgeMcpProtocolException)
                        {
                            throw;
                        }
                        catch (Exception exception)
                        {
                            response = BuildUnhandledMessageResponse(message, session, exception);
                        }
                        if (response != null)
                        {
                            response["_engramSync"] = EngramJournal.Since(message?["params"]?["_meta"]?["io.vrcforge/engram"] as JObject);
                            WriteEnvelope(stream, response);
                        }
                    }
                }
            }
            catch (IOException) { }
            catch (SocketException) { }
            catch (VRCForgeMcpProtocolException) { }
            catch (JsonException) { }
            catch (Exception) { }
            finally
            {
                lock (Gate)
                {
                    ActiveClients.Remove(client);
                    ActiveWorkers.Remove(Thread.CurrentThread);
                }
            }
        }

        private static JObject BuildUnhandledMessageResponse(
            JObject message,
            VRCForgeMcpConnectionSession session,
            Exception exception)
        {
            var method = message == null ? string.Empty : (string)message["method"] ?? string.Empty;
            var parameters = message == null ? null : message["params"] as JObject;
            var toolName = parameters == null ? string.Empty : (string)parameters["name"] ?? string.Empty;
            var id = message == null ? null : message["id"];
            var exceptionType = exception == null ? "Exception" : exception.GetType().FullName;
            var exceptionMessage = exception == null ? "Unknown Unity Core exception." : exception.Message;
            var exceptionStack = exception == null ? string.Empty : exception.StackTrace ?? string.Empty;
            var humanMessage = $"Unity Core request dispatch failed: {exceptionType}: {exceptionMessage}";
            Debug.LogError($"[VRCForge MCP] {humanMessage}\n{exceptionStack}");

            var details = new JObject
            {
                ["method"] = method,
                ["toolName"] = toolName,
                ["exceptionType"] = exceptionType,
                ["exceptionMessage"] = exceptionMessage,
                ["exceptionStack"] = exceptionStack,
            };
            if (string.Equals(method, "tools/call", StringComparison.Ordinal) && id != null)
            {
                var toolError = ToolError("unity_core_unhandled_exception", humanMessage, true);
                var structured = toolError["structuredContent"] as JObject;
                if (structured != null)
                {
                    structured["failureLayer"] = "unity_core_dispatch";
                    structured["failurePhase"] = "request_dispatch_exception";
                    structured["toolRoutingStarted"] = JValue.CreateNull();
                    structured["details"] = details;
                    toolError["content"][0]["text"] = structured.ToString(Formatting.None);
                }
                return Result(id, toolError, true);
            }

            return id == null
                ? null
                : Error(id, -32603, humanMessage, new JObject
                {
                    ["schema"] = "vrcforge.unity_core_error.v1",
                    ["errorCode"] = "unity_core_unhandled_exception",
                    ["failureLayer"] = "unity_core_dispatch",
                    ["failurePhase"] = "request_dispatch_exception",
                    ["toolRoutingStarted"] = JValue.CreateNull(),
                    ["mutationStarted"] = JValue.CreateNull(),
                    ["committed"] = JValue.CreateNull(),
                    ["commitState"] = "unknown",
                    ["details"] = details,
                });
        }

        private static JObject ReadEnvelope(Stream stream)
        {
            var first = stream.ReadByte();
            if (first < 0)
            {
                throw new IOException();
            }
            if (first != (byte)'{')
            {
                throw new VRCForgeMcpProtocolException();
            }
            return ParseEnvelope(ReadNewlineFrame(stream, (byte)first));
        }

        private static byte[] ReadNewlineFrame(Stream stream, byte? first)
        {
            using (var buffer = new MemoryStream())
            {
                if (first.HasValue)
                {
                    buffer.WriteByte(first.Value);
                }
                while (true)
                {
                    var value = stream.ReadByte();
                    if (value < 0)
                    {
                        throw new IOException();
                    }
                    if (value == (byte)'\n')
                    {
                        break;
                    }
                    if (buffer.Length >= MaxFrameBytes)
                    {
                        throw new VRCForgeMcpProtocolException();
                    }
                    buffer.WriteByte((byte)value);
                }
                var payload = buffer.ToArray();
                if (payload.Length > 0 && payload[payload.Length - 1] == (byte)'\r')
                {
                    Array.Resize(ref payload, payload.Length - 1);
                }
                if (payload.Length == 0)
                {
                    throw new VRCForgeMcpProtocolException();
                }
                return payload;
            }
        }

        private static JObject ParseEnvelope(byte[] payload)
        {
            var envelope = JObject.Parse(new UTF8Encoding(false, true).GetString(payload));
            if (!string.Equals((string)envelope["schema"], TransportSchema, StringComparison.Ordinal)
                || !(envelope["message"] is JObject))
            {
                throw new VRCForgeMcpProtocolException();
            }
            return envelope;
        }

        private static void AuthenticateEnvelope(JObject envelope, bool required)
        {
            var authorizationToken = envelope["authorization"];
            if (authorizationToken == null)
            {
                if (required)
                {
                    throw new VRCForgeMcpProtocolException();
                }
                return;
            }
            if (authorizationToken.Type != JTokenType.String)
            {
                throw new VRCForgeMcpProtocolException();
            }
            var supplied = (string)authorizationToken;
            const string prefix = "Bearer ";
            if (string.IsNullOrEmpty(supplied) || !supplied.StartsWith(prefix, StringComparison.Ordinal)
                || !ConstantTimeTokenEquals(supplied.Substring(prefix.Length), token))
            {
                throw new VRCForgeMcpProtocolException();
            }
        }

        private static bool ConstantTimeTokenEquals(string presented, byte[] expected)
        {
            if (expected == null || string.IsNullOrEmpty(presented))
            {
                return false;
            }
            var prefix = "Bearer ";
            if (presented.StartsWith(prefix, StringComparison.Ordinal))
            {
                presented = presented.Substring(prefix.Length);
            }
            byte[] supplied;
            try { supplied = Convert.FromBase64String(presented); }
            catch (FormatException) { return false; }
            var difference = supplied.Length ^ expected.Length;
            var length = Math.Max(supplied.Length, expected.Length);
            for (var index = 0; index < length; index++)
            {
                var left = index < supplied.Length ? supplied[index] : (byte)0;
                var right = index < expected.Length ? expected[index] : (byte)0;
                difference |= left ^ right;
            }
            return difference == 0;
        }

        private static JObject HandleMessage(
            JObject message,
            TcpClient client,
            VRCForgeMcpConnectionSession session)
        {
            if (!string.Equals((string)message["jsonrpc"], "2.0", StringComparison.Ordinal)
                || message["method"] == null || message["method"].Type != JTokenType.String)
            {
                throw new VRCForgeMcpProtocolException();
            }
            var method = (string)message["method"];
            var idProperty = message.Property("id");
            var hasId = idProperty != null;
            var id = idProperty == null ? null : idProperty.Value;
            if (hasId && (id == null || (id.Type != JTokenType.String && id.Type != JTokenType.Integer)))
            {
                throw new VRCForgeMcpProtocolException();
            }
            if (message["params"] != null && message["params"].Type != JTokenType.Object)
            {
                throw new VRCForgeMcpProtocolException();
            }
            var parameters = message["params"] as JObject;
            if (string.Equals(method, "server/core-info", StringComparison.Ordinal))
            {
                return hasId ? Result(id, CoreInfoResult(), true) : null;
            }
            var metadataError = ValidateModernMetadata(parameters);
            if (metadataError != null)
            {
                var data = metadataError.Data as JObject ?? new JObject();
                data["coreInfo"] = CoreInfoResult();
                metadataError.Data = data;
                return hasId ? Error(id, metadataError.Code, metadataError.Message, metadataError.Data) : null;
            }
            if (string.Equals(method, "server/discover", StringComparison.Ordinal))
            {
                var metaObject = parameters?["_meta"] as JObject;
                var presentedToken = (metaObject?["io.vrcforge/sessionToken"]?.Type == JTokenType.String
                    ? (string)metaObject["io.vrcforge/sessionToken"]
                    : null)
                    ?? (parameters?["sessionToken"]?.Type == JTokenType.String ? (string)parameters["sessionToken"] : null)
                    ?? string.Empty;
                // HandleClient already authenticated this request against the
                // per-Editor bearer published in the project descriptor.
                var resumed = IsSessionTokenAuthorized(presentedToken);
                session.HandshakeComplete = true;
                session.ProtocolVersion = (string)metaObject["io.modelcontextprotocol/protocolVersion"];
                session.SessionToken = EnsureSessionToken();
                return hasId ? Result(id, DiscoverResult(session.SessionToken, resumed), true) : null;
            }
            if (!session.HandshakeComplete
                || !string.Equals(session.ProtocolVersion, (string)parameters["_meta"]["io.modelcontextprotocol/protocolVersion"], StringComparison.Ordinal))
            {
                return hasId
                    ? Error(
                        id,
                        CoreBindingErrorCode,
                        "MCP handshake is required before using Core methods.",
                        new JObject
                        {
                            ["reason"] = "core_discovery_required",
                            ["requiredMethod"] = "server/discover",
                            ["protocolRange"] = ProtocolRangeResult(),
                            ["coreInfo"] = CoreInfoResult(),
                        })
                    : null;
            }

            if (method == EngramRead.Method)
            {
                return hasId ? Result(id, QueueInvocation(EngramRead.Method, parameters, null,
                    InvocationLane.DirectRead, client, session.SessionToken, true), true) : null;
            }
            if (string.Equals(method, "tools/list", StringComparison.Ordinal))
            {
                var exposureLayerToken = parameters == null ? null : parameters["exposureLayer"];
                if (exposureLayerToken != null && exposureLayerToken.Type != JTokenType.String)
                {
                    return hasId ? Error(id, -32602, "exposureLayer must be planning or execution.") : null;
                }
                var exposureLayer = exposureLayerToken == null ? null : (string)exposureLayerToken;
                exposureLayer = string.IsNullOrEmpty(exposureLayer) ? "planning" : exposureLayer;
                if (!string.Equals(exposureLayer, "planning", StringComparison.Ordinal)
                    && !string.Equals(exposureLayer, "execution", StringComparison.Ordinal))
                {
                    return hasId ? Error(id, -32602, "exposureLayer must be planning or execution.") : null;
                }
                return hasId ? Result(id, ToolsListResult(true, exposureLayer), true) : null;
            }
            if (string.Equals(method, "tools/call", StringComparison.Ordinal))
            {
                return hasId ? Result(id, InvokeTool(parameters, client, session, true), true) : null;
            }
            if (string.Equals(method, "server/write-operation", StringComparison.Ordinal))
            {
                return hasId ? Result(id, ReadMcpWriteOperation(parameters), true) : null;
            }
            if (string.Equals(method, "server/cancel-write-operation", StringComparison.Ordinal))
            {
                return hasId ? Result(id, CancelMcpWriteOperation(parameters), true) : null;
            }
            if (string.Equals(method, "server/stop-build-test", StringComparison.Ordinal))
            {
                return hasId ? Result(id, RequestBuildTestStop(parameters, session), true) : null;
            }
            if (string.Equals(method, "server/wait-build-test", StringComparison.Ordinal))
            {
                return hasId ? Result(id, WaitForBuildTest(parameters, client, session), true) : null;
            }
            if (string.Equals(method, "resources/list", StringComparison.Ordinal))
            {
                var resources = new JObject { ["resources"] = new JArray() };
                resources["ttlMs"] = 3000;
                resources["cacheScope"] = "private";
                return hasId ? Result(id, resources, true) : null;
            }
            if (string.Equals(method, "prompts/list", StringComparison.Ordinal))
            {
                var prompts = new JObject { ["prompts"] = new JArray() };
                prompts["ttlMs"] = 3000;
                prompts["cacheScope"] = "private";
                return hasId ? Result(id, prompts, true) : null;
            }
            return hasId ? Error(id, -32601, "Method not found.") : null;
        }

        private static VRCForgeMcpMetadataError ValidateProtocolVersion(JObject metadata)
        {
            var requested = (string)metadata["io.modelcontextprotocol/protocolVersion"];
            var clientRange = metadata["io.vrcforge/protocolRange"] as JObject;
            if (string.CompareOrdinal(requested, MinimumProtocolVersion) < 0
                || string.CompareOrdinal(requested, MaximumProtocolVersion) > 0)
            {
                return new VRCForgeMcpMetadataError
                {
                    Code = -32022,
                    Message = "Unsupported MCP protocol version.",
                    Data = new JObject
                    {
                        ["requested"] = requested,
                        ["supported"] = new JArray(ModernProtocolVersion),
                        ["clientRange"] = clientRange == null ? JValue.CreateNull() : clientRange.DeepClone(),
                        ["coreRange"] = ProtocolRangeResult(),
                    },
                };
            }
            var minimum = clientRange?["minimum"];
            var maximum = clientRange?["maximum"];
            if (minimum?.Type != JTokenType.String || maximum?.Type != JTokenType.String
                || !IsProtocolVersion((string)minimum) || !IsProtocolVersion((string)maximum)
                || string.CompareOrdinal((string)minimum, (string)maximum) > 0)
            {
                return new VRCForgeMcpMetadataError
                {
                    Code = -32602,
                    Message = "A valid io.vrcforge/protocolRange is required.",
                };
            }
            if (string.CompareOrdinal((string)minimum, requested) <= 0
                && string.CompareOrdinal(requested, (string)maximum) <= 0)
            {
                return null;
            }
            return new VRCForgeMcpMetadataError
            {
                Code = CoreBindingErrorCode,
                Message = "The VRCForge client protocol range excludes the requested version.",
                Data = new JObject
                {
                    ["reason"] = "core_protocol_range_mismatch",
                    ["requested"] = requested,
                    ["clientRange"] = clientRange.DeepClone(),
                    ["coreRange"] = ProtocolRangeResult(),
                },
            };
        }

        private static bool IsProtocolVersion(string value)
        {
            DateTime parsed;
            return !string.IsNullOrEmpty(value)
                && DateTime.TryParseExact(
                    value,
                    "yyyy-MM-dd",
                    CultureInfo.InvariantCulture,
                    DateTimeStyles.None,
                    out parsed);
        }

        private static VRCForgeMcpMetadataError ValidateModernMetadata(JObject parameters)
        {
            var metadata = parameters == null ? null : parameters["_meta"] as JObject;
            if (metadata == null)
            {
                return new VRCForgeMcpMetadataError
                {
                    Code = -32602,
                    Message = "_meta must be an object.",
                };
            }
            var protocolVersion = metadata["io.modelcontextprotocol/protocolVersion"];
            if (protocolVersion?.Type != JTokenType.String || !IsProtocolVersion((string)protocolVersion))
            {
                return new VRCForgeMcpMetadataError
                {
                    Code = -32602,
                    Message = "io.modelcontextprotocol/protocolVersion must be a valid version string.",
                };
            }
            if (!(metadata["io.modelcontextprotocol/clientCapabilities"] is JObject))
            {
                return new VRCForgeMcpMetadataError
                {
                    Code = -32602,
                    Message = "io.modelcontextprotocol/clientCapabilities must be an object.",
                };
            }
            var protocolError = ValidateProtocolVersion(metadata);
            if (protocolError != null) return protocolError;
            // Client-supplied names and product versions are descriptive metadata.
            var projectBinding = metadata["io.vrcforge/projectBinding"] as JObject;
            if (projectBinding?["projectId"]?.Type != JTokenType.String
                || projectBinding?["instanceId"]?.Type != JTokenType.String
                || !string.Equals((string)projectBinding["projectId"], descriptorProjectId, StringComparison.Ordinal)
                || !string.Equals((string)projectBinding["instanceId"], descriptorInstanceId, StringComparison.Ordinal))
            {
                return new VRCForgeMcpMetadataError
                {
                    Code = CoreBindingErrorCode,
                    Message = "Unity project instance handshake failed.",
                    Data = new JObject { ["reason"] = "core_project_binding_mismatch" },
                };
            }
            return null;
        }

        private static string CurrentProcessStartTime()
        {
            const long unixEpochTicks = 621355968000000000L;
            var ticks = System.Diagnostics.Process.GetCurrentProcess().StartTime.ToUniversalTime().Ticks - unixEpochTicks;
            return ((double)ticks / TimeSpan.TicksPerSecond).ToString("F6", CultureInfo.InvariantCulture);
        }

        private static JObject DiscoverResult(string sessionToken, bool sessionResumed)
        {
            var payload = new JObject
            {
                ["supportedVersions"] = new JArray(ModernProtocolVersion),
                ["protocolRange"] = ProtocolRangeResult(),
                ["coreIdentity"] = VRCForgeMcpToolContract.CoreIdentity,
                ["handshakeProtocol"] = VRCForgeMcpToolContract.HandshakeProtocol,
                ["productVersion"] = VRCForgeMcpToolContract.ProductVersion,
                ["toolContractVersion"] = VRCForgeMcpToolContract.ToolContractVersion,
                ["instanceId"] = descriptorInstanceId,
                ["projectId"] = descriptorProjectId,
                ["projectPath"] = descriptorProjectPath,
                ["projectIdSource"] = "editor_descriptor",
                ["sessionToken"] = !string.IsNullOrEmpty(sessionToken) ? sessionToken : CurrentSessionToken,
                ["sessionResumed"] = sessionResumed,
                ["supportsWriteOperationCancellation"] = true,
                ["capabilities"] = new JObject
                {
                    ["tools"] = new JObject { ["listChanged"] = false },
                    ["resources"] = new JObject { ["listChanged"] = false },
                    ["prompts"] = new JObject { ["listChanged"] = false },
                },
                ["instructions"] = "Read tools are direct. Other tools require a version-negotiated managed VRCForge App lane.",
                ["ttlMs"] = 3000,
                ["cacheScope"] = "private",
            };
            return payload;
        }

        private static JObject ProtocolRangeResult()
        {
            return new JObject
            {
                ["minimum"] = MinimumProtocolVersion,
                ["maximum"] = MaximumProtocolVersion,
            };
        }

        private static string editorVersion;

        private static JObject CoreInfoResult()
        {
            return new JObject
            {
                ["schema"] = "vrcforge.core_info.v1",
                ["unityVersion"] = editorVersion,
                ["registrationIssues"] = new JArray(VRCForgeMcpToolContract.Issues),
                ["enabledModules"] = new JArray(VRCForgeMcpToolContract.EnabledModules),
                ["toolNames"] = new JArray(tools.Select(tool => tool.Name)),
                ["coreIdentity"] = VRCForgeMcpToolContract.CoreIdentity,
                ["coreVersion"] = VRCForgeMcpToolContract.ProductVersion,
                ["versionSource"] = "compiled_constant",
                ["protocolRange"] = ProtocolRangeResult(),
                ["toolContractVersion"] = VRCForgeMcpToolContract.ToolContractVersion,
                ["toolCount"] = tools.Length,
                ["supportsWriteOperationPolling"] = true,
                ["supportsWriteOperationCancellation"] = true,
                ["sessionTokenActive"] = !string.IsNullOrEmpty(CurrentSessionToken),
                ["excludedExternalTools"] = new JArray(),
                ["instanceId"] = descriptorInstanceId,
                ["processId"] = System.Diagnostics.Process.GetCurrentProcess().Id,
                ["processStartTime"] = CurrentProcessStartTime(),
                ["projectId"] = descriptorProjectId,
                ["projectPath"] = descriptorProjectPath,
                ["projectIdSource"] = "editor_descriptor",
                ["compileSnapshot"] = CompileErrorMonitor.ReadCoreInfoSnapshot(30),
                ["scanScope"] = ScanScopeJournal.Capabilities(),
                ["assetDatabaseRefreshSavesDirtyAssets"] = VRCForge.Editor.AssetDatabaseRefreshTool.SavesDirtyAssets,
                ["assetDatabaseRefreshAvatarTextureReadback"] = true,
                ["checkpointPrepareSavesDirtyAssets"] = VRCForge.Editor.CheckpointPrepareTool.SavesDirtyAssets,
                ["checkpointCanPersistOpenScenes"] = true,
                ["checkpointRecoveryEvidenceOnly"] = true,
                ["checkpointRecoveryEvidenceSchema"] = "vrcforge.recovery_witness.v1",
            };
        }

        private static JObject Result(JToken id, JToken result, bool modern)
        {
            var responseResult = result == null ? new JObject() : result.DeepClone();
            if (modern)
            {
                var responseObject = responseResult as JObject;
                if (responseObject == null)
                {
                    responseObject = new JObject { ["value"] = responseResult };
                    responseResult = responseObject;
                }
                responseObject["resultType"] = "complete";
                var metadata = responseObject["_meta"] as JObject ?? new JObject();
                metadata["io.modelcontextprotocol/serverInfo"] = new JObject
                {
                    ["name"] = "VRCForge MCP Core",
                    ["version"] = VRCForgeMcpToolContract.ProductVersion,
                };
                responseObject["_meta"] = metadata;
            }
            return new JObject { ["jsonrpc"] = "2.0", ["id"] = id.DeepClone(), ["result"] = responseResult };
        }

        private static JObject Error(JToken id, int code, string message, JToken data = null)
        {
            var error = new JObject { ["code"] = code, ["message"] = message };
            error["data"] = data?.DeepClone() ?? new JObject();
            return new JObject
            {
                ["jsonrpc"] = "2.0",
                ["id"] = id == null ? JValue.CreateNull() : id.DeepClone(),
                ["error"] = error
            };
        }

        private static void WriteEnvelope(NetworkStream stream, JObject message)
        {
            var envelope = new JObject
            {
                ["schema"] = TransportSchema,
                ["message"] = message
            };
            var payload = Encoding.UTF8.GetBytes(envelope.ToString(Formatting.None));
            if (payload.Length > MaxResponseFrameBytes)
            {
                envelope["message"] = Error(message["id"], -32000,
                    "VRCForge Core response exceeds the bounded transport limit.",
                    new JObject
                    {
                        ["errorCode"] = "unity_core_response_too_large",
                        ["maxResponseBytes"] = MaxResponseFrameBytes,
                        ["actualResponseBytes"] = payload.Length,
                        ["retryable"] = false,
                    });
                payload = Encoding.UTF8.GetBytes(envelope.ToString(Formatting.None));
            }
            stream.Write(payload, 0, payload.Length);
            stream.WriteByte((byte)'\n');
            stream.Flush();
        }

        private static string GetDescriptorPath()
        {
            return Path.Combine(GetProjectRoot(), "Library", "VRCForge", "mcp-core.json");
        }

        private static string GetProjectRoot()
        {
            return Path.GetFullPath(Path.Combine(Application.dataPath, ".."));
        }

        private static void WriteDescriptor(IPEndPoint endpoint)
        {
            var root = GetProjectRoot();
            descriptorProjectPath = root;
            var document = new JObject
            {
                ["schema"] = TransportSchema,
                ["transport"] = "tcp-newline-jsonrpc",
                ["protocolVersion"] = ModernProtocolVersion,
                ["supportedProtocolVersions"] = new JArray(ModernProtocolVersion),
                ["minimumProtocolVersion"] = MinimumProtocolVersion,
                ["maximumProtocolVersion"] = MaximumProtocolVersion,
                ["coreIdentity"] = VRCForgeMcpToolContract.CoreIdentity,
                ["handshakeProtocol"] = VRCForgeMcpToolContract.HandshakeProtocol,
                ["productVersion"] = VRCForgeMcpToolContract.ProductVersion,
                ["toolContractVersion"] = VRCForgeMcpToolContract.ToolContractVersion,
                ["host"] = IPAddress.Loopback.ToString(),
                ["port"] = endpoint.Port,
                ["authMode"] = "bearer-per-request",
                ["authToken"] = Convert.ToBase64String(token),
                ["instanceId"] = descriptorInstanceId,
                ["processId"] = System.Diagnostics.Process.GetCurrentProcess().Id,
                ["processStartTime"] = CurrentProcessStartTime(),
                ["projectPath"] = root,
                ["projectId"] = descriptorProjectId,
                ["projectIdSource"] = "editor_descriptor",
                ["startedAt"] = DateTime.UtcNow.ToString("o"),
                ["toolCount"] = tools.Length,
                ["lifecycle"] = "unity-editor-domain",
                ["executionPolicy"] = "read-direct-app-approved-writes"
            };
            WriteJsonAtomically(descriptorPath, document);
        }

        internal static void WriteJsonAtomically(string path, JObject document)
        {
            var directory = Path.GetDirectoryName(path);
            Directory.CreateDirectory(directory);
            var temporary = path + "." + Guid.NewGuid().ToString("N") + ".tmp";
            try
            {
                File.WriteAllText(temporary, document.ToString(Formatting.None), new UTF8Encoding(false));
                if (File.Exists(path))
                {
                    // A reader without delete sharing can briefly block ReplaceFile.
                    // Retry only the atomic publication, never the Unity operation.
                    for (var attempt = 0; ; attempt++)
                    {
                        try
                        {
                            File.Replace(temporary, path, null);
                            break;
                        }
                        catch (IOException error) when (attempt < 3 &&
                            ((error.HResult & 0xffff) == 32 || (error.HResult & 0xffff) == 33 ||
                             (error.HResult & 0xffff) == 1175))
                        {
                            System.Threading.Thread.Sleep(10 << attempt);
                        }
                    }
                }
                else
                {
                    File.Move(temporary, path);
                }
            }
            finally
            {
                if (File.Exists(temporary))
                {
                    try { File.Delete(temporary); } catch (IOException) { }
                }
            }
        }
    }
}
