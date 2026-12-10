using System;
using System.Collections.Generic;
using System.Linq;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    internal static class VRCForgeMcpToolContract
    {
        internal const string CoreIdentity = "vrcforge.unity-core";
        internal const string HandshakeProtocol = "vrcforge.core-handshake.v1";
        internal const string ProductVersion = "1.12.0-next.5";
        internal const string ToolContractVersion = "203";

        private static readonly List<string> RegistrationIssues = new List<string>();
        private static readonly Lazy<VRCForgeToolDescriptor[]> RegisteredTools =
            new Lazy<VRCForgeToolDescriptor[]>(() => VRCForgeToolRegistry.DiscoverOwned(
                typeof(VRCForgeMcpToolContract).Assembly, RegistrationIssues.Add).Tools.ToArray());

        internal static VRCForgeToolDescriptor[] Snapshot(Action<string> reportIssue)
        {
            var snapshot = RegisteredTools.Value;
            foreach (var issue in RegistrationIssues)
            {
                reportIssue(issue);
            }
            return snapshot;
        }

        internal static bool IsRegisteredTool(string name)
        {
            return RegisteredTools.Value.Any(descriptor => descriptor.Name == name);
        }
    }
}
