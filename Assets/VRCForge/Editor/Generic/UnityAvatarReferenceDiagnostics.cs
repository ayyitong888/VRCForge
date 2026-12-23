namespace VRCForge.Editor
{
    internal static partial class AvatarCommandDescriptions
    {
        internal const string ScanAvatarReferenceDiagnostics = "when-to-use: read missing script components and serialized missing object-reference signals under one exact scene avatar hierarchy, alongside menu parameter declaration facts. when-NOT-to-use: do not use this as a general null-reference validator, scan project assets, or infer that undeclared menu parameters are invalid because VRChat SDK built-ins may be implicit. Negative example: a null serialized field with instance ID zero is not reported as a broken reference.";
    }
}
