using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    internal static class WorldModule
    {
        [UnityEditor.InitializeOnLoadMethod]
        private static void Register()
        {
            UnityEditPlan.WorldStep = UdonScene.Plan;
            EngramJournal.World = WorldEngram.Read;
            UnityEditPlan.WorldOwned = (component, root) => component is UdonSharp.UdonSharpBehaviour ||
                (component is VRC.Udon.UdonBehaviour && (root == nameof(VRC.Udon.UdonBehaviour.programSource)
                    || component.GetType().GetField(root) == null));
        }

        internal static string Contract => VRCForgeMcpToolContract.ToolContractVersion;
    }
}
