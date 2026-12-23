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
        internal static Func<Component[]> Descriptors = () => Array.Empty<Component>();
        internal static Func<SkinnedMeshRenderer, SkinnedMeshRenderer> VisemeMesh { get; set; }
        internal static Func<JObject, Action> ResolveFix { get; set; }
        internal static Func<JObject, object> ReadAlerts { get; set; }
    }
}
