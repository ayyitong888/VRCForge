using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    // ------------------------------------------------------------------
    // Generic Unity Asset / Prefab layer (v0.5, third cut).
    //
    // These MCP tools sit on stable UnityEditor APIs
    // (AssetDatabase / PrefabUtility) and reuses ComponentCrudCore's
    // hierarchy/path helpers, so this stays reflection-friendly and never
    // hard-references Modular Avatar / VRChat SDK assemblies:
    //   vrc_find_assets       (read)
    //   vrc_get_asset_info    (read)
    //   vrc_move_asset        (write, file checkpoint)
    //   vrc_instantiate_prefab(write, Undo-registered)
    //   vrc_unpack_prefab     (write, Undo-registered)
    //
    // This is the bridge toward the "add an outfit to the avatar" workflow:
    // find the outfit prefab in the project, instantiate it into the scene
    // under the avatar (prefab link preserved), and optionally unpack it so
    // its contents become plain GameObjects ready for Modular Avatar merges.
    //
    // Prefab scene writes register a Unity Undo entry so the checkpoint timeline
    // (bound to Undo) can roll them back, and support a preview mode that
    // reports what *would* change without mutating, feeding the per-action
    // approval card. Payload keys deliberately avoid data/result/payload/value
    // so the gateway's auto-unwrap never swallows them.
    // ------------------------------------------------------------------

    internal static class AssetPrefabCore
    {
        internal static string NormalizeAssetPath(string value)
        {
            return (value ?? string.Empty).Replace("\\", "/").Trim();
        }

        // Resolve an asset path from either an explicit asset path or a GUID.
        // Throws InvalidOperationException with a helpful message when neither
        // is provided or the asset cannot be located.
        internal static string ResolveAssetPath(string assetPath, string guid)
        {
            var normalizedPath = NormalizeAssetPath(assetPath);
            if (!string.IsNullOrEmpty(normalizedPath))
            {
                return normalizedPath;
            }

            var normalizedGuid = (guid ?? string.Empty).Trim();
            if (!string.IsNullOrEmpty(normalizedGuid))
            {
                var fromGuid = AssetDatabase.GUIDToAssetPath(normalizedGuid);
                if (string.IsNullOrEmpty(fromGuid))
                {
                    throw new InvalidOperationException($"No asset found for GUID '{normalizedGuid}'.");
                }
                return fromGuid;
            }

            throw new InvalidOperationException("assetPath (or guid) is required.");
        }

        internal static string AssetDisplayName(string assetPath)
        {
            return Path.GetFileNameWithoutExtension(assetPath ?? string.Empty);
        }

        internal static bool IsWithinFolder(string path, string folder)
        {
            return !string.IsNullOrEmpty(path)
                && path.StartsWith(folder.TrimEnd('/') + "/", StringComparison.OrdinalIgnoreCase);
        }

        internal static string PackageAssetDiskPath(string path)
        {
            if (path.Split('/').Any(part => part.Length == 0 || part == "." || part == ".."))
                return null;
            var package = UnityEditor.PackageManager.PackageInfo.FindForAssetPath(path);
            if (package == null)
                return null;
            if (string.Equals(path, package.assetPath, StringComparison.OrdinalIgnoreCase))
                return package.resolvedPath;
            return IsWithinFolder(path, package.assetPath)
                ? Path.Combine(package.resolvedPath, path.Substring(package.assetPath.Length + 1)) : null;
        }

        internal static int CountHierarchyPath(string hierarchyPath, int sceneHandle)
        {
            var normalized = ComponentCrudCore.NormalizePath(hierarchyPath);
            return Resources.FindObjectsOfTypeAll<GameObject>().Count(go =>
                go != null
                && go.scene.IsValid()
                && go.scene.handle == sceneHandle
                && string.Equals(ComponentCrudCore.GetHierarchyPath(go.transform), normalized, StringComparison.Ordinal));
        }
    }

    [VRCForgeCommand(
        toolId: "vrc_move_asset",
        PreviewMode = VRCForgePreviewMode.Explicit,
        Summary = "When to use: validate, then move or rename one exact asset or folder within Assets while preserving its GUID and .meta. Writes require explicit user authorization and the exact approval quote through the App. When not to use: replacing an existing target, moving package assets, or moving a GameObject in a scene. Negative example: use the scene hierarchy tool to move a child object.",
        Access = VRCForgeCommandAccess.RequiresApproval)]
    public static class MoveAssetTool
    {
        public const string ToolName = "vrc_move_asset";

        public sealed class Parameters
        {
            [VRCForgeInput("Exact existing file or folder path below Assets/.", IsRequired = true)]
            public string sourceAssetPath { get; set; } = "";

            [VRCForgeInput("Exact unused destination path below Assets/. Its parent folder must already exist.", IsRequired = true)]
            public string destinationAssetPath { get; set; } = "";

            [VRCForgeInput("The source GUID returned by preview. Required when applying a move.", IsRequired = false)]
            public string expectedGuid { get; set; } = "";

            [VRCForgeInput("Exact project root bound by VRCForge during approval.", IsRequired = false)]
            public string expectedProjectPath { get; set; } = "";

            [VRCForgeInput("Validate without changing files by default.", IsRequired = false, DefaultLiteral = "true")]
            public bool? preview { get; set; } = true;
        }

        public static object HandleCommand(JObject @params)
        {
            var receipt = new JObject
            {
                ["schema"] = "vrcforge.asset_move.v1", ["mutationStarted"] = false, ["committed"] = false,
                ["commitState"] = "not_started", ["verified"] = false,
            };
            try
            {
                var p = (@params ?? new JObject()).ToObject<Parameters>() ?? new Parameters();
                if (!string.IsNullOrEmpty(p.expectedProjectPath)
                    && !string.Equals(Path.GetFullPath(p.expectedProjectPath).TrimEnd('\\', '/'),
                        Path.GetFullPath(Path.Combine(Application.dataPath, "..")).TrimEnd('\\', '/'), StringComparison.OrdinalIgnoreCase))
                    throw new InvalidOperationException("The asset move belongs to another Unity project.");
                var source = AssetPrefabCore.NormalizeAssetPath(p.sourceAssetPath).TrimEnd('/');
                var destination = AssetPrefabCore.NormalizeAssetPath(p.destinationAssetPath).TrimEnd('/');
                var preview = p.preview ?? true;
                var sourceDisk = ResolveMovePath(source);
                var destinationDisk = ResolveMovePath(destination);
                if (string.Equals(source, destination, StringComparison.OrdinalIgnoreCase)
                    || AssetPrefabCore.IsWithinFolder(destination, source))
                    throw new InvalidOperationException("Destination must differ from the source and cannot be inside it.");
                if (!AssetDatabase.IsValidFolder(Path.GetDirectoryName(destination)?.Replace('\\', '/')))
                    throw new InvalidOperationException("The destination parent must be an existing Unity asset folder.");
                var guid = AssetDatabase.AssetPathToGUID(source, AssetPathToGUIDOptions.OnlyExistingAssets);
                var isFolder = AssetDatabase.IsValidFolder(source);
                if (string.IsNullOrEmpty(guid) || !(isFolder ? Directory.Exists(sourceDisk) : File.Exists(sourceDisk))
                    || !SceneObjectCopyCore.SafeSiblingFileExists(source, ".meta"))
                    throw new InvalidOperationException("The source asset and its Unity metadata must exist.");
                if ((!preview || !string.IsNullOrEmpty(p.expectedGuid))
                    && !string.Equals(guid, p.expectedGuid, StringComparison.OrdinalIgnoreCase))
                    return VRCForgeToolResult.TargetChanged("The exact source GUID is missing or changed since the asset move preview.");
                if (Directory.Exists(destinationDisk) || SceneObjectCopyCore.AssetOrMetaExists(destination))
                    throw new InvalidOperationException("Destination asset or metadata already exists; overwrite is refused.");
                var error = AssetDatabase.ValidateMoveAsset(source, destination);
                if (!string.IsNullOrEmpty(error))
                    throw new InvalidOperationException(error);

                receipt["sourceAssetPath"] = source;
                receipt["destinationAssetPath"] = destination;
                receipt["guid"] = guid;
                receipt["isFolder"] = isFolder;
                receipt["preview"] = preview;
                if (preview)
                {
                    receipt["verified"] = true;
                    return VRCForgeToolResult.Completed("Unity validated the asset move without changing files.", receipt);
                }

                receipt["mutationStarted"] = true;
                receipt["commitState"] = "unknown";
                error = AssetDatabase.MoveAsset(source, destination);
                if (!string.IsNullOrEmpty(error))
                {
                    if (!Directory.Exists(destinationDisk) && !SceneObjectCopyCore.AssetOrMetaExists(destination)
                        && MatchesAsset(source, sourceDisk, guid, isFolder))
                    {
                        receipt["mutationStarted"] = false;
                        receipt["commitState"] = "not_started";
                    }
                    throw new InvalidOperationException(error);
                }

                receipt["committed"] = true;
                receipt["commitState"] = "committed";
                AssetDatabase.Refresh(ImportAssetOptions.ForceSynchronousImport);
                var sourceRemains = Directory.Exists(sourceDisk) || SceneObjectCopyCore.AssetOrMetaExists(source);
                var pathMatches = MatchesAsset(destination, destinationDisk, guid, isFolder);
                receipt["readback"] = new JObject { ["sourceExists"] = sourceRemains, ["destinationVerified"] = pathMatches };
                if (sourceRemains || !pathMatches)
                    throw new InvalidOperationException("The asset move readback did not confirm the destination path, GUID and metadata.");
                receipt["verified"] = true;
                receipt["verificationStatus"] = "verified";
                receipt["persistenceState"] = "persisted";
                return VRCForgeToolResult.Completed("Unity moved the asset and verified its path, GUID and metadata.", receipt);
            }
            catch (Exception ex)
            {
                receipt["checkpointRecoveryRequired"] = receipt.Value<bool>("mutationStarted");
                return VRCForgeToolResult.FailedWithException("asset_move_failed", "Asset move failed: " + ex.Message, ex, receipt);
            }
        }

        private static string ResolveMovePath(string path)
        {
            if (!path.StartsWith("Assets/", StringComparison.Ordinal) || path.EndsWith(".meta", StringComparison.OrdinalIgnoreCase)
                || path.Split('/').Any(part => part.Length == 0 || part == "." || part == ".."
                    || part.EndsWith(" ", StringComparison.Ordinal) || part.EndsWith(".", StringComparison.Ordinal)))
                throw new InvalidOperationException("Move paths must be exact asset paths below Assets/ without .meta or traversal segments.");
            return SceneObjectCopyCore.ToAbsoluteAssetPath(path);
        }

        private static bool MatchesAsset(string path, string diskPath, string guid, bool isFolder)
        {
            return (isFolder ? Directory.Exists(diskPath) : File.Exists(diskPath))
                && string.Equals(AssetDatabase.GUIDToAssetPath(guid), path, StringComparison.OrdinalIgnoreCase)
                && SceneObjectCopyCore.SafeSiblingFileExists(path, ".meta");
        }
    }

    [VRCForgeCommand(
        toolId: "vrc_find_assets",
        Summary = "When to use: find Unity assets by query or type under Assets or registered Packages. When not to use: reading individual asset contents or searching arbitrary host files. Negative example: use Get Asset Info to inspect a known prefab.",
        Access = VRCForgeCommandAccess.ReadOnly
    )]
    public static class FindAssetsTool
    {
        public const string ToolName = "vrc_find_assets";

        public class FindAssetsParameters
        {
            [VRCForgeInput("Unity search filter (e.g. 'outfit' or 'l:wardrobe'). Combined with 'typeName' when both are given.", IsRequired = false)]
            public string query { get; set; } = "";

            [VRCForgeInput("Restrict to an asset type by name (e.g. 'Prefab', 'Material', 'AnimationClip'); applied as a 't:' filter.", IsRequired = false)]
            public string typeName { get; set; } = "";

            [VRCForgeInput("Limit to Assets, a nested Assets folder, Packages, or a registered Packages/<name> folder. Empty searches the whole project.", IsRequired = false)]
            public string folder { get; set; } = "";

            [VRCForgeInput("Maximum number of results to return (default 50).", IsRequired = false)]
            public int? limit { get; set; } = 50;
        }

        public static object HandleCommand(JObject @params)
        {
            var p = (@params ?? new JObject()).ToObject<FindAssetsParameters>() ?? new FindAssetsParameters();
            try
            {
                var limit = p.limit ?? 50;
                if (limit <= 0)
                {
                    limit = 50;
                }

                var filterParts = new List<string>();
                if (!string.IsNullOrWhiteSpace(p.typeName))
                {
                    filterParts.Add("t:" + p.typeName.Trim());
                }
                if (!string.IsNullOrWhiteSpace(p.query))
                {
                    filterParts.Add(p.query.Trim());
                }
                var filter = string.Join(" ", filterParts);

                var folder = AssetPrefabCore.NormalizeAssetPath(p.folder).TrimEnd('/');
                var packages = string.Equals(folder, "Packages", StringComparison.OrdinalIgnoreCase);
                var packageSubfolder = AssetPrefabCore.IsWithinFolder(folder, "Packages");
                string[] searchFolders = null;
                if (packages)
                {
                    searchFolders = UnityEditor.PackageManager.PackageInfo.GetAllRegisteredPackages()
                        .Select(package => package.assetPath).Where(AssetDatabase.IsValidFolder).ToArray();
                }
                else if (!string.IsNullOrEmpty(folder))
                {
                    if (AssetDatabase.IsValidFolder(folder))
                        searchFolders = new[] { folder };
                    else if (!packageSubfolder || !Directory.Exists(AssetPrefabCore.PackageAssetDiskPath(folder)))
                    {
                        return VRCForgeToolResult.Failed($"Search folder not found: '{folder}'.");
                    }
                }

                // Unity's Packages root is virtual. If a registered package folder
                // lacks a folder GUID, query the database then scope by its logical path.
                var guids = searchFolders != null && searchFolders.Length > 0
                    ? AssetDatabase.FindAssets(filter, searchFolders)
                    : AssetDatabase.FindAssets(filter);
                var matches = guids.Distinct(StringComparer.OrdinalIgnoreCase);
                if ((packageSubfolder && searchFolders == null) || (packages && searchFolders.Length == 0))
                    matches = matches.Where(guid => AssetPrefabCore.IsWithinFolder(AssetDatabase.GUIDToAssetPath(guid), folder));
                var matchingGuids = matches.ToArray();

                var assets = new List<object>();
                foreach (var guid in matchingGuids)
                {
                    if (assets.Count >= limit)
                        break;
                    var path = AssetDatabase.GUIDToAssetPath(guid);
                    if (string.IsNullOrEmpty(path))
                        continue;
                    var type = AssetDatabase.GetMainAssetTypeAtPath(path);
                    var isFolder = AssetDatabase.IsValidFolder(path);
                    assets.Add(new
                    {
                        name = isFolder ? Path.GetFileName(path) : AssetPrefabCore.AssetDisplayName(path),
                        assetPath = path,
                        guid,
                        isFolder,
                        assetType = type != null ? type.FullName : null
                    });
                }

                var payload = new
                {
                    filter,
                    folder = string.IsNullOrEmpty(folder) ? null : folder,
                    totalFound = matchingGuids.Length,
                    count = assets.Count,
                    truncated = assets.Count < matchingGuids.Length,
                    assets
                };
                return VRCForgeToolResult.Completed(
                    $"Found {matchingGuids.Length} asset(s) for filter '{filter}' (returning {assets.Count}).",
                    payload);
            }
            catch (Exception ex)
            {
                return VRCForgeToolResult.FailedWithException($"Find assets failed: {ex.Message}", ex);
            }
        }
    }

    [VRCForgeCommand(
        toolId: "vrc_get_asset_info",
        Summary = "When to use: describe an exact project asset or folder by path or GUID. When not to use: discovering unknown paths or editing assets. Negative example: use Find Assets to search by an approximate name.",
        Access = VRCForgeCommandAccess.ReadOnly
    )]
    public static class GetAssetInfoTool
    {
        public const string ToolName = "vrc_get_asset_info";

        public class GetAssetInfoParameters
        {
            [VRCForgeInput("Project-relative asset path (e.g. 'Assets/Outfits/Dress.prefab').", IsRequired = false)]
            public string assetPath { get; set; } = "";

            [VRCForgeInput("Asset GUID (used when assetPath is omitted).", IsRequired = false)]
            public string guid { get; set; } = "";

            [VRCForgeInput("Include a bounded page of loaded asset objects and their exact copy-layout digest inputs (read-only).", IsRequired = false)]
            public bool includeObjects { get; set; } = false;

            [VRCForgeInput("Character offset for a large inspection response. Follow nextRequest to read the remaining JSON.", IsRequired = false)]
            public int materialSlotOffset { get; set; }

            [VRCForgeInput("Zero-based object page offset.", IsRequired = false)]
            public int objectOffset { get; set; } = 0;

            [VRCForgeInput("Object page size, 1..128; default 64.", IsRequired = false)]
            public int objectLimit { get; set; } = 64;

            [VRCForgeInput("When-to-use: inspect prefab asset descendant renderer shared-material slots without instantiation. When-NOT-to-use: scene objects or non-prefab assets.", IsRequired = false)]
            public bool includeRendererMaterials { get; set; } = false;

            [VRCForgeInput("Zero-based renderer page offset.", IsRequired = false)]
            public int rendererOffset { get; set; } = 0;

            [VRCForgeInput("Renderer page size, 1..128; default 64.", IsRequired = false)]
            public int rendererLimit { get; set; } = 64;

            [VRCForgeInput("If true and the target .unity scene or .prefab is currently open in the Unity Editor, return live in-memory hierarchy/component inspection.", IsRequired = false)]
            public bool includeLiveInspection { get; set; } = false;

            [VRCForgeInput("Read the same asset and metadata securely from disk and report whether Unity has unsaved edits (read-only).", IsRequired = false)]
            public bool includeRecoveryEvidence { get; set; } = false;

            [VRCForgeInput("Exact saved scene path for lightweight recovery observation of identity, loaded/dirty state and disk readability without content digests.", IsRequired = false)]
            public string recoveryScenePath { get; set; } = "";

            [VRCForgeInput("Exact signed decimal Unity local file ID of a persistent imported TextAsset child.", IsRequired = false)]
            public string localFileId { get; set; } = "";

            [VRCForgeInput("Optional bounded ordinal literal search over the exact imported TextAsset child identified by localFileId.", IsRequired = false)]
            public GetAssetInfoParameters.ImportedTextSearchParameters importedTextSearch { get; set; }

            public class ImportedTextSearchParameters
            {
                public string literal { get; set; } = "";
                public int matchOffset { get; set; }
                public int maxMatches { get; set; } = 8;
                public int contextCharacters { get; set; } = 128;
            }
        }

        public static object HandleCommand(JObject @params)
        {
            try
            {
                var request = @params ?? new JObject();
                if (request["recoveryScenePath"] != null)
                    return ReadRecoverySceneState(request.Value<string>("recoveryScenePath"));
                if ((request["includeObjects"] != null && request["includeObjects"].Type != JTokenType.Boolean)
                    || (request["includeRendererMaterials"] != null && request["includeRendererMaterials"].Type != JTokenType.Boolean)
                    || (request["includeLiveInspection"] != null && request["includeLiveInspection"].Type != JTokenType.Boolean)
                    || (request["includeRecoveryEvidence"] != null && request["includeRecoveryEvidence"].Type != JTokenType.Boolean)
                    || (request["rendererOffset"] != null && request["rendererOffset"].Type != JTokenType.Integer)
                    || (request["rendererLimit"] != null && request["rendererLimit"].Type != JTokenType.Integer)
                    || (request["objectOffset"] != null && request["objectOffset"].Type != JTokenType.Integer)
                    || (request["objectLimit"] != null && request["objectLimit"].Type != JTokenType.Integer))
                    throw new InvalidOperationException("Listing include flags must be boolean; page offsets and limits must be integers.");
                if (request["localFileId"] != null && request["localFileId"].Type != JTokenType.String)
                    throw new InvalidOperationException("localFileId must be a decimal string.");
                var importedSearchToken = request["importedTextSearch"];
                if (importedSearchToken != null && importedSearchToken.Type != JTokenType.Object)
                    throw new InvalidOperationException("importedTextSearch must be an object.");
                if (importedSearchToken != null)
                {
                    var searchObject = (JObject)importedSearchToken;
                    var allowedSearchFields = new[] { "literal", "maxMatches", "contextCharacters", "matchOffset" };
                    if (searchObject.Properties().Any(item => !allowedSearchFields.Contains(item.Name, StringComparer.Ordinal)))
                        throw new InvalidOperationException("importedTextSearch received an unknown field.");
                    if (searchObject["literal"] != null && searchObject["literal"].Type != JTokenType.String)
                        throw new InvalidOperationException("importedTextSearch.literal must be a string.");
                    if (searchObject["maxMatches"] != null && searchObject["maxMatches"].Type != JTokenType.Integer)
                        throw new InvalidOperationException("importedTextSearch.maxMatches must be an integer.");
                    if (searchObject["contextCharacters"] != null && searchObject["contextCharacters"].Type != JTokenType.Integer)
                        throw new InvalidOperationException("importedTextSearch.contextCharacters must be an integer.");
                }
                var p = request.ToObject<GetAssetInfoParameters>() ?? new GetAssetInfoParameters();
                if (p.objectOffset < 0 || p.objectLimit < 1 || p.objectLimit > 128)
                    throw new InvalidOperationException("Object page requires a nonnegative offset and limit 1..128.");
                if (p.rendererOffset < 0 || p.rendererLimit < 1 || p.rendererLimit > 128)
                    throw new InvalidOperationException("Renderer page requires a nonnegative offset and limit 1..128.");
                var path = AssetPrefabCore.ResolveAssetPath(p.assetPath, p.guid).TrimEnd('/');
                if (AssetDatabase.IsValidFolder(path))
                {
                    return ReadFolder(path, p.objectOffset, p.objectLimit);
                }
                var asset = AssetDatabase.LoadMainAssetAtPath(path);
                if (asset == null)
                {
                    return VRCForgeToolResult.Failed($"No asset found at '{path}'.");
                }
                var type = AssetDatabase.GetMainAssetTypeAtPath(path);
                var resolvedGuid = AssetDatabase.AssetPathToGUID(path);
                var dependencyHash = AssetDatabase.GetAssetDependencyHash(path).ToString();
                var importer = AssetImporter.GetAtPath(path);
                string monoScriptClass = null;
                string monoScriptAssembly = null;
                JObject monoScriptCompilation = null;
                var monoScript = asset as MonoScript;
                if (monoScript != null)
                {
                    var loadedClass = monoScript.GetClass();
                    if (loadedClass != null)
                    {
                        monoScriptClass = loadedClass.FullName;
                        monoScriptAssembly = loadedClass.Assembly.GetName().Name;
                    }
                    monoScriptCompilation = ReadScriptCompilation(path);
                }

                var prefabAssetType = PrefabUtility.GetPrefabAssetType(asset);
                var isPrefab = prefabAssetType != PrefabAssetType.NotAPrefab && asset is GameObject;
                var assetDependencyHashes = isPrefab ? AssetDependencyVersions.Capture(asset) : null;
                TryBuildOpenEditorState(
                    path,
                    p.includeLiveInspection,
                    out var isOpenInEditor,
                    out var isOpenDirtyInEditor,
                    out var openPrefabRoot,
                    out var liveInspection);
                string prefabRootName = null;
                int prefabChildCount = 0;
                int prefabComponentCount = 0;
                if (isPrefab)
                {
                    var root = openPrefabRoot != null ? openPrefabRoot : (GameObject)asset;
                    prefabRootName = root.name;
                    prefabChildCount = root.transform.childCount;
                    prefabComponentCount = root.GetComponents<Component>().Count(c => c != null);
                }

                var payload = new
                {
                    assetPath = path,
                    guid = resolvedGuid,
                    dependencyHash,
                    name = asset.name,
                    assetType = type != null ? type.FullName : null,
                    importerType = importer != null ? importer.GetType().FullName : null,
                    defaultImporterType = AssetDatabase.GetDefaultImporter(path)?.FullName,
                    overrideImporterType = AssetDatabase.GetImporterOverride(path)?.FullName,
                    monoScriptClass,
                    monoScriptAssembly,
                    monoScriptCompilation,
                    isPrefab,
                    prefabAssetType = prefabAssetType.ToString(),
                    prefabRootName,
                    prefabChildCount,
                    prefabComponentCount,
                    assetDependencyHashes,
                    isOpenInEditor,
                    isOpenDirtyInEditor
                };
                if (p.importedTextSearch != null && string.IsNullOrWhiteSpace(p.localFileId))
                    throw new InvalidOperationException("importedTextSearch requires an exact localFileId.");
                if (p.importedTextSearch == null && !string.IsNullOrWhiteSpace(p.localFileId))
                    throw new InvalidOperationException("localFileId requires importedTextSearch.");
                if (p.includeObjects || p.includeRendererMaterials || p.includeRecoveryEvidence
                    || p.importedTextSearch != null || (p.includeLiveInspection && liveInspection != null))
                {
                    var expanded = JObject.FromObject(payload);
                    if (p.includeRecoveryEvidence)
                        expanded["recoveryEvidence"] = ReadRecoveryEvidence(path, asset, importer, isOpenDirtyInEditor);
                    if (p.includeLiveInspection && liveInspection != null)
                        expanded["liveInspection"] = liveInspection;
                    if (p.includeObjects)
                        expanded["objectListing"] = ReadObjectListing(path, p.objectOffset, p.objectLimit);
                    if (p.includeRendererMaterials)
                    {
                        if (!isPrefab) throw new InvalidOperationException("Renderer material inspection requires a prefab GameObject asset.");
                        var rendererRoot = openPrefabRoot != null ? openPrefabRoot : (GameObject)asset;
                        expanded["rendererMaterialListing"] = ReadRendererMaterialListing(rendererRoot, p.rendererOffset, p.rendererLimit, p.materialSlotOffset);
                    }
                    if (p.importedTextSearch != null)
                        expanded["importedTextSearch"] = ReadImportedTextSearch(path, resolvedGuid, p.localFileId, p.importedTextSearch);
                    var next = (JObject)request.DeepClone();
                    var objects = expanded["objectListing"];
                    var renderers = expanded["rendererMaterialListing"];
                    var matches = expanded["importedTextSearch"];
                    if (objects != null)
                        next["objectOffset"] = p.objectOffset + objects.Value<int>("count");
                    if (renderers != null)
                    {
                        next["rendererOffset"] = renderers["nextOffset"]?.Type == JTokenType.Integer
                            ? renderers.Value<int>("nextOffset") : p.rendererOffset + renderers.Value<int>("count");
                        next["materialSlotOffset"] = renderers.Value<int>("nextSlotOffset");
                    }
                    if (matches != null)
                        next["importedTextSearch"]["matchOffset"] = p.importedTextSearch.matchOffset + matches.Value<int>("returnedMatches");
                    if (new[] { objects, renderers, matches }.Any(page => page?.Value<bool>("truncated") == true))
                    {
                        expanded["truncated"] = expanded["hasMore"] = true;
                        expanded["nextRequest"] = new JObject { ["tool"] = "vrcforge_get_asset_info", ["arguments"] = next };
                    }
                    return VRCForgeToolResult.Completed(
                        isOpenInEditor && liveInspection != null
                            ? "Read live in-memory state from the open Unity Editor without parsing stale disk files."
                            : p.includeRecoveryEvidence
                                ? "Read current disk and Unity asset evidence without saving."
                                : "Read a bounded asset object page without importing or saving.",
                        expanded);
                }
                return VRCForgeToolResult.Completed(
                    $"Asset '{asset.name}' ({(type != null ? type.Name : "unknown")}) at '{path}'.",
                    payload);
            }
            catch (Exception ex)
            {
                return VRCForgeToolResult.FailedWithException($"Get asset info failed: {ex.Message}", ex);
            }
        }

        private static object ReadFolder(string path, int offset, int limit)
        {
            var guid = AssetDatabase.AssetPathToGUID(path);
            var assetPrefix = path + "/";
            var children = AssetDatabase.GetAllAssetPaths()
                .Where(child => child.StartsWith(assetPrefix, StringComparison.OrdinalIgnoreCase)
                    && child.IndexOf('/', assetPrefix.Length) < 0)
                .OrderBy(child => child, StringComparer.OrdinalIgnoreCase)
                .ToArray();
            var page = children.Skip(offset).Take(limit).Select(child => new
            {
                name = Path.GetFileName(child),
                assetPath = child,
                guid = AssetDatabase.AssetPathToGUID(child),
                isFolder = AssetDatabase.IsValidFolder(child),
                assetType = AssetDatabase.GetMainAssetTypeAtPath(child)?.FullName,
            }).ToArray();
            var diskPath = AssetPrefabCore.IsWithinFolder(path, "Assets")
                ? SceneObjectCopyCore.ToAbsoluteAssetPath(path)
                : path.Split('/').Length > 2 ? AssetPrefabCore.PackageAssetDiskPath(path) : null;
            var nextOffset = Math.Min(offset + page.Length, children.Length);
            return VRCForgeToolResult.Completed($"Folder '{path}' contains {children.Length} direct Unity asset(s).", new
            {
                assetPath = path,
                name = Path.GetFileName(path),
                guid,
                isFolder = true,
                meta = new { assetPath = path + ".meta", exists = diskPath != null && File.Exists(diskPath + ".meta") },
                childCount = children.Length,
                children = page,
                childOffset = offset,
                childrenTruncated = nextOffset < children.Length,
                nextChildOffset = nextOffset < children.Length ? (int?)nextOffset : null,
            });
        }

        private static VRCForgeToolResult ReadRecoverySceneState(string requestedPath)
        {
            var path = SceneObjectCopyCore.NormalizeSceneAssetPath(requestedPath, "recovery scene");
            var scene = UnityEngine.SceneManagement.SceneManager.GetSceneByPath(path);
            var loaded = scene.IsValid() && scene.isLoaded;
            var state = new JObject
            {
                ["path"] = path,
                ["guid"] = AssetDatabase.AssetPathToGUID(path, AssetPathToGUIDOptions.OnlyExistingAssets),
                ["loaded"] = loaded,
                ["diskReadable"] = false,
            };
            if (loaded) state["dirty"] = scene.isDirty;
            try
            {
                state["diskGuid"] = SceneObjectCopyCore.ReadRecoverySceneDiskGuid(path);
                state["diskReadable"] = true;
            }
            catch (Exception ex) when (ex is FileNotFoundException || ex is DirectoryNotFoundException)
            {
                state["diskMissing"] = true;
            }
            catch (Exception ex) when (ex is SceneObjectCopyException || ex is IOException || ex is UnauthorizedAccessException)
            {
                state["diskError"] = "The scene or its metadata could not be read.";
            }
            return VRCForgeToolResult.Completed("Read the recorded scene state without making changes.", state);
        }

        private static JObject ReadRecoveryEvidence(string path, UnityEngine.Object mainAsset, AssetImporter importer, bool openDirty)
        {
            var dirty = openDirty
                || (importer != null && EditorUtility.IsDirty(importer))
                // Unity exposes scene objects through the loaded Scene, not the asset subobject reader.
                || (mainAsset is SceneAsset
                    ? EditorUtility.IsDirty(mainAsset)
                    : AssetDatabase.LoadAllAssetsAtPath(path).Any(asset => asset != null && EditorUtility.IsDirty(asset)));
            var result = new JObject { ["dirty"] = dirty, ["diskReadable"] = false, ["diskMatchesUnity"] = false };
            try
            {
                var evidence = SceneObjectCopyCore.ReadStableAssetEvidence(path, "recovery asset", forRecoveryReadback: true);
                result["diskReadable"] = result["diskMatchesUnity"] = true;
                result["diskGuid"] = evidence.Guid;
                result["bytes"] = (long)evidence.File.Length;
                result["sha256"] = evidence.File.Digest;
                result["metaSha256"] = evidence.Meta.Digest;
                result["fileIdentity"] = evidence.File.Identity;
                result["metaIdentity"] = evidence.Meta.Identity;
            }
            catch (Exception ex) when (ex is SceneObjectCopyException || ex is IOException
                || ex is UnauthorizedAccessException || ex is ArgumentException)
            {
                result["error"] = ex is SceneObjectCopyException ? ex.Message : "The recovery target or its metadata could not be read.";
            }
            return result;
        }

        private static void TryBuildOpenEditorState(
            string assetPath,
            bool includeLiveInspection,
            out bool isOpenInEditor,
            out bool isOpenDirtyInEditor,
            out GameObject openPrefabRoot,
            out JObject liveInspection)
        {
            isOpenInEditor = false;
            isOpenDirtyInEditor = false;
            openPrefabRoot = null;
            liveInspection = null;
            var normalized = AssetPrefabCore.NormalizeAssetPath(assetPath);
            if (normalized.EndsWith(".unity", StringComparison.OrdinalIgnoreCase))
            {
                for (var index = 0; index < UnityEngine.SceneManagement.SceneManager.sceneCount; index++)
                {
                    var scene = UnityEngine.SceneManagement.SceneManager.GetSceneAt(index);
                    if (!scene.IsValid() || !scene.isLoaded) continue;
                    var scenePath = AssetPrefabCore.NormalizeAssetPath(scene.path);
                    if (!string.Equals(scenePath, normalized, StringComparison.OrdinalIgnoreCase)) continue;
                    isOpenInEditor = true;
                    isOpenDirtyInEditor = scene.isDirty;
                    if (includeLiveInspection)
                        liveInspection = BuildLiveMemoryInspection(normalized, scene.GetRootGameObjects(), scene.isDirty);
                    return;
                }
                return;
            }
            if (normalized.EndsWith(".prefab", StringComparison.OrdinalIgnoreCase))
            {
                var stage = PrefabStageUtility.GetCurrentPrefabStage();
                if (stage != null && stage.prefabContentsRoot != null
                    && string.Equals(AssetPrefabCore.NormalizeAssetPath(stage.assetPath), normalized, StringComparison.OrdinalIgnoreCase))
                {
                    isOpenInEditor = true;
                    isOpenDirtyInEditor = stage.scene.isDirty;
                    openPrefabRoot = stage.prefabContentsRoot;
                    if (includeLiveInspection)
                        liveInspection = BuildLiveMemoryInspection(normalized, new[] { openPrefabRoot }, stage.scene.isDirty);
                }
            }
        }

        private static JObject BuildLiveMemoryInspection(string assetPath, GameObject[] roots, bool sceneDirty)
        {
            var gameObjectCount = 0;
            var componentCount = 0;
            var rootNames = new JArray();
            var findings = new JArray();
            var pending = new Stack<Transform>();
            if (roots != null)
            {
                foreach (var root in roots)
                {
                    if (root == null) continue;
                    if (rootNames.Count < 128) rootNames.Add(root.name);
                    pending.Push(root.transform);
                }
            }
            while (pending.Count > 0)
            {
                var current = pending.Pop();
                if (current == null) continue;
                gameObjectCount++;
                var components = current.GetComponents<Component>();
                foreach (var component in components)
                {
                    if (component == null)
                    {
                        if (findings.Count < 128)
                        {
                            findings.Add(new JObject
                            {
                                ["severity"] = "error",
                                ["code"] = "missing_script_reference",
                                ["gameObjectPath"] = ComponentCrudCore.GetHierarchyPath(current),
                            });
                        }
                    }
                    else
                    {
                        componentCount++;
                    }
                }
                for (var childIndex = current.childCount - 1; childIndex >= 0; childIndex--)
                {
                    pending.Push(current.GetChild(childIndex));
                }
            }
            var status = findings.Count > 0 ? "errors_found" : "no_findings_in_checked_scope";
            return new JObject
            {
                ["assetPath"] = assetPath,
                ["source"] = "unity_live_memory",
                ["isOpenInEditor"] = true,
                ["sceneDirty"] = sceneDirty,
                ["gameObjectCount"] = gameObjectCount,
                ["componentCount"] = componentCount,
                ["objectCount"] = gameObjectCount + componentCount,
                ["rootNames"] = rootNames,
                ["findings"] = findings,
                ["status"] = status,
                ["unityLoadVerified"] = true,
                ["mutationStarted"] = false,
            };
        }

        private static JObject ReadScriptCompilation(string path)
        {
            var name = UnityEditor.Compilation.CompilationPipeline.GetAssemblyNameFromScriptPath(path);
            var assemblyName = name != null && name.EndsWith(".dll", StringComparison.OrdinalIgnoreCase)
                ? name.Substring(0, name.Length - 4) : name;
            var assemblies = string.IsNullOrEmpty(name) ? null
                : UnityEditor.Compilation.CompilationPipeline.GetAssemblies(UnityEditor.Compilation.AssembliesType.Editor);
            var matches = assemblies == null ? null : assemblies.Where(item => item != null
                && string.Equals(item.name, assemblyName, StringComparison.Ordinal)).ToArray();
            var assembly = matches != null && matches.Length == 1 ? matches[0] : null;
            var defines = assembly?.defines;
            if (defines != null && (defines.Length > 2048 || defines.Any(value => value == null || value.Length > 1024)))
                throw new InvalidOperationException("Script compilation defines exceed the diagnostic bound.");
            var loadedAssemblies = string.IsNullOrEmpty(assemblyName) ? new System.Reflection.Assembly[0]
                : AppDomain.CurrentDomain.GetAssemblies().Where(item =>
                    string.Equals(item.GetName().Name, assemblyName, StringComparison.Ordinal)).ToArray();
            JArray fileNameTypeMatches = null;
            string loadedTypeInspectionError = null;
            if (loadedAssemblies.Length == 1)
            {
                try
                {
                    var fileName = System.IO.Path.GetFileNameWithoutExtension(path);
                    var types = loadedAssemblies[0].GetTypes();
                    if (types.Length > 32768)
                        throw new InvalidOperationException("Loaded assembly type count exceeds the diagnostic bound.");
                    fileNameTypeMatches = new JArray(types.Where(item =>
                        string.Equals(item.Name, fileName, StringComparison.Ordinal)).Select(item => new JObject
                    {
                        ["fullName"] = item.FullName,
                        ["baseType"] = item.BaseType?.FullName,
                        ["isAssetImporter"] = typeof(AssetImporter).IsAssignableFrom(item),
                    }));
                }
                catch (Exception ex)
                {
                    // A failed type enumeration must remain unknown, not an empty successful match.
                    loadedTypeInspectionError = ex.GetType().FullName;
                }
            }
            var result = new JObject
            {
                ["source"] = "Unity CompilationPipeline Editor assembly metadata; not a loaded-class assertion",
                ["assemblyName"] = name == null ? JValue.CreateNull() : new JValue(name),
                ["assemblyFound"] = assembly != null,
                ["isCompiling"] = EditorApplication.isCompiling,
                ["defines"] = defines == null ? JValue.CreateNull() : (JToken)new JArray(defines),
                ["definesComplete"] = defines != null,
                ["loadedAssemblyCount"] = loadedAssemblies.Length,
                ["fileNameTypeMatches"] = fileNameTypeMatches == null ? JValue.CreateNull() : (JToken)fileNameTypeMatches,
                ["loadedTypesComplete"] = fileNameTypeMatches != null,
                ["loadedTypeInspectionError"] = loadedTypeInspectionError,
                ["loadedTypeMatchScope"] = "Exact file-name type candidates in the uniquely named loaded assembly; not MonoScript binding or importer registration proof",
            };
            if (System.Text.Encoding.UTF8.GetByteCount(result.ToString(Newtonsoft.Json.Formatting.None)) > 64 * 1024)
                throw new InvalidOperationException("Script compilation diagnostic response exceeds 64 KiB.");
            return result;
        }

        private static JObject ReadImportedTextSearch(
            string path, string assetGuid, string localFileId, GetAssetInfoParameters.ImportedTextSearchParameters search)
        {
            long requestedId;
            var digitsStart = localFileId != null && localFileId.StartsWith("-", StringComparison.Ordinal) ? 1 : 0;
            if (string.IsNullOrEmpty(localFileId) || digitsStart == localFileId.Length
                || localFileId.Skip(digitsStart).Any(value => value < '0' || value > '9')
                || !long.TryParse(localFileId, System.Globalization.NumberStyles.AllowLeadingSign, System.Globalization.CultureInfo.InvariantCulture, out requestedId))
                throw new InvalidOperationException("localFileId must be a signed decimal string in the Int64 range.");
            if (search == null || string.IsNullOrEmpty(search.literal) || search.literal.Length > 512
                || search.maxMatches < 1 || search.maxMatches > 32
                || search.contextCharacters < 0 || search.contextCharacters > 2048)
                throw new InvalidOperationException("importedTextSearch requires literal 1..512, maxMatches 1..32, contextCharacters 0..2048.");
            var matches = AssetDatabase.LoadAllAssetsAtPath(path)
                .Where(item => item != null)
                .Where(item => {
                    string guid; long id;
                    return AssetDatabase.TryGetGUIDAndLocalFileIdentifier(item, out guid, out id)
                        && string.Equals(guid, assetGuid, StringComparison.OrdinalIgnoreCase) && id == requestedId;
                }).ToArray();
            if (matches.Length != 1)
                throw new InvalidOperationException(matches.Length == 0
                    ? "No uniquely identified imported child matched localFileId."
                    : "localFileId matched multiple loaded objects.");
            var textAsset = matches[0] as TextAsset;
            if (textAsset == null)
                throw new InvalidOperationException("The exact localFileId is not an imported TextAsset.");
            if (!EditorUtility.IsPersistent(matches[0]))
                throw new InvalidOperationException("The exact localFileId is not a persistent imported TextAsset.");
            if (AssetDatabase.IsMainAsset(matches[0]) || !string.Equals(AssetDatabase.GetAssetPath(matches[0]), path, StringComparison.Ordinal))
                throw new InvalidOperationException("The exact localFileId is not a child TextAsset at the requested asset path.");
            var text = textAsset.text ?? string.Empty;
            var textByteCount = System.Text.Encoding.UTF8.GetByteCount(text);
            var textBytes = System.Text.Encoding.UTF8.GetBytes(text);
            var literal = search.literal;
            var rows = new JArray();
            var totalMatches = 0;
            var start = 0;
            while (start <= text.Length - literal.Length)
            {
                var index = text.IndexOf(literal, start, StringComparison.Ordinal);
                if (index < 0) break;
                totalMatches++;
                if (totalMatches > search.matchOffset && rows.Count < search.maxMatches)
                {
                    var contextStart = Math.Max(0, index - search.contextCharacters);
                    var contextEnd = Math.Min(text.Length, index + literal.Length + search.contextCharacters);
                    rows.Add(new JObject
                    {
                        ["matchStartCharacter"] = index,
                        ["matchEndCharacter"] = index + literal.Length,
                        ["contextStartCharacter"] = contextStart,
                        ["contextEndCharacter"] = contextEnd,
                        ["context"] = text.Substring(contextStart, contextEnd - contextStart),
                    });
                }
                start = index + Math.Max(1, literal.Length);
            }
            using (var sha = System.Security.Cryptography.SHA256.Create())
            {
                var digest = string.Concat(sha.ComputeHash(textBytes)
                    .Select(value => value.ToString("x2", System.Globalization.CultureInfo.InvariantCulture)));
                var result = new JObject
                {
                    ["schema"] = "vrcforge.imported_text_search.v1",
                    ["assetPath"] = path,
                    ["assetGuid"] = assetGuid,
                    ["localFileId"] = localFileId,
                    ["textKind"] = "Unity imported TextAsset.text UTF-8; not source-file or GPU evidence",
                    ["importedTextSha256"] = digest,
                    ["textLengthCharacters"] = text.Length,
                    ["textLengthUtf8Bytes"] = textByteCount,
                    ["offsetUnit"] = "UTF-16 code units",
                    ["literal"] = literal,
                    ["totalMatches"] = totalMatches,
                    ["returnedMatches"] = rows.Count,
                    ["truncated"] = totalMatches - search.matchOffset > rows.Count,
                    ["contextCharacters"] = search.contextCharacters,
                    ["matches"] = rows,
                };
                return result;
            }
        }

        internal static JObject ReadRendererMaterialListing(GameObject root, int offset, int limit, int slotOffset = 0)
        {
            // Read the persistent prefab itself: no instantiated materials or scene objects.
            var renderers = root.GetComponentsInChildren<Renderer>(true);
            var rows = new JArray();
            int nextRenderer = offset, nextSlot = 0, slotsLeft = 256;
            foreach (var renderer in renderers.Skip(offset).Take(limit))
            {
                var names = new Stack<string>();
                var indices = new Stack<string>();
                for (var current = renderer.transform; current != root.transform; current = current.parent)
                {
                    if (current == null) throw new InvalidOperationException("Renderer is outside the inspected prefab root.");
                    names.Push(current.name);
                    indices.Push(current.GetSiblingIndex().ToString(System.Globalization.CultureInfo.InvariantCulture));
                }
                var materialSlots = new JArray();
                var materials = renderer.sharedMaterials;
                var firstSlot = rows.Count == 0 ? slotOffset : 0;
                int endSlot = firstSlot + Math.Min(slotsLeft, Math.Max(0, materials.Length - firstSlot));
                for (var slot = firstSlot; slot < endSlot; slot++)
                {
                    var material = materials[slot];
                    materialSlots.Add(new JObject
                    {
                        ["slotIndex"] = slot,
                        ["material"] = ReadAssetReference(material),
                        ["shader"] = ReadAssetReference(material != null ? material.shader : null),
                    });
                }
                var mesh = renderer is SkinnedMeshRenderer skinned ? skinned.sharedMesh
                    : renderer is MeshRenderer && renderer.TryGetComponent<MeshFilter>(out var filter) ? filter.sharedMesh : null;
                rows.Add(new JObject
                {
                    ["relativePath"] = string.Join("/", names),
                    // Index paths distinguish repeated sibling names and names containing '/'.
                    ["siblingIndexPath"] = string.Join("/", indices),
                    ["rendererComponentType"] = renderer.GetType().FullName,
                    ["rendererComponentIndex"] = Array.IndexOf(renderer.GetComponents<Renderer>()
                        .Where(item => item.GetType() == renderer.GetType()).ToArray(), renderer),
                    ["renderer"] = ReadAssetReference(renderer),
                    ["mesh"] = ReadAssetReference(mesh),
                    ["materialSlotCount"] = materials.Length,
                    ["materials"] = materialSlots,
                });
                slotsLeft -= materialSlots.Count;
                if (endSlot < materials.Length) { nextSlot = endSlot; break; }
                nextRenderer++;
                if (slotsLeft == 0) break;
            }
            var hasMore = nextRenderer < renderers.Length;
            return new JObject
            {
                ["scope"] = "prefab_asset_descendants_including_inactive",
                ["pathRoot"] = root.name, ["rootRelativePath"] = "",
                ["componentIndexScope"] = "same_renderer_type_on_same_gameobject",
                ["offset"] = offset, ["count"] = rows.Count, ["total"] = renderers.Length,
                ["nextSlotOffset"] = nextSlot,
                ["nextOffset"] = hasMore ? new JValue(nextRenderer) : JValue.CreateNull(),
                ["truncated"] = hasMore, ["renderers"] = rows,
            };
        }

        private static JToken ReadAssetReference(UnityEngine.Object item)
        {
            if (item == null) return JValue.CreateNull();
            string guid;
            long localId;
            var identified = AssetDatabase.TryGetGUIDAndLocalFileIdentifier(item, out guid, out localId);
            return new JObject
            {
                ["name"] = item.name, ["assetPath"] = AssetDatabase.GetAssetPath(item),
                ["guid"] = identified ? guid : null,
                ["localFileId"] = identified ? localId.ToString(System.Globalization.CultureInfo.InvariantCulture) : null,
            };
        }

        internal static JObject ReadObjectListing(string path, int offset, int limit)
        {
            var loaded = AssetDatabase.LoadAllAssetsAtPath(path);
            if (loaded == null)
                throw new InvalidOperationException("Asset object enumeration unavailable.");
            // Do not filter transient objects or deduplicate: those are the evidence being inspected.
            var entries = loaded.Where(item => item != null).Select(item => new
            {
                Item = item,
                IncludedInCopyLayout = DuplicateProjectAssetTool.IsCopyLayoutObject(item),
                Entry = string.Join("\n", new[]
                {
                    item.GetType().AssemblyQualifiedName ?? item.GetType().FullName ?? item.GetType().Name,
                    AssetDatabase.IsMainAsset(item) ? "<main>" : (item.name ?? string.Empty),
                    ((int)item.hideFlags).ToString(System.Globalization.CultureInfo.InvariantCulture),
                }),
            }).OrderBy(row => row.Entry, StringComparer.Ordinal).ThenBy(row => row.Item.GetInstanceID()).ToArray();
            if (entries.Length == 0) throw new InvalidOperationException("The Unity authoring asset has no loadable objects.");
            var objects = new JArray();
            foreach (var row in entries.Skip(offset).Take(limit))
            {
                var item = row.Item;
                string guid;
                long localId;
                var identified = AssetDatabase.TryGetGUIDAndLocalFileIdentifier(item, out guid, out localId);
                objects.Add(new JObject
                {
                    ["type"] = item.GetType().AssemblyQualifiedName ?? item.GetType().FullName ?? item.GetType().Name,
                    ["name"] = item.name, ["isMain"] = AssetDatabase.IsMainAsset(item),
                    ["hideFlags"] = (int)item.hideFlags, ["persistent"] = EditorUtility.IsPersistent(item),
                    ["assetPath"] = AssetDatabase.GetAssetPath(item), ["guid"] = identified ? guid : null,
                    // Unity local IDs are 64-bit. A decimal string preserves them through JSON/JavaScript clients.
                    ["localFileId"] = identified ? localId.ToString(System.Globalization.CultureInfo.InvariantCulture) : null,
                    ["instanceId"] = item.GetInstanceID(), ["layoutEntry"] = row.Entry,
                    ["includedInCopyLayout"] = row.IncludedInCopyLayout,
                    ["exclusionReason"] = row.IncludedInCopyLayout ? null : "unity_import_diagnostic",
                });
            }
            var hasMore = offset + objects.Count < entries.Length;
            return new JObject
            {
                ["offset"] = offset, ["count"] = objects.Count, ["total"] = entries.Length,
                ["nextOffset"] = hasMore ? new JValue(offset + objects.Count) : JValue.CreateNull(),
                ["truncated"] = hasMore, ["objects"] = objects,
                ["objectLayoutScope"] = "authoring_objects_excluding_unity_import_logs",
            };
        }
    }

    [VRCForgeCommand(
        toolId: "vrc_instantiate_prefab",
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "Instantiate a prefab asset into the active scene, optionally under a parent, keeping the prefab link (Undo-registered). Supports preview mode."
    )]
    public static class InstantiatePrefabTool
    {
        public const string ToolName = "vrc_instantiate_prefab";

        public class InstantiatePrefabParameters
        {
            [VRCForgeInput("Project-relative path to the prefab asset (e.g. 'Assets/Outfits/Dress.prefab').", IsRequired = false)]
            public string assetPath { get; set; } = "";

            [VRCForgeInput("Prefab asset GUID (used when assetPath is omitted).", IsRequired = false)]
            public string guid { get; set; } = "";

            [VRCForgeInput("Full hierarchy path or unique name of the parent GameObject. Empty instantiates at the active scene root.", IsRequired = false)]
            public string parentPath { get; set; } = "";

            [VRCForgeInput("Optional name override for the new instance.", IsRequired = false)]
            public string name { get; set; } = "";

            [VRCForgeInput("Keep the instance's world position/rotation/scale when parenting (default true).", IsRequired = false)]
            public bool? worldPositionStays { get; set; } = true;

            [VRCForgeInput("Optional exact prefab GUID expected by the approved plan; mismatch fails closed.", IsRequired = false)]
            public string expectedPrefabGuid { get; set; } = "";

            [VRCForgeInput("Optional exact active/parent scene path expected for the new instance.", IsRequired = false)]
            public string expectedScenePath { get; set; } = "";

            [VRCForgeInput("Optional exact parent GlobalObjectId expected by the approved plan.", IsRequired = false)]
            public string expectedParentGlobalObjectId { get; set; } = "";

            [VRCForgeInput("Optional exact hierarchy path expected for the new instance; it must be absent before mutation.", IsRequired = false)]
            public string expectedResultPath { get; set; } = "";

            [VRCForgeInput("If true, only report what would happen without mutating the scene (default false).", IsRequired = false)]
            public bool? preview { get; set; } = false;
        }

        public static object HandleCommand(JObject @params)
        {
            var p = (@params ?? new JObject()).ToObject<InstantiatePrefabParameters>() ?? new InstantiatePrefabParameters();
            var mutationStarted = false;
            var mutatedPath = "";
            var mutatedGlobalObjectId = "";
            SavedSceneSnapshot beforeScene = null;
            var undoGroup = -1;
            var mutationSceneHandle = -1;
            TransformPreservationSnapshot transformSnapshot = null;
            TransformPreservationSnapshot.Report transformPreservation = null;
            try
            {
                var path = AssetPrefabCore.ResolveAssetPath(p.assetPath, p.guid);
                var asset = AssetDatabase.LoadMainAssetAtPath(path);
                if (asset == null)
                {
                    return PreflightFailure($"No asset found at '{path}'.");
                }
                if (!(asset is GameObject) || PrefabUtility.GetPrefabAssetType(asset) == PrefabAssetType.NotAPrefab)
                {
                    return PreflightFailure($"Asset at '{path}' is not a prefab (type '{asset.GetType().Name}').");
                }
                var prefabGuid = AssetDatabase.AssetPathToGUID(path);
                if (!string.IsNullOrWhiteSpace(p.expectedPrefabGuid)
                    && !string.Equals(prefabGuid, p.expectedPrefabGuid.Trim(), StringComparison.OrdinalIgnoreCase))
                {
                    return PreflightFailure("Prefab GUID drifted from the approved expectation.");
                }
                GameObject parent = null;
                var parentPath = ComponentCrudCore.NormalizePath(p.parentPath);
                if (!string.IsNullOrEmpty(parentPath))
                {
                    parent = ComponentCrudCore.ResolveGameObject(parentPath);
                }
                var resolvedParentPath = parent != null ? ComponentCrudCore.GetHierarchyPath(parent.transform) : null;
                var scene = parent != null ? parent.scene : UnityEngine.SceneManagement.SceneManager.GetActiveScene();
                mutationSceneHandle = scene.handle;
                var scenePath = scene.path;
                if (!string.IsNullOrWhiteSpace(p.expectedScenePath) && !string.Equals(scenePath, p.expectedScenePath.Trim(), StringComparison.Ordinal))
                {
                    return PreflightFailure("Target scene drifted from the approved expectation.");
                }
                var parentGlobalObjectId = parent != null ? GlobalObjectId.GetGlobalObjectIdSlow(parent).ToString() : "";
                if (!string.IsNullOrWhiteSpace(p.expectedParentGlobalObjectId)
                    && !string.Equals(parentGlobalObjectId, p.expectedParentGlobalObjectId.Trim(), StringComparison.Ordinal))
                {
                    return PreflightFailure("Prefab parent GlobalObjectId drifted from the approved expectation.");
                }
                var instanceName = string.IsNullOrWhiteSpace(p.name) ? asset.name : p.name.Trim();
                if (instanceName.Contains("/"))
                {
                    return PreflightFailure("Prefab instance name cannot contain '/'.");
                }
                var expectedResultPath = string.IsNullOrEmpty(resolvedParentPath)
                    ? instanceName
                    : resolvedParentPath + "/" + instanceName;
                if (!string.IsNullOrWhiteSpace(p.expectedResultPath)
                    && !string.Equals(expectedResultPath, ComponentCrudCore.NormalizePath(p.expectedResultPath), StringComparison.Ordinal))
                {
                    return PreflightFailure("Prefab result path differs from the approved expectation.");
                }
                if (AssetPrefabCore.CountHierarchyPath(expectedResultPath, scene.handle) != 0)
                {
                    return PreflightFailure($"Prefab result path '{expectedResultPath}' already exists; refusing to create an ambiguous duplicate.");
                }
                var before = new
                {
                    gameObjectPath = expectedResultPath,
                    exists = false,
                    scenePath
                };
                var worldPositionStays = p.worldPositionStays ?? true;

                if (p.preview ?? false)
                {
                    var previewPayload = new
                    {
                        action = "instantiate_prefab",
                        preview = true,
                        assetPath = path,
                        prefabGuid,
                        scenePath,
                        name = instanceName,
                        parentPath = resolvedParentPath,
                        parentGlobalObjectId,
                        expectedResultPath,
                        mutationStarted = false,
                        committed = false,
                        commitState = "not_started",
                        persistenceState = "not_applicable",
                        readbackState = "not_required"
                    };
                    return VRCForgeToolResult.Completed(
                        parent != null
                            ? $"Preview: would instantiate '{path}' as '{instanceName}' under '{resolvedParentPath}'."
                            : $"Preview: would instantiate '{path}' as '{instanceName}' at the active scene root.",
                        previewPayload);
                }

                beforeScene = SceneObjectCopyCore.ResolveLoadedSceneSnapshot(scene, "prefab target scene");
                transformSnapshot = TransformPreservationSnapshot.Capture(
                    TransformPreservationSnapshot.FindHumanoidOwner(parent != null ? parent.transform : null));
                Undo.IncrementCurrentGroup();
                undoGroup = Undo.GetCurrentGroup();
                Undo.SetCurrentGroupName("VRCForge: Instantiate Prefab");
                var instance = PrefabUtility.InstantiatePrefab(asset, scene) as GameObject;
                if (instance == null)
                {
                    return VRCForgeToolResult.Failed($"Unity refused to instantiate the prefab at '{path}'.");
                }
                mutationStarted = true;
                Undo.RegisterCreatedObjectUndo(instance, $"Instantiate {instanceName}");
                if (parent != null)
                {
                    Undo.SetTransformParent(
                        instance.transform,
                        parent.transform,
                        worldPositionStays,
                        $"Parent {instanceName}");
                }
                if (!string.IsNullOrWhiteSpace(p.name))
                {
                    instance.name = instanceName;
                    PrefabUtility.RecordPrefabInstancePropertyModifications(instance);
                }
                EditorUtility.SetDirty(instance);
                transformPreservation = transformSnapshot.Restore(
                    $"Preserve avatar transforms during instantiate {instanceName}");
                if (transformPreservation.restoredCount > 0)
                {
                    EditorSceneManager.MarkSceneDirty(scene);
                }

                var goPath = ComponentCrudCore.GetHierarchyPath(instance.transform);
                mutatedPath = goPath;
                if (!string.Equals(goPath, expectedResultPath, StringComparison.Ordinal)
                    || AssetPrefabCore.CountHierarchyPath(goPath, scene.handle) != 1)
                {
                    return CommittedFailure("Instantiated prefab hierarchy readback did not match the approved target.", mutatedPath, mutatedGlobalObjectId, beforeScene, undoGroup, scene.handle, expectedResultPath);
                }
                var globalObjectId = GlobalObjectId.GetGlobalObjectIdSlow(instance).ToString();
                mutatedGlobalObjectId = globalObjectId;
                var readbackPrefabPath = PrefabUtility.GetPrefabAssetPathOfNearestInstanceRoot(instance);
                var readbackPrefabGuid = string.IsNullOrEmpty(readbackPrefabPath) ? "" : AssetDatabase.AssetPathToGUID(readbackPrefabPath);
                if (!string.Equals(readbackPrefabGuid, prefabGuid, StringComparison.OrdinalIgnoreCase))
                {
                    return CommittedFailure("Instantiated prefab identity readback did not match the approved asset.", mutatedPath, mutatedGlobalObjectId, beforeScene, undoGroup, scene.handle, expectedResultPath);
                }
                var readbackInstance = ComponentCrudCore.ResolveGameObject(goPath);
                var readbackGlobalObjectId = GlobalObjectId.GetGlobalObjectIdSlow(readbackInstance).ToString();
                var finalPrefabPath = PrefabUtility.GetPrefabAssetPathOfNearestInstanceRoot(readbackInstance);
                var finalPrefabGuid = string.IsNullOrEmpty(finalPrefabPath) ? "" : AssetDatabase.AssetPathToGUID(finalPrefabPath);
                var after = new
                {
                    gameObjectPath = ComponentCrudCore.GetHierarchyPath(readbackInstance.transform),
                    exists = true,
                    name = readbackInstance.name,
                    globalObjectId = readbackGlobalObjectId,
                    prefabPath = finalPrefabPath,
                    prefabGuid = finalPrefabGuid,
                    activeSelf = readbackInstance.activeSelf
                };
                var afterScene = ComponentCrudCore.MarkSceneDirtyAndResolve(beforeScene);
                var persistedInstance = SceneObjectCopyCore.ResolveUniqueGameObject(
                    afterScene.Scene, goPath, "instantiated prefab in-memory readback");
                var persistedGlobalObjectId = GlobalObjectId.GetGlobalObjectIdSlow(persistedInstance).ToString();
                var persistedPrefabPath = PrefabUtility.GetPrefabAssetPathOfNearestInstanceRoot(persistedInstance);
                var persistedPrefabGuid = string.IsNullOrEmpty(persistedPrefabPath)
                    ? ""
                    : AssetDatabase.AssetPathToGUID(persistedPrefabPath);
                if (!string.Equals(persistedGlobalObjectId, readbackGlobalObjectId, StringComparison.Ordinal)
                    || !string.Equals(persistedPrefabGuid, prefabGuid, StringComparison.OrdinalIgnoreCase)
                    || !string.Equals(ComponentCrudCore.GetHierarchyPath(persistedInstance.transform), goPath, StringComparison.Ordinal))
                {
                    return CommittedFailure("Instantiated prefab in-memory readback did not match the committed target.", mutatedPath, mutatedGlobalObjectId, beforeScene, undoGroup, scene.handle, expectedResultPath);
                }
                Undo.CollapseUndoOperations(undoGroup);
                var journalEntryId = SceneMutationJournal.RecordCreatedGameObject(
                    ToolName,
                    "Instantiate Prefab",
                    afterScene.Scene,
                    persistedInstance);
                var continuationOwner = VRCForgeMcpCoreServer.AddOutfitInvocationOwner;
                if (!string.IsNullOrEmpty(continuationOwner))
                {
                    Undo.FlushUndoRecordObjects();
                    SceneMutationJournal.BindPrefabContinuation(journalEntryId, continuationOwner, persistedInstance);
                }
                var payload = new
                {
                    schema = "vrcforge.instantiate_prefab_receipt.v1",
                    action = "instantiate_prefab",
                    preview = false,
                    assetPath = path,
                    gameObjectPath = goPath,
                    name = readbackInstance.name,
                    parentPath = resolvedParentPath,
                    instanceId = readbackInstance.GetInstanceID(),
                    prefabGuid,
                    scenePath,
                    sceneMutationJournalId = journalEntryId,
                    coreInstanceId = SceneMutationJournal.EffectiveInstanceId,
                    parentGlobalObjectId,
                    globalObjectId = readbackGlobalObjectId,
                    before,
                    after,
                    readback = new { persisted = false, inMemory = true, data = after },
                    transformPreservation = new
                    {
                        ownerPath = transformPreservation.ownerPath,
                        snapshotCount = transformPreservation.snapshotCount,
                        driftedCount = transformPreservation.driftedCount,
                        restoredCount = transformPreservation.restoredCount,
                        skippedCount = transformPreservation.skippedCount,
                        preserved = transformPreservation.preserved,
                    },
                    sceneSaved = false,
                    saved = false,
                    sceneDirty = afterScene.Scene.isDirty,
                    inMemoryReadback = true,
                    persistedReadback = false,
                    readbackVerified = true,
                    verified = true,
                    changed = true,
                    verification = new { state = "passed", checks = new[] { "in_memory_readback", "prefab_identity" } },
                    mutationStarted = true,
                    committed = true,
                    commitState = "committed",
                    persistenceState = "in_memory",
                    readbackState = "verified",
                    pending = false,
                    sceneSaveNotice = SceneObjectCopyCore.SceneNotSavedNotice,
                    note = SceneObjectCopyCore.SceneNotSavedNotice
                };
                return VRCForgeToolResult.Completed($"Instantiated '{path}' as '{goPath}'（{SceneObjectCopyCore.SceneNotSavedNotice}）.", payload);
            }
            catch (Exception ex)
            {
                if (mutationStarted && transformPreservation == null && transformSnapshot != null)
                {
                    try
                    {
                        transformPreservation = transformSnapshot.Restore(
                            "Preserve avatar transforms after failed prefab instantiate");
                    }
                    catch
                    {
                        // Scoped Undo cleanup below remains the authoritative failure path.
                    }
                }
                if (mutationStarted)
                {
                    return CommittedFailure($"Instantiate prefab failed after mutation: {ex.Message}", mutatedPath, mutatedGlobalObjectId, beforeScene, undoGroup, mutationSceneHandle, string.IsNullOrEmpty(mutatedPath) ? "" : mutatedPath);
                }
                return VRCForgeToolResult.FailedWithException($"Instantiate prefab failed: {ex.Message}", ex);
            }
        }

        private static VRCForgeToolResult PreflightFailure(string message)
        {
            var result = VRCForgeToolResult.RejectedBeforeMutation(
                "instantiate_prefab_preflight_rejected",
                message,
                "unity_core_tool",
                "preflight",
                retryable: true);
            var facts = result.Payload as JObject;
            facts["recoveryRequired"] = false;
            facts["safeToRetry"] = true;
            return result;
        }

        private static VRCForgeToolResult CommittedFailure(
            string message,
            string gameObjectPath,
            string globalObjectId,
            SavedSceneSnapshot beforeScene,
            int undoGroup,
            int sceneHandle,
            string expectedAbsentPath)
        {
            var restored = false;
            var cleanupDetail = "Scoped Undo cleanup was not available.";
            try
            {
                if (beforeScene != null && undoGroup >= 0)
                {
                    Undo.FlushUndoRecordObjects();
                    Undo.RevertAllDownToGroup(undoGroup);
                    var restoredScene = SceneObjectCopyCore.ResolveLoadedSceneSnapshot(beforeScene.Scene, "prefab mutation cleanup");
                    restored = restoredScene.Guid == beforeScene.Guid
                        && restoredScene.Handle == beforeScene.Handle
                        && AssetPrefabCore.CountHierarchyPath(expectedAbsentPath ?? string.Empty, sceneHandle) == 0;
                    cleanupDetail = restored ? "The scoped pre-state was restored and verified." : "The restored scene or target residue did not match the pre-state.";
                }
            }
            catch (Exception cleanupException)
            {
                cleanupDetail = cleanupException.Message;
            }
            return VRCForgeToolResult.Failed(message, new
            {
                ok = false,
                mutationStarted = true,
                mutationApplied = true,
                committed = restored ? (bool?)false : null,
                commitState = restored ? "rolled_back" : "unknown",
                checkpointRecoveryRequired = !restored,
                restored,
                cleanupVerified = restored,
                cleanupDetail,
                gameObjectPath = gameObjectPath ?? "",
                globalObjectId = globalObjectId ?? ""
            });
        }
    }

    [VRCForgeCommand(
        toolId: "vrc_unpack_prefab",
        PreviewMode = VRCForgePreviewMode.Explicit,
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "Unpack a prefab instance in the scene so its contents become plain GameObjects (Undo-registered). Supports preview mode."
    )]
    public static class UnpackPrefabTool
    {
        public const string ToolName = "vrc_unpack_prefab";

        public class UnpackPrefabParameters
        {
            [VRCForgeInput("Full hierarchy path or unique name of the prefab instance root to unpack.", IsRequired = true)]
            public string gameObjectPath { get; set; } = "";

            [VRCForgeInput("Optional exact GlobalObjectId expected for the prefab instance root.", IsRequired = false)]
            public string expectedGlobalObjectId { get; set; } = "";

            [VRCForgeInput("Optional exact prefab asset GUID expected before unpacking.", IsRequired = false)]
            public string expectedPrefabGuid { get; set; } = "";

            [VRCForgeInput("Exact recursive dependency path-to-hash map returned by the authoritative preview.", IsRequired = false)]
            public JObject expectedAssetDependencyHashes { get; set; }

            [VRCForgeInput("In-memory scene revision returned by the approved preview.", IsRequired = false)]
            public long? expectedSceneRevision { get; set; }

            [VRCForgeInput("Scene observer epoch returned by the approved preview.", IsRequired = false)]
            public string expectedSceneRevisionEpoch { get; set; } = "";

            [VRCForgeInput("Open-scene lifetime returned by the approved preview.", IsRequired = false)]
            public string expectedSceneLifetime { get; set; } = "";

            [VRCForgeInput("Optional exact scene path expected before unpacking.", IsRequired = false)]
            public string expectedScenePath { get; set; } = "";

            [VRCForgeInput("GlobalObjectId returned by the preceding write.", IsRequired = false)]
            public string targetGlobalObjectId { get; set; } = "";

            [VRCForgeInput("Unpack mode: 'outermost' (default, only this prefab layer) or 'completely' (all nested prefabs).", IsRequired = false)]
            public string mode { get; set; } = "outermost";

            [VRCForgeInput("If true, only report what would happen without mutating the scene (default false).", IsRequired = false)]
            public bool? preview { get; set; } = false;
        }

        public static object HandleCommand(JObject @params)
        {
            var p = (@params ?? new JObject()).ToObject<UnpackPrefabParameters>() ?? new UnpackPrefabParameters();
            var mutationStarted = false;
            var undoGroup = -1;
            SavedSceneSnapshot beforeScene = null;
            var mutatedPath = "";
            var mutatedGlobalObjectId = "";
            try
            {
                var go = ComponentCrudCore.ResolveGameObject(p.gameObjectPath);
                var goPath = ComponentCrudCore.GetHierarchyPath(go.transform);
                mutatedPath = goPath;
                var globalObjectId = GlobalObjectId.GetGlobalObjectIdSlow(go).ToString();
                mutatedGlobalObjectId = globalObjectId;
                if (!string.IsNullOrWhiteSpace(p.expectedGlobalObjectId) && !string.Equals(globalObjectId, p.expectedGlobalObjectId.Trim(), StringComparison.Ordinal))
                    return VRCForgeToolResult.Failed("Prefab instance GlobalObjectId drifted from the approved expectation.");
                var prefabPath = PrefabUtility.GetPrefabAssetPathOfNearestInstanceRoot(go);
                var prefabGuid = string.IsNullOrEmpty(prefabPath) ? "" : AssetDatabase.AssetPathToGUID(prefabPath);
                if (!string.IsNullOrWhiteSpace(p.expectedPrefabGuid) && !string.Equals(prefabGuid, p.expectedPrefabGuid.Trim(), StringComparison.OrdinalIgnoreCase))
                    return VRCForgeToolResult.Failed("Prefab asset GUID drifted from the approved expectation.");
                UnityEngine.Object prefabAsset = string.IsNullOrEmpty(prefabPath)
                    ? null
                    : AssetDatabase.LoadMainAssetAtPath(prefabPath);
                if (!string.IsNullOrEmpty(prefabPath) && prefabAsset == null)
                    return VRCForgeToolResult.Failed("The prefab asset could not be loaded for dependency verification.");
                var scenePath = go.scene.path;
                if (!string.IsNullOrWhiteSpace(p.expectedScenePath)
                    && !string.Equals(scenePath, p.expectedScenePath.Trim(), StringComparison.Ordinal))
                    return VRCForgeToolResult.Failed("Prefab instance scene drifted from the approved expectation.");

                if (!PrefabUtility.IsOutermostPrefabInstanceRoot(go))
                {
                    return VRCForgeToolResult.Failed(
                        $"'{goPath}' is not the outermost root of a prefab instance; nothing to unpack.");
                }

                var completely = string.Equals(
                    (p.mode ?? string.Empty).Trim(),
                    "completely",
                    StringComparison.OrdinalIgnoreCase);
                var unpackMode = completely ? PrefabUnpackMode.Completely : PrefabUnpackMode.OutermostRoot;
                var modeLabel = completely ? "completely" : "outermost";

                if (p.preview ?? false)
                {
                    Undo.FlushUndoRecordObjects();
                    var revision = SceneRevisionTracker.Capture(go.scene);
                    var previewPayload = new
                    {
                        action = "unpack_prefab",
                        preview = true,
                        gameObjectPath = goPath,
                        unpackMode = modeLabel
                        , globalObjectId
                        , prefabGuid
                        , assetDependencyHashes = AssetDependencyVersions.Capture(prefabAsset)
                        , scenePath
                        , sceneRevision = revision.Revision
                        , sceneRevisionEpoch = revision.Epoch
                        , sceneLifetime = revision.Lifetime
                    };
                    return VRCForgeToolResult.Completed(
                        $"Preview: would unpack prefab instance '{goPath}' ({modeLabel}).",
                        previewPayload);
                }

                beforeScene = ComponentCrudCore.ResolveSavedSceneFor(go);
                if (!VRCForgeApprovedObjectReceipt.Matches(p.targetGlobalObjectId, go))
                    return VRCForgeToolResult.TargetChanged("The outfit instance changed before unpacking.");
                if (p.expectedAssetDependencyHashes == null)
                    return VRCForgeToolResult.TargetChanged("The approved prefab dependency hashes are missing.");
                try
                {
                    AssetDependencyVersions.Verify(p.expectedAssetDependencyHashes, prefabAsset);
                    Undo.FlushUndoRecordObjects();
                    var continuationOwner = VRCForgeMcpCoreServer.AddOutfitInvocationOwner;
                    if (!string.IsNullOrEmpty(continuationOwner))
                    {
                        // This instance did not exist at approval. The previous authorized write
                        // created it and may still publish creation events on a later Editor tick.
                        if (string.IsNullOrEmpty(p.targetGlobalObjectId)
                            || !SceneMutationJournal.VerifyPrefabContinuation(continuationOwner, go))
                            return VRCForgeToolResult.TargetChanged("The instance changed after the approved Add Outfit creation.");
                    }
                    else
                    {
                        if (@params?["expectedSceneRevision"]?.Type != JTokenType.Integer
                            || !p.expectedSceneRevision.HasValue || p.expectedSceneRevision.Value < 0)
                            return VRCForgeToolResult.TargetChanged("The approved scene revision is missing or invalid.");
                        SceneRevisionTracker.Verify(go.scene, p.expectedSceneRevisionEpoch,
                            p.expectedSceneLifetime, p.expectedSceneRevision.Value);
                    }
                }
                catch (InvalidOperationException ex)
                {
                    return VRCForgeToolResult.TargetChanged(ex.Message);
                }

                var before = new
                {
                    gameObjectPath = goPath,
                    globalObjectId,
                    prefabPath,
                    prefabGuid,
                    isPartOfAnyPrefab = PrefabUtility.IsPartOfAnyPrefab(go)
                };
                var beforeParent = go.transform.parent;
                var beforeSiblingIndex = go.transform.GetSiblingIndex();
                var beforeName = go.name;
                var beforeActiveSelf = go.activeSelf;
                var beforeLocalPos = go.transform.localPosition;
                var beforeLocalRot = go.transform.localRotation;
                var beforeLocalScale = go.transform.localScale;
                using (var journalSnapshot = SceneMutationJournal.CaptureHierarchySnapshot(go))
                {
                    Undo.IncrementCurrentGroup();
                    undoGroup = Undo.GetCurrentGroup();
                    Undo.SetCurrentGroupName("VRCForge: Unpack Prefab");
                    mutationStarted = true;
                    PrefabUtility.UnpackPrefabInstance(go, unpackMode, InteractionMode.UserAction);
                    EditorUtility.SetDirty(go);
                    var readbackObject = ComponentCrudCore.ResolveGameObject(goPath);
                    var readbackGlobalObjectId = GlobalObjectId.GetGlobalObjectIdSlow(readbackObject).ToString();
                    var readbackPrefabPath = PrefabUtility.GetPrefabAssetPathOfNearestInstanceRoot(readbackObject);
                    var readbackIsPartOfAnyPrefab = PrefabUtility.IsPartOfAnyPrefab(readbackObject);
                    var readbackNestedPrefabInstanceCount = CountNonAssetPrefabInstances(readbackObject);
                    var unpacked = string.IsNullOrEmpty(readbackPrefabPath)
                        && !readbackIsPartOfAnyPrefab
                        && (!completely || readbackNestedPrefabInstanceCount == 0);
                    if (!unpacked)
                    {
                        return CommittedFailure(
                            completely
                                ? "Completely unpack readback still reports a nested prefab instance."
                                : "Prefab unpack readback still reports a prefab instance.",
                            mutatedPath, mutatedGlobalObjectId, beforeScene, undoGroup, goPath);
                    }
                    var afterScene = ComponentCrudCore.MarkSceneDirtyAndResolve(beforeScene);
                    var persistedObject = SceneObjectCopyCore.ResolveUniqueGameObject(
                        afterScene.Scene, goPath, "unpacked prefab in-memory readback");
                    var persistedPath = ComponentCrudCore.GetHierarchyPath(persistedObject.transform);
                    var persistedGlobalObjectId = GlobalObjectId.GetGlobalObjectIdSlow(persistedObject).ToString();
                    var persistedPrefabPath = PrefabUtility.GetPrefabAssetPathOfNearestInstanceRoot(persistedObject);
                    var persistedIsPartOfAnyPrefab = PrefabUtility.IsPartOfAnyPrefab(persistedObject);
                    var persistedNestedPrefabInstanceCount = CountNonAssetPrefabInstances(persistedObject);
                    if (!IsPersistedUnpackMatch(goPath, readbackGlobalObjectId, persistedPath,
                        persistedGlobalObjectId, persistedPrefabPath, persistedIsPartOfAnyPrefab,
                        completely, persistedNestedPrefabInstanceCount))
                        return CommittedFailure("Unpacked prefab in-memory readback differs from the committed target.", mutatedPath, mutatedGlobalObjectId, beforeScene, undoGroup, goPath);
                    Undo.CollapseUndoOperations(undoGroup);
                    var journalEntryId = SceneMutationJournal.RecordUnpackedPrefab(
                        ToolName,
                        "Unpack Prefab",
                        afterScene.Scene,
                        journalSnapshot,
                        persistedObject,
                        beforeParent,
                        beforeSiblingIndex,
                        beforeName,
                        beforeActiveSelf,
                        beforeLocalPos,
                        beforeLocalRot,
                        beforeLocalScale);
                    var after = new
                    {
                        gameObjectPath = persistedPath,
                        globalObjectId = persistedGlobalObjectId,
                        prefabPath = persistedPrefabPath,
                        isPartOfAnyPrefab = persistedIsPartOfAnyPrefab,
                        nestedPrefabInstanceCount = persistedNestedPrefabInstanceCount,
                        unpacked
                    };

                    var payload = new
                    {
                        action = "unpack_prefab",
                        preview = false,
                        gameObjectPath = goPath,
                        unpackMode = modeLabel
                        , previousGlobalObjectId = globalObjectId
                        , globalObjectId = readbackGlobalObjectId
                        , prefabGuid
                        , assetDependencyHashes = p.expectedAssetDependencyHashes
                        , scenePath
                        , sceneMutationJournalId = journalEntryId
                        , coreInstanceId = SceneMutationJournal.EffectiveInstanceId
                        , unpacked
                        , nestedPrefabInstanceCount = persistedNestedPrefabInstanceCount
                        , before
                        , after
                        , readback = new { persisted = false, inMemory = true, data = after }
                        , sceneSaved = false
                        , saved = false
                        , sceneDirty = afterScene.Scene.isDirty
                        , inMemoryReadback = true
                        , persistedReadback = false
                        , readbackVerified = true
                        , verified = true
                        , changed = true
                        , verification = new { state = "passed", checks = new[] { "in_memory_readback", "unpacked_identity" } }
                        , mutationStarted = true
                        , committed = true
                        , commitState = "committed"
                        , persistenceState = "in_memory"
                        , readbackState = "verified"
                        , pending = false
                        , sceneSaveNotice = SceneObjectCopyCore.SceneNotSavedNotice
                        , note = SceneObjectCopyCore.SceneNotSavedNotice
                    };
                    return VRCForgeToolResult.Completed($"Unpacked prefab instance '{goPath}' ({modeLabel})（{SceneObjectCopyCore.SceneNotSavedNotice}）.", payload);
                }
            }
            catch (Exception ex)
            {
                if (mutationStarted)
                {
                    return CommittedFailure($"Unpack prefab failed after mutation: {ex.Message}", mutatedPath, mutatedGlobalObjectId, beforeScene, undoGroup, mutatedPath);
                }
                return VRCForgeToolResult.FailedWithException($"Unpack prefab failed: {ex.Message}", ex);
            }
        }

        private static bool IsPersistedUnpackMatch(string expectedPath, string expectedId,
            string actualPath, string actualId, string prefabPath, bool isPartOfAnyPrefab,
            bool completely, int nestedPrefabInstanceCount)
        {
            return string.Equals(expectedPath, actualPath, StringComparison.Ordinal)
                && string.Equals(expectedId, actualId, StringComparison.Ordinal)
                && string.IsNullOrEmpty(prefabPath) && !isPartOfAnyPrefab
                && (!completely || nestedPrefabInstanceCount == 0);
        }

        private static int CountNonAssetPrefabInstances(GameObject root)
        {
            if (root == null)
                return 0;
            return root.GetComponentsInChildren<Transform>(true)
                .Count(item => item != null
                    && PrefabUtility.IsPartOfNonAssetPrefabInstance(item.gameObject));
        }

        private static VRCForgeToolResult CommittedFailure(
            string message,
            string gameObjectPath,
            string globalObjectId,
            SavedSceneSnapshot beforeScene,
            int undoGroup,
            string targetPath)
        {
            var restored = false;
            try
            {
                if (beforeScene != null && undoGroup >= 0)
                {
                    Undo.FlushUndoRecordObjects();
                    Undo.RevertAllDownToGroup(undoGroup);
                    var restoredObj = ComponentCrudCore.ResolveGameObject(targetPath);
                    restored = restoredObj != null && PrefabUtility.IsPartOfAnyPrefab(restoredObj);
                }
            }
            catch
            {
                restored = false;
            }
            return VRCForgeToolResult.Failed(message, new
            {
                ok = false,
                mutationStarted = true,
                committed = restored ? (bool?)false : null,
                commitState = restored ? "rolled_back" : "unknown",
                checkpointRecoveryRequired = !restored,
                restored,
                cleanupVerified = restored,
                gameObjectPath = gameObjectPath ?? "",
                globalObjectId = globalObjectId ?? "",
            });
        }
    }
}
