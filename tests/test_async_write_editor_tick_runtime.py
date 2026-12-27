"""Replay Core dispatch with independent read and write queues on editor ticks."""

from pathlib import Path

from test_curve_fx_authoring_runtime_contract import method
from test_fx_authoritative_state_preview import compile_probe
from unity_core_test_source import EDITOR, core_source

ROOT = Path(__file__).resolve().parents[1]


def test_read_dispatch_overtakes_waiting_writes_and_queued_stop_is_final(tmp_path):
    source = (ROOT / "Assets/VRCForge/Editor/MCP/VRCForgeMcpCoreServer.Scheduling.cs").read_text(encoding="utf-8")
    signatures = (
        "private enum InvocationLane",
        "private sealed class PendingInvocation",
        "internal static void EnsureInvocationPumpRegistered(",
        "private static void OnEditorUpdate(",
        "private static bool IsEditorCompiling(",
        "private static void DrainInvocations(",
        "private static void ExecuteInvocation(",
        "private static JObject QueueMcpWriteExecution(",
        "private static JObject CancelMcpWriteOperation(",
        "private static void CancelQueuedWrite(",
        "private static void PersistQueuedWriteResult(",
    )
    members = "\n".join(method(source, signature) for signature in signatures)
    compile_probe(tmp_path, r'''
using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.IO;
using System.Reflection;
using System.Threading;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;

static class EditorApplication {
    public static bool isCompiling;
    public static Action update, delayCall;
    public static void Tick() => update?.Invoke();
}

static class ExecuteTransactionTool { public const string ToolName = "vrc_execute_transaction"; }
static class RuntimeObservationStartTool { public const string ToolName = "vrc_start_runtime_observation"; }
static class RuntimeObservation { public sealed class BatchStop { } }
sealed class UnityEditPlan {
    public object FinishBacking() => throw new InvalidOperationException("Unexpected transaction");
}

sealed class VRCForgeToolDescriptor {
    public string Name = "tool";
    public MethodInfo Handler = typeof(Probe).GetMethod("Handler");
    public Func<bool> HasActiveWrite;
}

static class InvocationConsoleCapture {
    public static long Begin() => 0;
    public static JObject End(long cursor) => new JObject { ["available"] = true };
}

static class UnityAsyncJobRegistry {
    static readonly Dictionary<string, JObject> Receipts = new Dictionary<string, JObject>();
    public static JObject ReadMcpWriteSnapshot(string id) => Receipts.TryGetValue(id, out var row) ? row : null;
    public static JObject CreateMcpWrite(string tool, string id, string root) =>
        Receipts[id] = new JObject { ["jobId"] = id, ["executionId"] = id, ["status"] = "queued" };
    public static void MarkRunning(string id) { Receipts[id]["status"] = "running"; }
    public static void CompleteMcpWrite(string id, JObject response) {
        Receipts[id]["status"] = "done";
        Receipts[id]["result"] = response;
    }
    public static void MarkMcpWriteUnknown(string id, string error) { throw new Exception(error); }
    public static void AttachMcpWriteRestoreWarning(JObject response) { }
}

class Probe {
    static readonly ConcurrentQueue<PendingInvocation> ReadInvocations = new ConcurrentQueue<PendingInvocation>();
    static readonly ConcurrentQueue<PendingInvocation> WriteInvocations = new ConcurrentQueue<PendingInvocation>();
    static readonly ConcurrentDictionary<string, PendingInvocation> McpWriteSubmissions = new ConcurrentDictionary<string, PendingInvocation>();
    static readonly object SubmissionGate = new object();
    static readonly HashSet<string> Consumed = new HashSet<string>();
    static readonly List<string> Calls = new List<string>();
    static readonly Dictionary<string, JObject> ActiveWriteOwners = new Dictionary<string, JObject>();
    static JObject publishedWriteOwner;
    static bool stopping, executingWrite, writeContinuation, SimulateIsCompilingForTesting;
    static SynchronizationContext editorSynchronizationContext;
    static long editorUpdateTick;
    static string LastAuthorizationFailure;
    const string descriptorProjectPath = "/project";
    static JObject RefreshWriteOwner() => executingWrite || writeContinuation ? new JObject { ["source"] = "unity", ["tool"] = "first" } : null;
    static JObject InvocationWriteOwner(PendingInvocation pending) => new JObject { ["source"] = "unity", ["tool"] = pending.ToolName };
    static void AttachInvocationConsole(JObject response, long cursor) { }
    static VRCForgeToolDescriptor FindTool(string name) => new VRCForgeToolDescriptor { Name = name };
    static bool IsInvocationStillAuthorized(PendingInvocation pending, VRCForgeToolDescriptor descriptor) => true;
    static bool ConsumeApprovedExecutionId(string id) => Consumed.Add(id);
    static void RequestInvocationDrain() { }
    static JObject ReadMcpWriteOperation(JObject p) => UnityAsyncJobRegistry.ReadMcpWriteSnapshot(p.Value<string>("executionId"));
    static JObject AsyncWriteSubmissionResponse(JObject p) => (JObject)p.DeepClone();
    static JObject ToolError(string code, string why, bool modern, bool noWrite, Exception error = null) =>
        ToolResult(new JObject { ["errorCode"] = code, ["mutationStarted"] = !noWrite }, modern);
    static JObject ToolResult(object result, bool modern) =>
        new JObject { ["structuredContent"] = (JObject)result, ["content"] = new JArray(new JObject()) };
    public static object Handler(JObject args) {
        var name = args.Value<string>("name");
        Calls.Add(name);
        if (name == "first") writeContinuation = true;
        return new JObject();
    }
    MEMBERS

    static PendingInvocation Pending(string name, InvocationLane lane) => new PendingInvocation {
        ToolName = name, Arguments = new JObject { ["name"] = name }, Lane = lane, Modern = true,
        AsyncWrite = lane == InvocationLane.ApprovedWrite,
        ExecutionContext = new JObject { ["executionId"] = name },
    };
    static void Check(bool ok, string label) {
        if (!ok) throw new Exception(label);
        Console.WriteLine("PASS " + label);
    }
    static int Main() {
        EnsureInvocationPumpRegistered();
        var first = Pending("first", InvocationLane.ApprovedWrite);
        var cancelled = Pending("cancelled", InvocationLane.ApprovedWrite);
        var last = Pending("last", InvocationLane.ApprovedWrite);
        Check(QueueMcpWriteExecution(first).Value<string>("status") == "queued" && Calls.Count == 0,
            "submission returns queued before the editor processes a handler");
        QueueMcpWriteExecution(cancelled);
        QueueMcpWriteExecution(last);

        EditorApplication.isCompiling = true;
        var read1 = Pending("read1", InvocationLane.DirectRead);
        var read2 = Pending("read2", InvocationLane.DirectRead);
        ReadInvocations.Enqueue(read1);
        ReadInvocations.Enqueue(read2);
        EditorApplication.Tick();
        Check(string.Join(",", Calls) == "read1,read2", "compiling write cannot block multiple reads");
        Check((bool)read1.Response["structuredContent"]["editorState"]["isCompiling"], "read describes compiling editor");

        EditorApplication.isCompiling = false;
        EditorApplication.Tick();
        Check(string.Join(",", Calls) == "read1,read2,first", "first permitted write starts without advancing a game frame");
        var waitingRead = Pending("waiting-read", InvocationLane.DirectRead);
        ReadInvocations.Enqueue(waitingRead);
        EditorApplication.Tick();
        Check(string.Join(",", Calls) == "read1,read2,first,waiting-read", "active async write leaves reads runnable and other writes waiting");
        Check((bool)waitingRead.Response["structuredContent"]["editorState"]["writeInProgress"], "read describes an active write");
        var stopped = CancelMcpWriteOperation(new JObject { ["executionId"] = "cancelled" });
        Check(stopped.Value<string>("status") == "done" &&
            stopped["result"]["structuredContent"].Value<string>("errorCode") == "cancelled_by_user" &&
            !(bool)stopped["result"]["structuredContent"]["mutationStarted"], "queued Stop immediately publishes a no-mutation result");

        writeContinuation = false;
        EditorApplication.Tick();
        EditorApplication.Tick();
        EditorApplication.Tick();
        Check(string.Join(",", Calls) == "read1,read2,first,waiting-read,last",
            "only the surviving write starts after the active one and runs once");
        return 0;
    }
}
'''.replace("MEMBERS", members), 8)


