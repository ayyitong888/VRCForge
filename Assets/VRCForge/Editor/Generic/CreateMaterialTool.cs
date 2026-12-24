using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEngine;
using UnityEngine.Rendering;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    [VRCForgeCommand(
        toolId: "vrc_create_material",
        Access = VRCForgeCommandAccess.RequiresApproval,
        PreviewMode = VRCForgePreviewMode.Explicit,
        Summary = "when-to-use: through approval, preview or create one persistent Material asset using a named shader and declared color, numeric and texture properties. Missing parent folders are created on apply. when-NOT-to-use: do not overwrite an existing asset or edit scene renderer assignments. Negative example: do not create a material at a scene hierarchy path."
    )]
    public static class CreateMaterialTool
    {
        private const string ResultSchema = "vrcforge.create_material.v1";

        public sealed class Parameters
        {
            [VRCForgeInput("New material asset path under Assets/.", IsRequired = true)] public string materialPath { get; set; } = "";
            [VRCForgeInput("Exact shader name returned by Shader.Find.", IsRequired = true)] public string shaderName { get; set; } = "";
            [VRCForgeInput("Color or vector shader properties mapped to four RGBA numbers.", IsRequired = false)] public JObject colors { get; set; }
            [VRCForgeInput("Float, range or integer shader properties mapped to numbers.", IsRequired = false)] public JObject floats { get; set; }
            [VRCForgeInput("Texture shader properties mapped to existing project texture asset paths.", IsRequired = false)] public JObject textures { get; set; }
            [VRCForgeInput("Return a non-mutating creation preview.", IsRequired = false)] public bool? preview { get; set; } = false;
        }

        public static object HandleCommand(JObject args)
        {
            Material created = null;
            var mutationStarted = false;
            var recovery = new WriteAnimationCurveTool.AssetEditRecovery();
            try
            {
                var p = (args ?? new JObject()).ToObject<Parameters>() ?? new Parameters();
                var path = GeneratedAssetPaths.ValidateNewAssetPath(p.materialPath);
                if (!path.EndsWith(".mat", StringComparison.OrdinalIgnoreCase))
                    throw new InvalidOperationException("materialPath must end with .mat.");
                var shaderName = (p.shaderName ?? "").Trim();
                if (string.IsNullOrWhiteSpace(shaderName)) throw new InvalidOperationException("shaderName is required.");
                var shader = Shader.Find(shaderName);
                if (shader == null) throw new InvalidOperationException("Unity could not find shader '" + shaderName + "'.");
                if (AssetDatabase.LoadMainAssetAtPath(path) != null || SceneObjectCopyCore.AssetOrMetaExists(path))
                    throw new InvalidOperationException("The target material path already exists and will not be overwritten.");

                var colors = p.colors ?? new JObject();
                var floats = p.floats ?? new JObject();
                var textures = p.textures ?? new JObject();
                ValidateProperties(shader, colors, floats, textures);
                if (p.preview ?? false)
                {
                    return VRCForgeToolResult.Completed("Material creation preview completed without mutation.", new
                    {
                        schema = ResultSchema, ok = true, preview = true, materialPath = path,
                        shaderName = shader.name, beforeExists = false, wouldCreate = true,
                        colors, floats, textures
                    });
                }

                recovery.Capture(path);
                recovery.Begin();
                mutationStarted = true;
                AvatarPrimitiveCrudCore.EnsureAssetFolder(Path.GetDirectoryName(path).Replace("\\", "/"));
                created = new Material(shader) { name = Path.GetFileNameWithoutExtension(path) };
                ApplyProperties(created, colors, floats, textures);
                AssetDatabase.CreateAsset(created, path);
                Undo.RegisterCreatedObjectUndo(created, "VRCForge: Create Material");
                AssetDatabase.SaveAssetIfDirty(created);
                AssetDatabase.ImportAsset(path, ImportAssetOptions.ForceSynchronousImport);

                var readback = AssetDatabase.LoadAssetAtPath<Material>(path);
                if (readback == null || readback.shader == null || readback.shader.name != shader.name)
                    throw new InvalidOperationException("The created material or its shader could not be read back.");
                var readbackColors = new JObject();
                var readbackFloats = new JObject();
                var readbackTextures = new JObject();
                foreach (var property in colors.Properties()) readbackColors[property.Name] = ColorValue(readback.GetColor(property.Name));
                foreach (var property in floats.Properties()) readbackFloats[property.Name] = Number(readback, property.Name);
                foreach (var property in textures.Properties()) readbackTextures[property.Name] = AssetDatabase.GetAssetPath(readback.GetTexture(property.Name));
                if (!Matches(readback, colors, floats, textures))
                    throw new InvalidOperationException("One or more material properties did not match their requested values after import.");

                recovery.Complete();
                return VRCForgeToolResult.Completed("Material asset was created and its shader properties were read back.", new
                {
                    schema = ResultSchema, ok = true, executed = true, changed = true, verified = true,
                    materialPath = path, shaderName = readback.shader.name,
                    readbackColors, readbackFloats, readbackTextures
                });
            }
            catch (Exception exception)
            {
                return WriteAnimationCurveTool.EditFailure("material_creation_failed", exception, mutationStarted,
                    mutationStarted ? "unity_mutation" : "pre_mutation_validation", recovery);
            }
            finally
            {
                if (created != null && !EditorUtility.IsPersistent(created)) UnityEngine.Object.DestroyImmediate(created);
            }
        }

        private static void ValidateProperties(Shader shader, JObject colors, JObject floats, JObject textures)
        {
            var assigned = new HashSet<string>(StringComparer.Ordinal);
            foreach (var group in new[] { colors, floats, textures })
                foreach (var property in group.Properties())
                    if (!assigned.Add(property.Name)) throw new InvalidOperationException("A shader property may be assigned only once: " + property.Name);
            foreach (var property in colors.Properties())
            {
                var index = shader.FindPropertyIndex(property.Name);
                if (index < 0 || (shader.GetPropertyType(index) != ShaderPropertyType.Color && shader.GetPropertyType(index) != ShaderPropertyType.Vector))
                    throw new InvalidOperationException("The shader has no color or vector property named '" + property.Name + "'.");
                if (!(property.Value is JArray values) || values.Count != 4 || values.Any(v => v.Type != JTokenType.Float && v.Type != JTokenType.Integer))
                    throw new InvalidOperationException("Color property '" + property.Name + "' requires four numeric RGBA values.");
            }
            foreach (var property in floats.Properties())
            {
                var index = shader.FindPropertyIndex(property.Name);
                if (index < 0 || (shader.GetPropertyType(index) != ShaderPropertyType.Float
                    && shader.GetPropertyType(index) != ShaderPropertyType.Range && shader.GetPropertyType(index) != ShaderPropertyType.Int))
                    throw new InvalidOperationException("The shader has no numeric property named '" + property.Name + "'.");
                if (property.Value.Type != JTokenType.Float && property.Value.Type != JTokenType.Integer)
                    throw new InvalidOperationException("Numeric property '" + property.Name + "' requires a number.");
            }
            foreach (var property in textures.Properties())
            {
                var index = shader.FindPropertyIndex(property.Name);
                var texturePath = property.Value.Type == JTokenType.String ? property.Value.Value<string>() : "";
                if (index < 0 || shader.GetPropertyType(index) != ShaderPropertyType.Texture || string.IsNullOrWhiteSpace(texturePath)
                    || AssetDatabase.LoadAssetAtPath<Texture>(texturePath) == null)
                    throw new InvalidOperationException("Texture property '" + property.Name + "' requires an existing texture asset path.");
            }
        }

        private static void ApplyProperties(Material material, JObject colors, JObject floats, JObject textures)
        {
            foreach (var property in colors.Properties())
            {
                var values = (JArray)property.Value;
                var color = new Color(values[0].Value<float>(), values[1].Value<float>(), values[2].Value<float>(), values[3].Value<float>());
                if (material.shader.GetPropertyType(material.shader.FindPropertyIndex(property.Name)) == ShaderPropertyType.Vector)
                    material.SetVector(property.Name, color);
                else material.SetColor(property.Name, color);
            }
            foreach (var property in floats.Properties())
            {
                if (material.shader.GetPropertyType(material.shader.FindPropertyIndex(property.Name)) == ShaderPropertyType.Int)
                    material.SetInteger(property.Name, property.Value.Value<int>());
                else material.SetFloat(property.Name, property.Value.Value<float>());
            }
            foreach (var property in textures.Properties()) material.SetTexture(property.Name, AssetDatabase.LoadAssetAtPath<Texture>(property.Value.Value<string>()));
        }

        private static float Number(Material material, string name) =>
            material.shader.GetPropertyType(material.shader.FindPropertyIndex(name)) == ShaderPropertyType.Int
                ? material.GetInteger(name) : material.GetFloat(name);

        private static JArray ColorValue(Color value) => new JArray(value.r, value.g, value.b, value.a);

        private static bool Matches(Material material, JObject colors, JObject floats, JObject textures)
        {
            foreach (var property in colors.Properties())
            {
                var values = (JArray)property.Value;
                var actual = material.GetColor(property.Name);
                var expected = new Color(values[0].Value<float>(), values[1].Value<float>(), values[2].Value<float>(), values[3].Value<float>());
                if (!Near(actual.r, expected.r) || !Near(actual.g, expected.g) || !Near(actual.b, expected.b) || !Near(actual.a, expected.a)) return false;
            }
            foreach (var property in floats.Properties())
                if (!Near(Number(material, property.Name), property.Value.Value<float>())) return false;
            foreach (var property in textures.Properties())
                if (!string.Equals(AssetDatabase.GetAssetPath(material.GetTexture(property.Name)), property.Value.Value<string>(), StringComparison.Ordinal)) return false;
            return true;
        }

        private static bool Near(float actual, float expected) => Math.Abs(actual - expected) <= Math.Max(0.00001f, Math.Abs(expected) * 0.00001f);
    }
}
