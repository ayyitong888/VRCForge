"""Run the Core write admission and dispatch predicates with a paired descriptor."""

from test_curve_fx_authoring_runtime_contract import method
from test_fx_authoritative_state_preview import compile_probe
from unity_core_test_source import core_source


def test_paired_writes_consume_one_execution_and_check_approval(tmp_path):
    dispatch = core_source()
    transport = core_source("Transport")
    members = "\n".join(method(dispatch, name) for name in (
        "private static bool IsInvocationStillAuthorized(",
        "private static bool ValidateManagedAppInstanceContext(",
        "private static bool ValidateManagedWriteExecutionContext(",
        "private static bool ConsumeApprovedExecutionId(",
        "private static string RequiredBoundedString(",
    ))
    members += "\n" + "\n".join(method(transport, name) for name in (
        "private static bool IsSessionTokenAuthorized(", "private static bool ConstantTimeStringEquals(",
    ))
    compile_probe(tmp_path, r'''
using System;
using System.Collections.Generic;
using System.Text;
using Newtonsoft.Json.Linq;

enum VRCForgeCommandAccess { ReadOnly, RequiresApproval }
enum VRCForgeSafetyControl { None, PrepareCheckpoint }
sealed class VRCForgeToolDescriptor {
    public string Name = "test_write";
    public VRCForgeCommandAccess Permission = VRCForgeCommandAccess.RequiresApproval;
    public VRCForgeSafetyControl SafetyControl;
}
class Probe {
    enum InvocationLane { DirectRead, AppPreview, AppSafetyControl, AppJobPoll, ApprovedWrite, ExternalMcpWrite }
    sealed class PendingInvocation {
        public InvocationLane Lane;
        public JObject ExecutionContext, Arguments;
        public string SessionToken;
    }
    static readonly object Gate = new object();
    static readonly HashSet<string> ConsumedExecutionIds = new HashSet<string>(StringComparer.Ordinal);
    static readonly Queue<string> ConsumedExecutionOrder = new Queue<string>();
    const int MaxConsumedExecutionIds = 4096;
    static string LastAuthorizationFailure;
    static string activeSessionToken = "sess-current", descriptorProjectId = "opaque-project-id",
        descriptorInstanceId = "editor-instance";
    static bool IsRegisteredRead(VRCForgeToolDescriptor d, JObject a) => false;
    static bool HasAllowedPreviewRequest(VRCForgeToolDescriptor d, JObject a) => true;
    static bool IsSafetyControlRequest(VRCForgeToolDescriptor d, JObject a) => true;
    static bool IsJobPollRequest(JObject a) => true;
    MEMBERS

    static PendingInvocation Create(InvocationLane lane, string id) {
        var c = new JObject {
            ["executionId"] = id, ["targetTool"] = "test_write", ["unityToolName"] = "test_write",
            ["projectId"] = descriptorProjectId, ["instanceId"] = descriptorInstanceId,
        };
        if (lane == InvocationLane.ExternalMcpWrite) c["operationId"] = "external-op";
        else { c["approvalId"] = "approval"; c["checkpointId"] = "checkpoint"; }
        return new PendingInvocation { Lane = lane, Arguments = new JObject(), ExecutionContext = c,
            SessionToken = activeSessionToken };
    }
    static void Check(bool ok, string label) {
        if (!ok) throw new InvalidOperationException(label);
        Console.WriteLine("PASS " + label);
    }
    static int Main() {
        var descriptor = new VRCForgeToolDescriptor();
        foreach (var lane in new[] { InvocationLane.ApprovedWrite, InvocationLane.ExternalMcpWrite }) {
            bool external = lane == InvocationLane.ExternalMcpWrite;
            var pending = Create(lane, lane.ToString());
            Check(ValidateManagedWriteExecutionContext(pending.ExecutionContext, descriptor, external, out _) &&
                ValidateManagedWriteExecutionContext(pending.ExecutionContext, descriptor, external, out _),
                lane + " admission itself cannot consume approval");
            Check(IsInvocationStillAuthorized(pending, descriptor), lane + " first dispatch consumes the execution ID");
            Check(!IsInvocationStillAuthorized(pending, descriptor) && LastAuthorizationFailure == "replayed",
                lane + " replay cannot dispatch");
        }
        var wrong = Create(InvocationLane.ApprovedWrite, "wrong");
        wrong.ExecutionContext["projectId"] = "other-project";
        Check(!IsInvocationStillAuthorized(wrong, descriptor) && LastAuthorizationFailure == "project_mismatch",
            "another project is rejected");
        wrong.ExecutionContext["projectId"] = descriptorProjectId;
        wrong.ExecutionContext["instanceId"] = "other-instance";
        Check(!IsInvocationStillAuthorized(wrong, descriptor) && LastAuthorizationFailure == "instance_mismatch",
            "another Editor instance is rejected");
        wrong.ExecutionContext["instanceId"] = descriptorInstanceId;
        wrong.SessionToken = "sess-invalid";
        Check(!IsInvocationStillAuthorized(wrong, descriptor) && LastAuthorizationFailure == "session-token-invalid",
            "stale session cannot route an approved command");
        wrong.SessionToken = activeSessionToken;
        wrong.ExecutionContext.Remove("checkpointId");
        Check(!IsInvocationStillAuthorized(wrong, descriptor), "required checkpoint remains mandatory");
        wrong = Create(InvocationLane.ExternalMcpWrite, "external");
        wrong.ExecutionContext.Remove("operationId");
        Check(!IsInvocationStillAuthorized(wrong, descriptor), "external write requires its authorized operation ID");
        wrong = Create(InvocationLane.ApprovedWrite, "mismatch");
        descriptor.Name = "different_registered_tool";
        Check(!IsInvocationStillAuthorized(wrong, descriptor) && LastAuthorizationFailure == "tool_mismatch",
            "approval cannot target a different tool");
        descriptor.Name = "test_write";
        descriptor.SafetyControl = VRCForgeSafetyControl.PrepareCheckpoint;
        Check(!IsInvocationStillAuthorized(wrong, descriptor) && LastAuthorizationFailure == "tool_not_approved",
            "checkpoint operation remains exclusive to the safety-control lane");
        return 0;
    }
}
'''.replace("MEMBERS", members), 13)
