using System;
using System.Collections.Generic;
using System.Linq;
using UnityEditor.Animations;
using UnityEngine;
using VRC.SDK3.Avatars.Components;

namespace VRCForge.Editor
{
    internal static class AvatarPlayableControllers
    {
        internal static IEnumerable<AnimatorController> OtherLayers(Component descriptor)
        {
            var avatar = (VRCAvatarDescriptor)descriptor;
            if (avatar == null || !avatar.customizeAnimationLayers) yield break;
            var slots = (avatar.baseAnimationLayers ?? Array.Empty<VRCAvatarDescriptor.CustomAnimLayer>())
                .Concat(avatar.specialAnimationLayers ?? Array.Empty<VRCAvatarDescriptor.CustomAnimLayer>());
            foreach (var slot in slots)
            {
                if (slot.isDefault || slot.type == VRCAvatarDescriptor.AnimLayerType.FX
                    || slot.type == VRCAvatarDescriptor.AnimLayerType.Additive) continue;
                var runtimeController = slot.animatorController;
                while (runtimeController is AnimatorOverrideController wrapper) runtimeController = wrapper.runtimeAnimatorController;
                if (!(runtimeController is AnimatorController controller)) continue;
                yield return controller;
            }
        }
    }
}
