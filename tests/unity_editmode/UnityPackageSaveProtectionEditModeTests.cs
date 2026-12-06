using System;
using System.Linq;
using System.Reflection;
using NUnit.Framework;
using UnityEditor;
using UnityEditor.SceneManagement;
using VRCForge.Editor;
using PackageInfo = UnityEditor.PackageManager.PackageInfo;
using PackageSource = UnityEditor.PackageManager.PackageSource;

namespace VRCForge.Tests.EditMode
{
    public sealed class UnityPackageSaveProtectionEditModeTests
    {
        [SetUp]
        public void SetUp()
        {
            EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
        }

        [TearDown]
        public void TearDown()
        {
            EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
        }

        private static string SaveProtectionReason(string path)
        {
            var method = typeof(NewSceneSaveAssets).GetMethod(
                "SaveProtectionReason", BindingFlags.NonPublic | BindingFlags.Static);
            Assert.NotNull(method, "SaveProtectionReason must stay reachable for the save guard contract");
            return (string)method.Invoke(null, new object[] { path, null });
        }

        [Test]
        public void PackageAssetWithUnresolvableSourceIsProtectedFromSave()
        {
            // Unity documents only Local and Embedded packages as mutable. A path
            // whose package cannot be resolved is not proven mutable.
            var reason = SaveProtectionReason("Packages/com.vrcforge.absent.fixture/Runtime/missing.asset");
            Assert.IsFalse(string.IsNullOrEmpty(reason),
                "An unresolvable Packages asset must be skipped, not attempted and failed as asset_save_unverified");
        }

        [Test]
        public void RegistryPackageAssetIsProtectedAndMutablePackageAssetIsNot()
        {
            var packages = PackageInfo.GetAllRegisteredPackages();
            var registry = packages.FirstOrDefault(package => package.source == PackageSource.Registry);
            if (registry != null)
            {
                var asset = FirstAssetIn(registry);
                if (asset != null)
                    Assert.IsFalse(string.IsNullOrEmpty(SaveProtectionReason(asset)),
                        $"Registry package asset '{asset}' is immutable and must be skipped");
            }

            var mutable = packages.FirstOrDefault(package =>
                (package.source == PackageSource.Embedded || package.source == PackageSource.Local)
                && !package.name.StartsWith("com.vrchat.", StringComparison.Ordinal));
            if (mutable == null)
                Assert.Ignore("No embedded or local package available to prove mutable packages still save.");
            var mutableAsset = FirstAssetIn(mutable);
            if (mutableAsset == null)
                Assert.Ignore($"Mutable package '{mutable.name}' contains no asset to save.");
            Assert.IsNull(SaveProtectionReason(mutableAsset),
                $"Mutable package asset '{mutableAsset}' must remain savable");
        }

        private static string FirstAssetIn(PackageInfo package)
        {
            var guid = AssetDatabase.FindAssets("", new[] { package.assetPath }).FirstOrDefault();
            return guid == null ? null : AssetDatabase.GUIDToAssetPath(guid);
        }
    }
}