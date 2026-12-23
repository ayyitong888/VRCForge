using UnityEditor;
using UnityEngine;
using VRC.SDK3.Avatars.Components;

namespace VRCForge.Editor
{
    internal static class AvatarModule
    {
        [InitializeOnLoadMethod]
        private static void Register()
        {
            AvatarServices.ResolveDescriptor = AvatarAuthoringCrudCore.ResolveAvatarDescriptor;
            AvatarServices.FxController = component => AvatarAuthoringCrudCore.GetFxController((VRCAvatarDescriptor)component);
            AvatarServices.Descriptors = () => Resources.FindObjectsOfTypeAll<VRCAvatarDescriptor>();
            AvatarServices.VisemeMesh = renderer => renderer.GetComponentInParent<VRCAvatarDescriptor>(true)?.VisemeSkinnedMesh;
#if !VRC_CLIENT
            AvatarServices.ResolveFix = NativeSdkFixActions.Resolve;
            AvatarServices.ReadAlerts = VrchatSdkBuilderAlertsTool.HandleCommand;
            BuildTestJobs.Register(VrchatBuildTestTool.ToolName, VrchatBuildTestTool.RequestStop, VrchatBuildTestTool.CompletionFor);
#endif
        }
    }
}
