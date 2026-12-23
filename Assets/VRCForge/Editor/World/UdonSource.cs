using System;
using System.IO;
using System.Linq;
using System.Text;
using Microsoft.CodeAnalysis;
using Microsoft.CodeAnalysis.CSharp;
using Microsoft.CodeAnalysis.CSharp.Syntax;

namespace VRCForge.Editor
{
    internal static class UdonSource
    {
        internal static void Require(bool valid, string error)
        {
            if (!valid) throw new InvalidOperationException(error);
        }

        internal static void PathCheck(string path)
        {
            Require(path != null && path.StartsWith("Assets/", StringComparison.Ordinal)
                && path.EndsWith(".cs", StringComparison.Ordinal) && !path.Contains("\\")
                && path.Split('/').All(part => part.Length > 0 && part.TrimEnd('.', ' ') == part
                    && part.IndexOfAny(Path.GetInvalidFileNameChars()) < 0
                    && !part.Equals("Editor", StringComparison.OrdinalIgnoreCase)
                    && !part.Equals("VRCForge", StringComparison.OrdinalIgnoreCase)), "Expected a runtime Assets script path.");
            var folder = new DirectoryInfo(Path.GetDirectoryName(path));
            for (; folder != null && folder.FullName != Directory.GetCurrentDirectory(); folder = folder.Parent)
                Require(folder.Exists && !folder.Attributes.HasFlag(FileAttributes.ReparsePoint), "Use an existing local Assets folder.");
            Require(!File.Exists(path) || !File.GetAttributes(path).HasFlag(FileAttributes.ReparsePoint), "Linked scripts are unsupported.");
        }

        // Parse only. No user assembly is loaded or executed by this validator.
        internal static void Validate(string path, string source)
        {
            var root = CSharpSyntaxTree.ParseText(source).GetCompilationUnitRoot();
            Require(!root.ContainsDiagnostics && root.AttributeLists.Count == 0 && !root.DescendantTrivia().Any(t => t.IsDirective)
                && root.Externs.Count == 0 && root.Members.Count == 1, "One syntactically valid runtime class required.");
            var type = root.Members.Single() as ClassDeclarationSyntax;
            Require(type != null && type.Identifier.ValueText == Path.GetFileNameWithoutExtension(path)
                && type.BaseList?.Types.Count == 1 && type.BaseList.Types[0].Type.ToString() == "UdonSharpBehaviour"
                && type.Modifiers.All(m => m.IsKind(SyntaxKind.PublicKeyword) || m.IsKind(SyntaxKind.SealedKeyword))
                && type.TypeParameterList == null, "Expected a single matching UdonSharpBehaviour class.");
            string[] imports = { "UdonSharp", "UnityEngine", "UnityEngine.UI", "VRC.SDKBase", "VRC.Udon",
                "VRC.Udon.Common", "VRC.Udon.Common.Interfaces", "VRC.SDK3.Components", "TMPro" };
            Require(root.Usings.All(u => u.Alias == null && imports.Contains(u.Name.ToString()))
                && root.Usings.Any(u => u.Name.ToString() == "UdonSharp"), "Only runtime namespace imports are accepted.");
            string[] attrs = { "UdonBehaviourSyncMode", "UdonSynced", "SerializeField", "FieldChangeCallback" };
            Require(root.DescendantNodes().OfType<AttributeSyntax>().All(a => attrs.Contains(a.Name.ToString()))
                && !root.DescendantTokens().Any(t => new[] { "UnityEditor", "System", "unsafe", "extern", "dynamic",
                    "GetType", "GetTypeFromHandle", "DllImport", "typeof", "SendMessage", "Invoke", "StartCoroutine", "BroadcastMessage",
                    "SendMessageUpwards" }.Contains(t.ValueText)), "Unsupported editor or dynamic invocation.");
            foreach (var member in type.Members)
            {
                if (member is FieldDeclarationSyntax field)
                {
                    Require(!field.Modifiers.Any(SyntaxKind.StaticKeyword)
                        && field.Declaration.Variables.All(v => v.Initializer == null || v.Initializer.Value is LiteralExpressionSyntax),
                        "Only literal instance field initializers are allowed.");
                    continue;
                }
                var method = member as MethodDeclarationSyntax;
                Require(method != null && !method.Modifiers.Any(SyntaxKind.StaticKeyword)
                    && !method.Identifier.Text.Contains("\\")
                    && !new[] { "Reset", "OnValidate", "OnEnable", "OnDisable", "OnDestroy", "OnBeforeSerialize",
                        "OnAfterDeserialize", "OnDrawGizmos", "OnDrawGizmosSelected", "OnRenderObject", "OnGUI",
                        "OnTransformChildrenChanged", "OnTransformParentChanged", "OnDidApplyAnimationProperties",
                        "OnRectTransformDimensionsChange", "OnCanvasGroupChanged", "OnCanvasHierarchyChanged",
                        "OnBeforeTransformParentChanged", "OnApplicationQuit", "OnWillRenderObject", "OnBecameVisible", "OnBecameInvisible" }.Contains(method.Identifier.ValueText),
                    "Unsupported editor callback or member.");
            }
        }

        internal static string Write(string path, string source, string previous)
        {
            var temp = path + "." + Guid.NewGuid().ToString("N") + "~";
            var backup = temp + ".bak~";
            bool published = false;
            try
            {
                File.WriteAllText(temp, source, new UTF8Encoding(false));
                if (previous != null) Require(File.ReadAllText(path) == previous, "Source changed before publication.");
                if (previous == null) File.Move(temp, path);
                else File.Replace(temp, path, backup);
                published = true;
                var actual = File.ReadAllText(path);
                Require(actual == source, "Source readback differed.");
                return actual;
            }
            catch
            {
                if (published)
                {
                    if (previous == null) File.Delete(path);
                    else File.Replace(backup, path, null);
                }
                throw;
            }
            finally
            {
                if (File.Exists(temp)) File.Delete(temp);
                if (published && File.Exists(backup) && File.Exists(path) && File.ReadAllText(path) == source)
                    File.Delete(backup);
            }
        }
    }
}
