using System;
using System.IO;
using Newtonsoft.Json.Linq;
using UnityEngine;
using VRCForge.Editor;
using Server = VRCForge.Editor.VRCForgeMcpCoreServer;

// Compile in the isolated Editor fixture. Call on the main thread with a bound GM
// avatar in Play Mode and a fresh prepared two-view stateBatch from prepare_request.
internal static class RuntimeObservationStopReplay
{
    public static void Run(JObject arguments)
    {
        const string tool = "vrc_start_runtime_observation";
        const string protocol = "2026-07-28";
        object session = null;
        var binding = new JObject { ["projectId"] = Server.CurrentProjectId, ["instanceId"] = Server.CurrentInstanceId };
        var meta = new JObject
        {
            ["io.modelcontextprotocol/protocolVersion"] = protocol,
            ["io.modelcontextprotocol/clientCapabilities"] = new JObject(),
            ["io.vrcforge/protocolRange"] = new JObject { ["minimum"] = protocol, ["maximum"] = protocol },
            ["io.vrcforge/projectBinding"] = binding
        };
        JObject Call(string method, JObject parameters)
        {
            parameters["_meta"] = meta.DeepClone();
            var response = Server.HandleMessageForTesting(new JObject {
                ["jsonrpc"] = "2.0", ["id"] = 1, ["method"] = method, ["params"] = parameters
            }, ref session);
            return response["result"] as JObject ?? throw new Exception(method + " failed");
        }

        var turn = new JObject { ["sessionId"] = "session", ["turnId"] = "turn", ["clientTurnId"] = "client" };
        var execution = Guid.NewGuid().ToString("N");
        meta["io.vrcforge/sessionToken"] = Call("server/discover", new JObject())["sessionToken"];
        meta["io.vrcforge/asyncWrite"] = true;
        var context = new JObject {
            ["lane"] = "approved_write", ["executionId"] = execution, ["approvalId"] = "fixture",
            ["checkpointId"] = "fixture", ["targetTool"] = tool, ["unityToolName"] = tool
        };
        context.Merge(binding);
        context.Merge(turn);
        meta["io.vrcforge/approvedExecution"] = context;
        var queued = Call("tools/call", new JObject { ["name"] = tool, ["arguments"] = arguments });
        if ((string)queued["status"] != "queued") throw new Exception("Observation was not queued.");

        meta["io.vrcforge/approvedExecution"] = new JObject(binding) { ["lane"] = "app_build_test_stop" };
        int renders = 0;
        bool wrong = false, accepted = false;
        void BeforeRender(Camera camera)
        {
            if (!camera.GetComponent<VRCForge.RuntimeObservationFramePump>() || ++renders != 1) return;
            wrong = (bool)Call("server/stop-build-test", new JObject(turn) { ["turnId"] = "other" })["stopRequested"];
            accepted = (bool)Call("server/stop-build-test", turn)["stopRequested"];
        }
        Camera.onPreRender += BeforeRender;
        try { Server.DrainForTesting(); }
        finally { Camera.onPreRender -= BeforeRender; }

        var receipt = UnityAsyncJobRegistry.ReadMcpWriteSnapshot(execution)["result"]?["structuredContent"];
        if (wrong || !accepted || renders != 1 || (string)receipt?["code"] != "cancelled_by_user"
            || (bool?)receipt?["data"]?["mutationStarted"] != false || RuntimeObservation.HasActiveWrite
            || Directory.Exists((string)arguments["outputDirectory"])
            || Resources.FindObjectsOfTypeAll<VRCForge.RuntimeObservationFramePump>().Length != 0)
            throw new Exception($"Baseline stop: wrong={wrong}, accepted={accepted}, renders={renders}, "
                + $"mutation={receipt?["data"]?["mutationStarted"]}, active={RuntimeObservation.HasActiveWrite}");
    }
}
