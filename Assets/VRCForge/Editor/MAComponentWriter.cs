namespace VRCForge.Editor
{
    internal static partial class AvatarCommandDescriptions
    {
        internal const string AddModularAvatarComponent = "Add or update a common Modular Avatar component (MergeArmature, BoneProxy, MenuInstaller, MergeAnimator, Parameters, or a fully-qualified nadena.dev type) on a scene object. Add is the default and preserves add-only behavior; update requires action=update, an explicit componentIndex, and expectedComponentGlobalObjectId. Resolves AvatarObjectReference fields from object paths, loads asset/scene object references by member type, and sets scalar/enum fields. Undo-registered. Supports preview.";
        internal const string InspectModularAvatarComponent = "when-to-use: inspect a specific Modular Avatar component's presence, count/type, scene dirty state, references and writable nested field shapes before configuring it. when-NOT-to-use: this only reads; for example, do not use inspection to apply a Bindings or Objects change.";
    }
}
