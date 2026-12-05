using System;
using System.IO;
using System.Security.Cryptography;
using Newtonsoft.Json.Linq;
using NUnit.Framework;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;
using VRCForge.Core.MCP;
using VRCForge.Editor;

namespace VRCForge.Tests.EditMode
{
    public sealed class AssetRecoveryEvidenceEditModeTests
    {
        private string assetDirectory;
        private string projectRoot;

        [SetUp]
        public void SetUp()
        {
            var folder = "__VRCForgeAssetRecoveryEvidence_" + Guid.NewGuid().ToString("N");
            AssetDatabase.CreateFolder("Assets", folder);
            assetDirectory = "Assets/" + folder;
            projectRoot = Directory.GetParent(Application.dataPath).FullName;
        }

        [TearDown]
        public void TearDown()
        {
            AssetDatabase.DeleteAsset(assetDirectory);
        }

        [Test]
        public void RecoveryEvidenceReportsStableDiskIdentityAndOpenSceneDirtiness()
        {
            var assetPath = assetDirectory + "/working.unity";
            var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene);
            Assert.That(EditorSceneManager.SaveScene(scene, assetPath), Is.True);
            var guid = AssetDatabase.AssetPathToGUID(assetPath);

            var clean = ReadEvidence("guid", guid);
            AssertExactDiskReadback(clean, Path.Combine(projectRoot, assetPath), guid);
            Assert.That(clean.Value<bool>("dirty"), Is.False);
            AssertLightweightSceneState(assetPath, guid, dirty: false);

            EditorSceneManager.MarkSceneDirty(scene);
            try
            {
                var dirty = ReadEvidence("assetPath", assetPath);
                AssertExactDiskReadback(dirty, Path.Combine(projectRoot, assetPath), guid);
                Assert.That(dirty.Value<bool>("dirty"), Is.True);
                Assert.That(dirty.Value<string>("sha256"), Is.EqualTo(clean.Value<string>("sha256")));
                AssertLightweightSceneState(assetPath, guid, dirty: true);
                Assert.That(scene.isDirty, Is.True, "Recovery evidence must not save open scenes.");
            }
            finally
            {
                EditorSceneManager.NewScene(NewSceneSetup.EmptyScene);
            }
        }

        [Test]
        public void RecoveryEvidenceDetectsDirtyBuiltInPackageAssetWithoutSavingIt()
        {
            const string assetPath = "Packages/com.unity.ugui/Runtime/EventSystem/EventSystem.cs";
            var package = UnityEditor.PackageManager.PackageInfo.FindForAssetPath(assetPath);
            Assert.That(package.source, Is.EqualTo(UnityEditor.PackageManager.PackageSource.BuiltIn));
            var physicalPath = Path.Combine(package.resolvedPath, assetPath.Substring(package.assetPath.Length + 1));
            var script = AssetDatabase.LoadMainAssetAtPath(assetPath);
            Assert.That(script, Is.Not.Null);
            var wasDirty = EditorUtility.IsDirty(script);
            EditorUtility.SetDirty(script);

            try
            {
                var evidence = ReadEvidence("assetPath", assetPath);
                AssertExactDiskReadback(evidence, physicalPath, AssetDatabase.AssetPathToGUID(assetPath));
                Assert.That(evidence.Value<bool>("dirty"), Is.True);
                var result = NewSceneSaveAssets.Finish(new JObject(), "scene verified", new { changed = false });
                Assert.That(result.IsSuccessful, Is.True, result.Message);
                var receipt = JObject.FromObject(result.Payload);
                Assert.That(receipt["savedAssets"], Is.Empty);
                Assert.That(receipt["skippedProtectedAssets"].Values<string>("path"), Does.Contain(assetPath));
                Assert.That(EditorUtility.IsDirty(script), Is.True, "Recovery evidence must not save package assets.");
            }
            finally
            {
                if (!wasDirty) EditorUtility.ClearDirty(script);
            }
        }

        [Test]
        public void RecoveryEvidenceCannotVerifyMissingMetadata()
        {
            var assetPath = assetDirectory + "/record.txt";
            File.WriteAllText(Path.Combine(projectRoot, assetPath), "fixture");
            AssetDatabase.ImportAsset(assetPath, ImportAssetOptions.ForceSynchronousImport);
            var metadataPath = Path.Combine(projectRoot, assetPath + ".meta");
            var originalMetadata = File.ReadAllBytes(metadataPath);
            File.Delete(metadataPath);
            try
            {
                var evidence = ReadEvidence("assetPath", assetPath);
                Assert.That(evidence.Value<bool>("diskReadable"), Is.False);
                Assert.That(evidence.Value<bool>("diskMatchesUnity"), Is.False);
                Assert.That(evidence.Value<string>("sha256"), Is.Null.Or.Empty);
            }
            finally
            {
                File.WriteAllBytes(metadataPath, originalMetadata);
            }
        }

