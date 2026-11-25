#if UNITY_EDITOR
using UnityEditor;
using UnityEngine;

namespace VRCForge.Core.MCP
{
    public static class VRCForgeApprovedObjectReceipt
    {
        public static bool Matches(string targetGlobalObjectId, GameObject target)
        {
            return string.IsNullOrEmpty(targetGlobalObjectId)
                || (target != null && GlobalObjectId.GetGlobalObjectIdSlow(target).ToString() == targetGlobalObjectId);
        }
    }
}
#endif
