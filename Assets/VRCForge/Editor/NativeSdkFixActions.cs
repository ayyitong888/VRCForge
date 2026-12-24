using System;
using Newtonsoft.Json.Linq;
using UnityEditor.Animations;
using UnityEngine;

namespace VRCForge.Editor
{
    internal static class AvatarServices
    {
        internal static Func<string, Component> ResolveDescriptor = _ => throw new InvalidOperationException("Avatar SDK is unavailable.");
        internal static Func<Component, AnimatorController> FxController { get; set; }
        internal static Func<Component, string, string, AnimatorController> EnsureFxController { get; set; }
        internal static Action<Component> EnsureValidFxReference { get; set; }
        internal static Func<Component, System.Collections.Generic.IEnumerable<AnimatorController>> OtherPlayableControllers { get; set; }
        internal static Func<Component[]> Descriptors = () => Array.Empty<Component>();
        internal static Func<Component, object> ReadReferenceMenuEvidence { get; set; }
        internal static Func<SkinnedMeshRenderer, SkinnedMeshRenderer> VisemeMesh { get; set; }
        internal static Func<JObject, Action> ResolveFix { get; set; }
        internal static Func<JObject, object> ReadAlerts { get; set; }
    }
}