        [Test]
        public void MoveVerifiesTheSameGuidAfterUnityMetadataChangesDuringMove()
        {
            var source = assetDirectory + "/original.txt";
            var destination = assetDirectory + "/moved.txt";
            File.WriteAllText(Path.Combine(projectRoot, source), "fixture");
            AssetDatabase.ImportAsset(source, ImportAssetOptions.ForceSynchronousImport);
            var guid = AssetDatabase.AssetPathToGUID(source);

            MoveMetadataRewriteFixture.Source = source;
            try
            {
                var result = (VRCForgeToolResult)MoveAssetTool.HandleCommand(new JObject
                {
                    ["sourceAssetPath"] = source,
                    ["destinationAssetPath"] = destination,
                    ["expectedGuid"] = guid,
                    ["preview"] = false,
                });
                Assert.That(MoveMetadataRewriteFixture.Source, Is.Null, "The test must rewrite metadata during the move.");
                Assert.That(result.IsSuccessful, Is.True, result.Message);
                Assert.That(JObject.FromObject(result.Payload).Value<bool>("verified"), Is.True);
                Assert.That(AssetDatabase.AssetPathToGUID(destination), Is.EqualTo(guid));
                Assert.That(File.Exists(Path.Combine(projectRoot, source)), Is.False);
            }
            finally
            {
                MoveMetadataRewriteFixture.Source = null;
            }
        }

        private static void AssertLightweightSceneState(string path, string guid, bool dirty)
        {
            var result = (VRCForgeToolResult)GetAssetInfoTool.HandleCommand(new JObject { ["recoveryScenePath"] = path });
            Assert.That(result.IsSuccessful, Is.True, result.Message);
            var state = JObject.FromObject(result.Payload);
            Assert.That(state.Value<string>("path"), Is.EqualTo(path));
            Assert.That(state.Value<string>("guid"), Is.EqualTo(guid));
            Assert.That(state.Value<string>("diskGuid"), Is.EqualTo(guid));
            Assert.That(state.Value<bool>("loaded"), Is.True);
            Assert.That(state.Value<bool>("dirty"), Is.EqualTo(dirty));
            Assert.That(state.Value<bool>("diskReadable"), Is.True);
            Assert.That(state["sha256"], Is.Null);
            Assert.That(state["metaSha256"], Is.Null);
            Assert.That(state["dependencyHash"], Is.Null);
        }

        private static JObject ReadEvidence(string field, string value)
        {
            var result = (VRCForgeToolResult)GetAssetInfoTool.HandleCommand(
                new JObject { [field] = value, ["includeRecoveryEvidence"] = true });
            Assert.That(result.IsSuccessful, Is.True, result.Message);
            var details = JObject.FromObject(result.Payload)["recoveryEvidence"] as JObject;
            Assert.That(details, Is.Not.Null, "Recovery evidence must be returned when requested.");
            return details;
        }

        private static void AssertExactDiskReadback(JObject evidence, string physicalPath, string guid)
        {
            Assert.That(evidence.Value<bool>("diskReadable"), Is.True, evidence.Value<string>("error"));
            Assert.That(evidence.Value<bool>("diskMatchesUnity"), Is.True);
            Assert.That(evidence.Value<string>("diskGuid"), Is.EqualTo(guid));
            Assert.That(evidence.Value<long>("bytes"), Is.EqualTo(new FileInfo(physicalPath).Length));
            Assert.That(evidence.Value<string>("sha256"), Is.EqualTo(Hash(physicalPath)));
            Assert.That(evidence.Value<string>("metaSha256"), Is.EqualTo(Hash(physicalPath + ".meta")));
            Assert.That(evidence.Value<string>("fileIdentity"), Has.Length.EqualTo(64));
            Assert.That(evidence.Value<string>("metaIdentity"), Has.Length.EqualTo(64));
        }

        private static string Hash(string path)
        {
            using (var sha = SHA256.Create())
            using (var stream = File.OpenRead(path))
                return BitConverter.ToString(sha.ComputeHash(stream)).Replace("-", "").ToLowerInvariant();
        }
    }

    internal sealed class MoveMetadataRewriteFixture : AssetModificationProcessor
    {
        internal static string Source;

        private static AssetMoveResult OnWillMoveAsset(string source, string destination)
        {
            if (source == Source)
            {
                File.AppendAllText(Path.GetFullPath(source) + ".meta", "\n# benign metadata rewrite during move\n");
                Source = null;
            }
            return AssetMoveResult.DidNotMove;
        }
    }
}
