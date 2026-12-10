using System;
using System.Linq;
using System.Reflection;
using UnityEngine;
using VRC.SDKBase.Editor;
using Object = UnityEngine.Object;

// Copy only into an isolated Editor fixture alongside UpgradePackageProbe.
public static class BuildTestSdkFaultReplay
{
    public static void Observe()
    {
        var original = VRC_SdkBuilder.RunExportAndTestAvatarBlueprint;
        var exporter = original.GetInvocationList().Select(handler => handler.Target).OfType<ISDKAvatarBuilder>().Single();
        var adapterType = Type.GetType("VRCForge.Editor.VrchatBuildTestTool+SdkLocalTestDispatch, VRCForge.Editor", true);
        var target = new GameObject("Build & Test callback replay");
        var fault = new System.IO.IOException("Injected failure after the SDK reported build progress");
        Func<GameObject, bool> failBeforeNativeExport = _ => throw fault;
        var dispatch = failBeforeNativeExport + original;
        string received = null;
        EventHandler<string> handleError = (_, message) => received = message;
        exporter.OnBuildError += handleError;
        try
        {
            VRC_SdkBuilder.RunExportAndTestAvatarBlueprint = dispatch;
            try { dispatch(target); }
            catch (System.IO.IOException) { }
            Require(received == null, "The escaped failure unexpectedly produced an SDK error callback.");

            using (var adapter = (IDisposable)Activator.CreateInstance(adapterType,
                BindingFlags.Instance | BindingFlags.NonPublic, null, new object[] { target }, null))
            {
                var result = VRC_SdkBuilder.RunExportAndTestAvatarBlueprint(target);
                Require(!result && received == fault.Message, "The actual SDK builder did not receive the failure callback.");
                Require(ReferenceEquals(VRC_SdkBuilder.RunExportAndTestAvatarBlueprint, dispatch),
                    "The SDK delegate was not restored after the handler returned.");
            }

            Debug.Log("G_BUILD_TEST_REPLAY sdk=" + UnityEditor.PackageManager.PackageInfo.FindForAssembly(exporter.GetType().Assembly)?.version
                + " missing_callback_before=true actual_sdk_callback_after=true dispatch_restored=true");
        }
        finally
        {
            exporter.OnBuildError -= handleError;
            VRC_SdkBuilder.RunExportAndTestAvatarBlueprint = original;
            Object.DestroyImmediate(target);
        }

        UpgradePackageProbe.Observe();
    }

    private static void Require(bool condition, string message)
    {
        if (!condition) throw new InvalidOperationException(message);
    }
}
