namespace VRCForge.Editor
{
    internal static partial class AvatarCommandDescriptions
    {
        internal const string BuildTestAvatar = "Run the installed VRChat SDK's local Build & Test for one exact scene avatar. This tool never publishes or uploads content.";
        internal const string AvatarUploadReadiness = "when-to-use: inspect one exact loaded avatar and an explicit private-or-public VRChat build-and-upload request, including metadata, styles, content warnings, tags, thumbnail, account, platform, and public-API coverage limits. when-NOT-to-use: do not upload, build, change metadata, sign in, claim full SDK-panel alert enumeration, or treat readiness as publication success. Negative example: do not call it merely because an avatar exists in the scene.";
        internal const string BuildAndUploadAvatar = "when-to-use: after exact readiness and one visibility-aware user confirmation, build and upload one loaded avatar with explicit private-or-public metadata through the public VRChat SDK, then poll the returned jobId. when-NOT-to-use: do not auto-retry, silently change visibility, upload an ambiguous avatar, invoke SDK-panel private Auto Fix actions, or claim local checkpoints can undo a remote upload. Negative example: do not call it when the user only requested local Build & Test.";
    }
}
