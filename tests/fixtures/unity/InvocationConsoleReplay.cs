using System;
using System.Linq;
using System.Reflection;
using System.Threading.Tasks;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.Compilation;
using UnityEngine;

// Run in the isolated Core fixture with BuildTestSdkFaultReplay and UpgradePackageProbe.
public static class InvocationConsoleReplay
{
    public static void Observe()
    {
        const BindingFlags NonPublic = BindingFlags.Static | BindingFlags.NonPublic;
        var capture = Type.GetType("VRCForge.Editor.InvocationConsoleCapture, VRCForge.Editor", true);
        var begin = capture.GetMethod("Begin", NonPublic);
        var end = capture.GetMethod("End", NonPublic);
        var compile = Type.GetType("VRCForge.Editor.CompileErrorMonitor, VRCForge.Editor", true);

        Debug.Log("G_CONSOLE_PRIOR");
        var cursor = begin.Invoke(null, Array.Empty<object>());
        Task.Run(() => Debug.Log("G_CONSOLE_WORKER")).GetAwaiter().GetResult();
        compile.GetMethod("OnAssemblyCompilationFinished", NonPublic).Invoke(null, new object[]
        {
            "G_ExampleAssembly.dll", new[] { new CompilerMessage { message = "G_CONSOLE_COMPILER", type = CompilerMessageType.Warning } },
        });

        var receipt = (JObject)end.Invoke(null, new[] { cursor });
        var entries = ((JArray)receipt["entries"]).Cast<JObject>().ToArray();
        Require(entries.Any(entry => entry.Value<string>("message") == "G_CONSOLE_WORKER" && entry.Value<string>("source") == "console"),
            "The worker's real Unity Application event was missing.");
        Require(entries.Any(entry => entry.Value<string>("message") == "G_CONSOLE_COMPILER" && entry.Value<string>("source") == "compilation"),
            "The compilation callback's fresh diagnostic was missing.");
        Require(entries.All(entry => entry.Value<string>("message") != "G_CONSOLE_PRIOR"), "The prior entry leaked into the new invocation.");
        var retained = JArray.Parse(SessionState.GetString("VRCForge.InvocationConsole.v1", "[]"));
        Require(entries.All(entry => retained.Any(stored => JToken.DeepEquals(stored, entry))),
            "The emitted new entries were missing from SessionState.");
        var next = begin.Invoke(null, Array.Empty<object>());
        var nextReceipt = (JObject)end.Invoke(null, new[] { next });
        Require(((JArray)nextReceipt["entries"]).Count == 0, "The next invocation replayed old diagnostics.");

        SessionState.EraseString("VRCForge.CompileErrors");
        compile.GetMethod("OnCompilationFinished", NonPublic).Invoke(null, new object[] { null });
        Debug.Log("G_INVOCATION_CONSOLE_REPLAY worker_event=true compiler_event=true prior_excluded=true persisted=true next_empty=true");
        BuildTestSdkFaultReplay.Observe();
    }

    private static void Require(bool condition, string message)
    {
        if (!condition) throw new InvalidOperationException(message);
    }
}
