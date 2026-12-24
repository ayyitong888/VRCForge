using System;
using System.Collections.Generic;
using System.Linq;
using UnityEditor;
using UnityEditor.Animations;
using UnityEngine;
using VRC.SDK3.Avatars.Components;

namespace VRCForge.Editor
{
    internal static class AvatarFxAnimatorScanServices
    {
        [InitializeOnLoadMethod]
        private static void Register()
        {
            ComponentTools.ResolveAvatarContext = ResolveContext;
        }

        private static ComponentTools.AvatarAnimatorScanContext ResolveContext(
            string avatarPath,
            string rendererPath,
            List<string> blendshapeNames,
            bool measureSourceChestSizeKeys)
        {
            var descriptor = AvatarAuthoringCrudCore.ResolveAvatarDescriptor(avatarPath ?? "");
            var authorDescriptor = !string.IsNullOrEmpty(rendererPath)
                ? PrefabUtility.GetCorrespondingObjectFromSource(descriptor)
                : null;
            var sourceController = authorDescriptor != null
                ? AvatarAuthoringCrudCore.GetFxController(authorDescriptor)
                : null;
            var controller = sourceController ?? ResolveFxController(descriptor, required: !measureSourceChestSizeKeys);

            var avatarTransformPath = AvatarAuthoringCrudCore.GetTransformPath(descriptor.transform);
            return new ComponentTools.AvatarAnimatorScanContext
            {
                controller = controller,
                avatarName = descriptor.name,
                avatarPath = avatarTransformPath,
                authorPrefabBlendshapeDefaults = ReadAuthorPrefabBlendshapeDefaults(
                    descriptor, rendererPath, blendshapeNames, measureSourceChestSizeKeys),
                authorMenu = sourceController != null
                    ? AvatarControlScanner.ReadAuthorMenu(authorDescriptor, avatarTransformPath)
                    : null
            };
        }

        private static AnimatorController ResolveFxController(VRCAvatarDescriptor descriptor, bool required)
        {
            var controller = AvatarAuthoringCrudCore.GetFxController(descriptor);
            if (required && controller == null)
                throw new InvalidOperationException("No FX AnimatorController found on the avatar.");
            return controller;
        }

        private static object ReadAuthorPrefabBlendshapeDefaults(
            Component descriptor, string rendererPath, List<string> names, bool measureSourceChestSizeKeys)
        {
            if (descriptor == null || string.IsNullOrEmpty(rendererPath)
                || (!measureSourceChestSizeKeys && (names == null || names.Count == 0)))
                return null;

            var renderers = descriptor.GetComponentsInChildren<SkinnedMeshRenderer>(true)
                .Where(renderer => AvatarAuthoringCrudCore.GetTransformPath(renderer.transform) == rendererPath)
                .Take(2).ToArray();
            if (renderers.Length != 1) return null;

            var source = PrefabUtility.GetCorrespondingObjectFromSource(renderers[0]);
            if (source == null || source.sharedMesh == null) return null;
            var assetPath = AssetDatabase.GetAssetPath(source);
            if (string.IsNullOrEmpty(assetPath)) return null;

            var sourceSizing = measureSourceChestSizeKeys
                ? SkinnedMeshChestMeasurement.ClassifySourceSizeKeys(source, source.sharedMesh)
                : null;
            var selected = sourceSizing != null ? sourceSizing.keys.Select(key => key.name) : names;
            var weights = new List<object>();
            foreach (var name in selected.Distinct(StringComparer.Ordinal))
            {
                if (string.IsNullOrEmpty(name)) return null;
                var index = source.sharedMesh.GetBlendShapeIndex(name);
                if (index < 0) return null;
                var weight = source.GetBlendShapeWeight(index);
                if (float.IsNaN(weight) || float.IsInfinity(weight)) return null;
                weights.Add(new { name, weight });
            }
            if (sourceSizing != null) return new { assetPath, rendererPath, weights, sourceSizing };
            return new { assetPath, rendererPath, weights };
        }
    }
}
