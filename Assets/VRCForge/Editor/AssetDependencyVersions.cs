using System;
using System.Collections.Generic;
using System.Linq;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEngine;

namespace VRCForge.Editor
{
    // Captures the exact Unity dependency closure used by an approved asset write.
    // Paths are kept verbatim after slash canonicalization so Packages and Unity
    // built-in resources remain part of the frozen set when Unity reports them.
    internal static class AssetDependencyVersions
    {
        internal static JObject Capture(params UnityEngine.Object[] roots)
        {
            var paths = ResolveDependencyPaths(roots);
            var result = new JObject();
            foreach (var path in paths)
                result[path] = AssetDatabase.GetAssetDependencyHash(path).ToString();
            return result;
        }

        internal static void Verify(JToken expected, params UnityEngine.Object[] roots)
        {
            if (expected == null || expected.Type != JTokenType.Object)
                throw new InvalidOperationException("The approved asset dependency hashes are missing or malformed.");

            var expectedPaths = new Dictionary<string, string>(StringComparer.Ordinal);
            foreach (var property in ((JObject)expected).Properties())
            {
                var path = NormalizePath(property.Name);
                var hash = property.Value?.Type == JTokenType.String
                    ? property.Value.Value<string>()?.Trim()
                    : null;
                if (string.IsNullOrEmpty(path) || string.IsNullOrEmpty(hash))
                    throw new InvalidOperationException("The approved asset dependency hashes contain an invalid entry.");
                if (expectedPaths.ContainsKey(path))
                    throw new InvalidOperationException("The approved asset dependency hashes contain duplicate paths.");
                expectedPaths[path] = hash;
            }

            var actual = Capture(roots);
            var actualPaths = actual.Properties().ToDictionary(
                property => property.Name,
                property => property.Value.Value<string>() ?? string.Empty,
                StringComparer.Ordinal);
            var added = actualPaths.Keys.Except(expectedPaths.Keys, StringComparer.Ordinal).OrderBy(path => path, StringComparer.Ordinal).ToArray();
            var removed = expectedPaths.Keys.Except(actualPaths.Keys, StringComparer.Ordinal).OrderBy(path => path, StringComparer.Ordinal).ToArray();
            var changed = expectedPaths.Keys.Intersect(actualPaths.Keys, StringComparer.Ordinal)
                .Where(path => !string.Equals(expectedPaths[path], actualPaths[path], StringComparison.OrdinalIgnoreCase))
                .OrderBy(path => path, StringComparer.Ordinal)
                .ToArray();
            if (added.Length > 0 || removed.Length > 0 || changed.Length > 0)
            {
                var details = new List<string>();
                if (added.Length > 0) details.Add("added: " + string.Join(", ", added));
                if (removed.Length > 0) details.Add("removed: " + string.Join(", ", removed));
                if (changed.Length > 0) details.Add("changed: " + string.Join(", ", changed));
                throw new InvalidOperationException("Asset dependencies changed since preview (" + string.Join("; ", details) + ").");
            }
        }

        private static string[] ResolveDependencyPaths(IEnumerable<UnityEngine.Object> roots)
        {
            var paths = new HashSet<string>(StringComparer.Ordinal);
            foreach (var root in roots ?? Array.Empty<UnityEngine.Object>())
            {
                if (root == null)
                    continue;
                var rootPath = NormalizePath(AssetDatabase.GetAssetPath(root));
                if (string.IsNullOrEmpty(rootPath))
                    throw new InvalidOperationException("An approved asset dependency root is not a persistent Unity asset.");
                paths.Add(rootPath);
                foreach (var dependency in AssetDatabase.GetDependencies(rootPath, true) ?? Array.Empty<string>())
                {
                    var path = NormalizePath(dependency);
                    if (!string.IsNullOrEmpty(path))
                        paths.Add(path);
                }
            }
            return paths.OrderBy(path => path, StringComparer.Ordinal).ToArray();
        }

        private static string NormalizePath(string path)
        {
            return (path ?? string.Empty).Replace("\\", "/").Trim();
        }
    }
}
