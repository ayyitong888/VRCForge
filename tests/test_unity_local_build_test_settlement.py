"""Replay the installed SDK's Build & Test settlement protocol around Core's real adapter."""

from test_constraint_conversion_scope_runtime import ROOT, run
from test_curve_fx_authoring_runtime_contract import method


STUBS = r'''
using System;
using System.Linq;
using System.Reflection;
using System.Threading.Tasks;

sealed class GameObject { }

interface ISDKBuilder
{
    event EventHandler<string> OnBuildError;
}

interface ISDKAvatarBuilder : ISDKBuilder { }

static class VRC_SdkBuilder
{
    internal static Func<GameObject, bool> RunExportAndTestAvatarBlueprint;
}

static class Debug
{
    internal static void LogException(Exception exception) { throw exception; }
}

sealed class Exporter : ISDKAvatarBuilder
{
    public event EventHandler<string> OnBuildError;
    internal Func<bool> ExportOperation = () => true;
    internal int Exports;

    internal bool Export(GameObject avatar)
    {
        Exports++;
        return ExportOperation();
    }

    internal bool Fail(string message)
    {
        OnBuildError?.Invoke(this, message);
        return false;
    }
}
'''


PROBE = r'''
    static void Check(bool condition, string message)
    {
        if (!condition) throw new Exception(message);
    }

    static string ReplaySdkDispatch(Exporter exporter, GameObject avatar)
    {
        string reportedError = null;
        exporter.OnBuildError += (_, message) => reportedError = message;
        try { VRC_SdkBuilder.RunExportAndTestAvatarBlueprint(avatar); }
        catch { /* SDK waits for its success and error events after the catch. */ }
        return reportedError;
    }

    static void ReplayMissingTerminalEvent()
    {
        var avatar = new GameObject();
        var exporter = new Exporter();
        Func<GameObject, bool> original = exporter.Export;
        VRC_SdkBuilder.RunExportAndTestAvatarBlueprint = original;
        bool progressWasReported = false;
        var exportFailure = new System.IO.IOException("previous build bundle could not be removed");
        exporter.ExportOperation = () =>
        {
            progressWasReported = true; // G's last observed event was Build Complete.
            throw exportFailure;
        };
        Check(ReplaySdkDispatch(exporter, avatar) == null && progressWasReported,
              "The bare SDK never emits the terminal event when this exception is swallowed");

        using (var dispatch = new SdkLocalTestDispatch(avatar))
        {
            Check(ReplaySdkDispatch(exporter, avatar) == exportFailure.Message,
                  "The SDK receives the original failure from the exact export operation");
            Check(ReferenceEquals(dispatch.DispatchException, exportFailure), "The original error survives in diagnostics");
            Check(ReferenceEquals(VRC_SdkBuilder.RunExportAndTestAvatarBlueprint, original), "Dispatch is restored after export unwinds");
        }
    }

    static void ReplayStopAtDispatchBoundaries()
    {
        var avatar = new GameObject();
        var exporter = new Exporter();
        Func<GameObject, bool> original = exporter.Export;
        VRC_SdkBuilder.RunExportAndTestAvatarBlueprint = original;
        using (var dispatch = new SdkLocalTestDispatch(avatar))
        {
            dispatch.RequestStop("Stop before the export");
            Check(ReplaySdkDispatch(exporter, avatar) == "Stop before the export" && exporter.Exports == 0,
                  "Stop before export never invokes an editor write");
        }

        using (var dispatch = new SdkLocalTestDispatch(avatar))
        {
            var errors = 0;
            exporter.OnBuildError += (_, message) => errors++;
            exporter.ExportOperation = () =>
            {
                dispatch.RequestStop("Stop while the export is active");
                Check(errors == 0, "Do not signal terminal failure while the exporter is still active");
                return true;
            };
            Check(ReplaySdkDispatch(exporter, avatar) == "Stop while the export is active" && errors == 1,
                  "An active export reports the interruption after it returns");
            dispatch.RequestStop("Duplicate stop");
            Check(errors == 1, "A later stop does not dispatch the failure a second time");
        }
    }

    static void PreserveNormalSdkAndOtherOwners()
    {
        var avatar = new GameObject();
        var exporter = new Exporter();
        Func<GameObject, bool> original = exporter.Export;
        VRC_SdkBuilder.RunExportAndTestAvatarBlueprint = original;
        using (var dispatch = new SdkLocalTestDispatch(avatar))
        {
            var errors = 0;
            exporter.OnBuildError += (_, message) => errors++;
            exporter.ExportOperation = () => exporter.Fail("Standard SDK failure");
            Check(ReplaySdkDispatch(exporter, avatar) == "Standard SDK failure" && errors == 1,
                  "An ordinary SDK error is neither replaced nor replayed");
        }

        Func<GameObject, bool> otherOwner = new Exporter().Export;
        using (var dispatch = new SdkLocalTestDispatch(avatar))
        {
            exporter.ExportOperation = () => true;
            Check(ReplaySdkDispatch(exporter, new GameObject()) == null && exporter.Exports == 2,
                  "Other targets pass through the original SDK delegate");
            Check(ReplaySdkDispatch(exporter, avatar) == null && exporter.Exports == 3,
                  "The exact target retains normal SDK success");
            VRC_SdkBuilder.RunExportAndTestAvatarBlueprint = otherOwner;
        }
        Check(ReferenceEquals(VRC_SdkBuilder.RunExportAndTestAvatarBlueprint, otherOwner),
              "Disposal leaves a replacement delegate owned by someone else intact");
    }

    static async Task EnsureOwnerWaitsForSdkCleanup()
    {
        foreach (string reason in new[] {"user stopped", "deadline exceeded"})
        {
            var sdk = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
            var stop = new TaskCompletionSource<string>(TaskCreationOptions.RunContinuationsAsynchronously);
            var signaled = new TaskCompletionSource<string>(TaskCreationOptions.RunContinuationsAsynchronously);
            var owner = WaitForSdkSettlement(sdk.Task, stop.Task, message => signaled.SetResult(message));
            stop.SetResult(reason);
            Check(await signaled.Task == reason && !owner.IsCompleted, "The SDK still owns the write until cleanup completes");
            sdk.SetException(new InvalidOperationException("SDK stopped"));
            try { await owner; throw new Exception("SDK failure was lost"); }
            catch (InvalidOperationException exception) { Check(exception.Message == "SDK stopped", "Preserve terminal SDK failure"); }
        }

        var complete = Task.FromResult(true);
        await WaitForSdkSettlement(complete, Task.FromResult("late stop"),
            _ => throw new Exception("A completed build cannot become interrupted"));
    }

    static async Task Main()
    {
        ReplayMissingTerminalEvent();
        ReplayStopAtDispatchBoundaries();
        PreserveNormalSdkAndOtherOwners();
        await EnsureOwnerWaitsForSdkCleanup();
    }
'''


def test_build_test_uses_sdk_terminal_callbacks_and_holds_write_until_settled(tmp_path):
    source = (ROOT / "Assets/VRCForge/Editor/Avatar/VrchatBuildTestTool.cs").read_text(encoding="utf-8-sig")
    production = "\n".join(method(source, signature) for signature in (
        "internal sealed class SdkLocalTestDispatch", "internal static async Task WaitForSdkSettlement",
    ))
    run(tmp_path, STUBS + "public class Probe {\n" + production + PROBE + "\n}")
