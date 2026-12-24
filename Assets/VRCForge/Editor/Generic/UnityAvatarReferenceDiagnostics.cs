namespace VRCForge.Editor
{
    internal static partial class AvatarCommandDescriptions
    {
        internal const string ScanAvatarReferenceDiagnostics = "when-to-use: read missing scripts and serialized missing object references on any scene object or all loaded scenes; loaded Avatar targets also include menu parameter declaration facts. when-NOT-to-use: do not scan project assets or treat an ordinary unassigned null field or an undeclared possible SDK built-in as an error. Negative example: a null field with instance ID zero is not reported as a broken reference.";
    }
}