def test_native_async_writers_hold_slot_with_separate_read_poll_tools(tmp_path):
    mcp = ROOT / "Assets/VRCForge/Core/MCP"
    metadata = (mcp / "VRCForgeCommandAttribute.cs").read_text(encoding="utf-8")
    schema = (mcp / "VRCForgeParameterSchema.cs").read_text(encoding="utf-8")
    registry = (mcp / "VRCForgeToolRegistry.cs").read_text(encoding="utf-8")
    types = metadata[metadata.index("namespace "):] + "\n" + schema[schema.index("namespace "):]
    types += "\nnamespace VRCForge.Core.MCP {\n" + method(registry, "public sealed class VRCForgeToolDescriptor") + "\n}"

    refresh = (EDITOR / "OutfitPackageImporter.cs").read_text(encoding="utf-8")
    observation = (EDITOR / "RuntimeObservationTool.cs").read_text(encoding="utf-8")
    refresh_probe = next(line.strip() for line in refresh.splitlines()
                         if "HasActiveWrite => " in line and "UnityAsyncJobRegistry.GetActive" in line)
    observation_probe = next(line.strip() for line in observation.splitlines()
                             if "HasActiveWrite => active" in line)
    start_observation_probe = next(line.strip() for line in observation.splitlines()
                                   if "HasActiveWrite => RuntimeObservation.HasActiveWrite" in line)
    active_queue_probe = method(core_source("Scheduling"), "private static JObject RefreshWriteOwner(")
    compile_probe(tmp_path, r'''
using System;
using System.Collections.Generic;
using System.Linq;
using System.Reflection;
using System.Threading;
using Newtonsoft.Json.Linq;
using VRCForge.Core.MCP;

TYPES
static class UnityAsyncJobRegistry {
    public static string Active;
    public static string GetActive(string toolName) => Active;
}
static class AssetDatabaseRefreshTool {
    const string ToolName = "vrc_refresh_asset_database";
    REFRESH_PROBE
}
static class RuntimeObservation {
    public static object active;
    OBSERVATION_PROBE
}
static class RuntimeObservationStartTool {
    START_OBSERVATION_PROBE
}
class Probe {
    static bool executingWrite;
    static JObject publishedWriteOwner;
    static readonly Dictionary<string, JObject> ActiveWriteOwners = new Dictionary<string, JObject>();
    static VRCForgeToolDescriptor Descriptor(Type type) =>
        new VRCForgeToolDescriptor(type, null, new VRCForgeCommandAttribute(type.Name) { UsesContinuation = true }, null);
    static VRCForgeToolDescriptor[] tools = new [] {
        Descriptor(typeof(AssetDatabaseRefreshTool)), Descriptor(typeof(RuntimeObservationStartTool)),
    };
    ACTIVE_QUEUE_PROBE
    static bool HasActiveWrite() => RefreshWriteOwner() != null;
    static void Check(bool ok, string label) {
        if (!ok) throw new InvalidOperationException(label);
        Console.WriteLine("PASS " + label);
    }
    static int Main() {
        Check(tools.All(tool => tool.JobPollLane == null), "unregistered private poll lane cannot match an empty lane");
        Check(!HasActiveWrite(), "idle native jobs do not block the write queue");
        UnityAsyncJobRegistry.Active = "queued-refresh";
        Check(HasActiveWrite(), "queued or running refresh owns the write lane until its ordinary poll is terminal");
        UnityAsyncJobRegistry.Active = null;
        RuntimeObservation.active = new object();
        Check(HasActiveWrite(), "stepped runtime observation owns the write lane while its parameter changes continue");
        RuntimeObservation.active = null;
        Check(!HasActiveWrite(), "terminal native continuations release the slot");
        return 0;
    }
}
'''.replace("TYPES", types).replace("REFRESH_PROBE", refresh_probe)
       .replace("START_OBSERVATION_PROBE", start_observation_probe)
       .replace("OBSERVATION_PROBE", observation_probe)
       .replace("ACTIVE_QUEUE_PROBE", active_queue_probe), 5)
