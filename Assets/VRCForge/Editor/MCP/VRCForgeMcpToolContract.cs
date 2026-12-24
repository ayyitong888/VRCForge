using System;
using System.Collections.Generic;
using System.Linq;
using System.Reflection;
using System.Runtime.CompilerServices;
using VRCForge.Core.MCP;

[assembly: InternalsVisibleTo("VRCForge.Avatar.Editor")]
[assembly: InternalsVisibleTo("VRCForge.World.Editor")]

namespace VRCForge.Editor
{
    internal static class VRCForgeMcpToolContract
    {
        internal const string CoreIdentity = "vrcforge.unity-core";
        internal const string HandshakeProtocol = "vrcforge.core-handshake.v1";
        internal const string ProductVersion = "2.0.0";
        internal const string ToolContractVersion = "209";

        private static readonly List<string> RegistrationIssues = new List<string>();
        private static readonly Lazy<VRCForgeToolDescriptor[]> RegisteredTools =
            new Lazy<VRCForgeToolDescriptor[]>(() => VRCForgeToolRegistry.Discover(
                OwnedAssemblies(), RegistrationIssues.Add).Tools.ToArray());

        internal static readonly string[] EnabledModules =
        {
            "core",
#if VRCFORGE_SDK_BASE && VRCFORGE_SDK_AVATARS
            "avatar",
#endif
#if VRCFORGE_SDK_BASE && VRCFORGE_SDK_WORLDS
            "world",
#endif
        };

        private static IEnumerable<Assembly> OwnedAssemblies()
        {
            yield return typeof(VRCForgeMcpToolContract).Assembly;
            foreach (var module in EnabledModules.Skip(1))
            {
                var name = module == "avatar" ? "VRCForge.Avatar.Editor" : "VRCForge.World.Editor";
                Assembly assembly;
                try { assembly = Assembly.Load(name); }
                catch (Exception error)
                {
                    RegistrationIssues.Add(name + ": " + error.Message);
                    continue;
                }
                yield return assembly;
            }
        }

        internal static VRCForgeToolDescriptor[] Snapshot(Action<string> reportIssue)
        {
            var snapshot = RegisteredTools.Value;
            foreach (var issue in RegistrationIssues)
            {
                reportIssue(issue);
            }
            return snapshot;
        }

        internal static string[] Issues => RegistrationIssues.ToArray();

        internal static bool IsRegisteredTool(string name)
        {
            return RegisteredTools.Value.Any(descriptor => descriptor.Name == name);
        }
    }
}
