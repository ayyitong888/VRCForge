using System;
using System.Collections.Generic;
using System.Linq;
using UnityEngine;

namespace VRCForge.Editor
{
    // Facts that do not depend on an anatomical label. Callers choose the exact
    // shape names and the mutual-exclusion group; this class does not infer either.
    internal static class SkinnedMeshGeometryPrimitives
    {
        internal sealed class BlendshapeGroupResult
        {
            public string status { get; set; }
            public object weights { get; set; }
            public string[] requestedNames { get; set; }
            public string[] mutualExclusionGroup { get; set; }
            public string[] activeNames { get; set; }
            public bool mutuallyExclusiveGroupCoActive => activeNames.Length > 1;
        }

        internal static BlendshapeGroupResult MeasureBlendshapeGroup(
            SkinnedMeshRenderer renderer, string[] names, string[] mutualExclusionGroup)
        {
            names = names ?? Array.Empty<string>();
            mutualExclusionGroup = mutualExclusionGroup ?? Array.Empty<string>();
            if (names.Length == 0 && mutualExclusionGroup.Length == 0) return null;
            if (names.Any(string.IsNullOrWhiteSpace) || names.Distinct(StringComparer.Ordinal).Count() != names.Length)
                throw new ArgumentException("blendshapeNames must contain distinct exact BlendShape names.");
            if (mutualExclusionGroup.Length != 0 &&
                (mutualExclusionGroup.Any(string.IsNullOrWhiteSpace) ||
                mutualExclusionGroup.Distinct(StringComparer.Ordinal).Count() != mutualExclusionGroup.Length ||
                mutualExclusionGroup.Except(names, StringComparer.Ordinal).Any() || mutualExclusionGroup.Length < 2))
                throw new ArgumentException("exclusiveBlendshapeNames must be an exact group of at least two blendshapeNames.");

            var mesh = renderer.sharedMesh;
            var weights = names.Select(name =>
            {
                var index = mesh.GetBlendShapeIndex(name);
                if (index < 0) throw new ArgumentException($"Each blendshapeNames value must exist on the current renderer: '{name}'.");
                var weight = renderer.GetBlendShapeWeight(index);
                if (float.IsNaN(weight) || float.IsInfinity(weight))
                    throw new ArgumentException($"BlendShape weight must be finite: '{name}'.");
                return new { name, weight };
            }).ToArray();
            var active = weights.Where(item => item.weight != 0f && mutualExclusionGroup.Contains(item.name))
                .Select(item => item.name).ToArray();
            return new BlendshapeGroupResult
            {
                status = "measured",
                weights = weights,
                requestedNames = names,
                mutualExclusionGroup = mutualExclusionGroup,
                activeNames = active,
            };
        }
    }
}
