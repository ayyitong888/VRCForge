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
            UnityEditPlan.Wardrobe = WardrobeManagerWriter.PlanOption;
            AvatarServices.ResolveDescriptor = AvatarAuthoringCrudCore.ResolveAvatarDescriptor;
            AvatarServices.FxController = component => AvatarAuthoringCrudCore.GetFxController((VRCAvatarDescriptor)component);
            AvatarServices.Descriptors = () => Resources.FindObjectsOfTypeAll<VRCAvatarDescriptor>();
            AvatarServices.ReadReferenceMenuEvidence = component => UnityAvatarReferenceDiagnostics.ReadMenuParameterEvidence(component.gameObject);
            AvatarServices.VisemeMesh = renderer => renderer.GetComponentInParent<VRCAvatarDescriptor>(true)?.VisemeSkinnedMesh;
            AvatarServices.EnsureFxController = (component, directory, path) => AvatarAuthoringCrudCore.EnsureFxController((VRCAvatarDescriptor)component, directory, path);
            AvatarServices.EnsureValidFxReference = component => AvatarAuthoringCrudCore.EnsureNoBrokenFxReference((VRCAvatarDescriptor)component);
            AvatarServices.OtherPlayableControllers = AvatarPlayableControllers.OtherLayers;
#if !VRC_CLIENT
            AvatarServices.ResolveFix = NativeSdkFixActions.Resolve;
            AvatarServices.ReadAlerts = VrchatSdkBuilderAlertsTool.HandleCommand;
            BuildTestJobs.Register(VrchatBuildTestTool.ToolName, VrchatBuildTestTool.RequestStop, VrchatBuildTestTool.CompletionFor);
#endif
        }
    }
}
