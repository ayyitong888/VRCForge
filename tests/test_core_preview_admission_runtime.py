"""Execute preview admission with modes read from the Core tool annotations."""

import pytest

from test_curve_fx_authoring_runtime_contract import method
from test_fx_authoritative_state_preview import compile_probe
from unity_core_test_source import core_source, tool_metadata


@pytest.mark.parametrize("tool", ["vrc_unpack_prefab", "vrc_apply_diagnostic_fix", "vrc_setup_outfit",
                                  "vrc_restore_safe_backup", "vrc_set_property"])
def test_preview_requires_registered_tool_and_safe_effects(tmp_path, tool):
    source = core_source()
    predicates = "\n".join(method(source, name) for name in (
        "private static bool HasAllowedPreviewRequest(",
        "private static bool HasBooleanValue(",
        "private static bool HasCanonicalControl(",
        "private static bool HasOptionalFalseControl(",
        "private static bool IsJobPollRequest(",
    ))
    mode = tool_metadata("PreviewMode", "VRCForgePreviewMode").get(tool, "None")
    poll_lane = '"app_setup_outfit_poll"' if tool == "vrc_setup_outfit" else "null"
    compile_probe(tmp_path, r'''
using System;
using System.Linq;
using Newtonsoft.Json.Linq;
enum VRCForgePreviewMode { None, Explicit, RestoreBackup }
sealed class VRCForgeToolDescriptor {
    public VRCForgePreviewMode PreviewMode = VRCForgePreviewMode.MODE;
    public string JobPollLane = POLL_LANE;
}
sealed class PreviewInputs {
    public bool preview { get; set; }
    public string jobId { get; set; }
}
static class Probe {
    MEMBERS
    static void Check(bool ok, string label) {
        if (!ok) throw new Exception(label);
        Console.WriteLine("PASS " + label);
    }
    static int Main() {
        var tool = new VRCForgeToolDescriptor();
        Check(!HasAllowedPreviewRequest(tool, new JObject { ["preview"] = false }), "false cannot gain preview authority");
        Check(!HasAllowedPreviewRequest(tool, new JObject { ["preview"] = "true" }), "string cannot gain preview authority");
        Check(!HasAllowedPreviewRequest(tool, new JObject()), "implicit preview is rejected");
        Check(HasAllowedPreviewRequest(tool, new JObject { ["preview"] = true, ["extensionMetadata"] = 1 }) ==
            (tool.PreviewMode != VRCForgePreviewMode.None), "only a registered preview can use the preview lane");
        var ambiguous = new JObject { ["preview"] = true, ["Preview"] = false };
        Check(!ambiguous.ToObject<PreviewInputs>().preview && !HasAllowedPreviewRequest(tool, ambiguous),
            "case-insensitive DTO override cannot enter preview");
        if (tool.PreviewMode == VRCForgePreviewMode.RestoreBackup)
            Check(!HasAllowedPreviewRequest(tool, new JObject { ["preview"] = true, ["allowProjectMismatch"] = true })
                && !HasAllowedPreviewRequest(tool, new JObject { ["preview"] = true, ["AllowProjectMismatch"] = true }),
                "preview cannot disclose a different project's backup");
        if (tool.JobPollLane != null) {
            Check(!HasAllowedPreviewRequest(tool, new JObject { ["preview"] = true, ["jobId"] = "job" })
                && !HasAllowedPreviewRequest(tool, new JObject { ["preview"] = true, ["JobId"] = "job" }),
                "preview cannot invoke the write continuation");
            var poll = new JObject { ["jobId"] = Guid.NewGuid().ToString("N"), ["JobId"] = "" };
            Check(poll.ToObject<PreviewInputs>().jobId == "" && !IsJobPollRequest(poll),
                "a DTO override cannot replace the polling job ID with a fresh write");
        }
        return 0;
    }
}
'''.replace("MEMBERS", predicates).replace("MODE", mode).replace("POLL_LANE", poll_lane),
                  7 if tool == "vrc_setup_outfit" else 6 if mode == "RestoreBackup" else 5)
