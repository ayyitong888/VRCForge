using Newtonsoft.Json.Linq;
using VRC.SDK3.Avatars.ScriptableObjects;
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
            EngramJournal.Avatar = (item, node) =>
            {
                if (item is VRCAvatarDescriptor descriptor)
                {
                    node["root"] = node["avatarPath"] = (string)node["gameObjectPath"];
                    var fx = AvatarAuthoringCrudCore.GetFxController(descriptor);
                    if (fx) EngramFacts.Edge(node, "fx", fx, AssetDatabase.GetAssetPath(fx));
                }
                if (!(item is VRCExpressionParameters asset) || asset.parameters == null) return;
                var bits = asset.CalcTotalCost();
                var edges = (JArray)node["edges"];
                edges.Add(new JArray("sync_bits", EngramFacts.Key(asset), "parameters", null,
                    bits, VRCExpressionParameters.MAX_PARAMETER_COST));
                if (bits > VRCExpressionParameters.MAX_PARAMETER_COST)
                    EngramFacts.Issue(node, "parameter_budget_exceeded", bits.ToString());
                foreach (var parameter in asset.parameters)
                    if (parameter != null && !string.IsNullOrEmpty(parameter.name))
                        edges.Add(new JArray("parameter", EngramFacts.Key(asset), parameter.name,
                            null, parameter.valueType.ToString(), parameter.networkSynced));
            };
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
