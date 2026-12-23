namespace VRCForge.Editor
{
    internal static partial class AvatarCommandDescriptions
    {
        internal const string EnsureExpressionParameter = "Create or update an avatar VRCExpressionParameters entry (Bool/Int/Float), creating the parameters asset if missing. Supports preview.";
        internal const string EnsureExpressionMenuControl = "Create an avatar expression menu control under a menu path, creating root/submenus when needed. Supports Toggle/SubMenu and preview.";
        internal const string EnsureAnimatorState = "Ensure an FX animator parameter, layer, state, optional generated clip, and Any-State transition condition. Supports preview.";
    }
}
