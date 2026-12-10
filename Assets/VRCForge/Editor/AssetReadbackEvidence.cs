using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text;
using System.Text.RegularExpressions;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEngine;

namespace VRCForge.Editor
{
    internal static class AssetReadbackEvidence
    {
        internal static UnityEngine.Object Load(string path, out JObject observation)
        {
            var messages = new JArray();
            observation = new JObject { ["operation"] = "AssetDatabase.LoadMainAssetAtPath", ["messages"] = messages };
            Application.LogCallback capture = (message, stack, type) =>
            {
                if (type != LogType.Log)
                    messages.Add(new JObject { ["type"] = type.ToString(), ["message"] = message, ["stackTrace"] = stack });
            };
            Application.logMessageReceived += capture;
            try
            {
                var asset = AssetDatabase.LoadMainAssetAtPath(path);
                observation["returnedNull"] = asset == null;
                return asset;
            }
            catch (Exception ex)
            {
                observation["exception"] = ex.ToString();
                return null;
            }
            finally { Application.logMessageReceived -= capture; }
        }

        internal static JObject Failure(string path, Func<string> resolveDiskPath, JObject observation,
            string fallbackCode = "unity_asset_unloadable")
        {
            var facts = new JObject { ["assetPath"] = path, ["diskExists"] = null, ["sizeBytes"] = null,
                ["unityReadback"] = observation };
            var code = fallbackCode;
            try
            {
                var diskPath = resolveDiskPath();
                var attributes = File.GetAttributes(diskPath);
                facts["diskExists"] = true;
                bool directory = (attributes & FileAttributes.Directory) != 0;
                facts["diskKind"] = directory ? "directory" : "file";
                if (!directory)
                {
                    facts["sizeBytes"] = new FileInfo(diskPath).Length;
                    InspectScriptHeader(diskPath, facts);
                }
            }
            catch (Exception ex) when (ex is FileNotFoundException || ex is DirectoryNotFoundException)
            {
                if (facts.Value<bool?>("diskExists") != true)
                {
                    facts["diskExists"] = false;
                    code = "asset_file_missing";
                }
                facts["diskInspectionError"] = ex.ToString();
            }
            catch (Exception ex) { facts["diskInspectionError"] = ex.ToString(); }
            string summary = code == "asset_file_missing" ? $"File absent on disk: {path} (assetExists=false)."
                : $"Unity asset readback failed for '{path}' (diskExists={facts["diskExists"]}, sizeBytes={facts["sizeBytes"]}).";
            var missingGuids = facts["unresolvedScriptGuids"] as JArray;
            if (missingGuids != null && missingGuids.Count > 0)
                summary += $" Unresolved m_Script GUID: {missingGuids[0]}.";
            return Record(facts, code, summary);
        }

        internal static JObject Record(JObject facts, string code, string summary)
        {
            var receipt = new JObject
            {
                ["facts"] = facts,
                ["decision"] = new JObject { ["code"] = code, ["summary"] = summary }
            };
            var raw = receipt.ToString(Formatting.None);
            if (raw.Length > 8192)
            {
                try
                {
                    var project = Path.GetFullPath(CheckpointPrepareTool.ProjectRoot());
                    var dir = Path.Combine(project, "Library", "VRCForge", "Diagnostics");
                    try { SceneObjectCopyCore.ValidateRecoveryDiskPath(dir, project, allowAbsent: true); }
                    catch (SceneObjectCopyException ex)
                    {
                        facts["archiveDirectoryWarning"] = ex.ToString();
                        dir = Path.Combine(project, "Logs", "VRCForge", "Diagnostics");
                        SceneObjectCopyCore.ValidateRecoveryDiskPath(dir, project, allowAbsent: true);
                        raw = receipt.ToString(Formatting.None);
                    }
                    Directory.CreateDirectory(dir);
                    var archived = Path.Combine(dir, "asset-readback-" + Guid.NewGuid().ToString("N") + ".json");
                    File.WriteAllText(archived, raw, new UTF8Encoding(false));
                    receipt["fullOutputPath"] = archived;
                    receipt["decision"]["summary"] = Excerpt(summary);
                    facts["rawHead"] = raw.Substring(0, 1024);
                    facts["rawTail"] = raw.Substring(raw.Length - 1024);
                    foreach (var field in facts.Descendants().OfType<JProperty>().ToList())
                        if (field.Value.Type == JTokenType.String && ((string)field.Value).Length > 1024)
                            field.Value = Excerpt((string)field.Value);
                }
                catch (Exception ex) { receipt["archiveError"] = ex.ToString(); }
            }
            return receipt;
        }

        private static string Excerpt(string text) => text == null || text.Length <= 1024 ? text
            : text.Substring(0, 512) + " … " + text.Substring(text.Length - 512);

        private static void InspectScriptHeader(string path, JObject facts)
        {
            const int limit = 64 * 1024;
            var inspection = new JObject { ["scope"] = "file_header", ["byteLimit"] = limit };
            facts["scriptInspection"] = inspection;
            using (var stream = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite, 1))
            using (var reader = new BinaryReader(stream))
            {
                // Read only the signature for binary files, including enough bytes for a UTF-8 BOM.
                var signature = Encoding.UTF8.GetString(reader.ReadBytes(8)).TrimStart('\uFEFF');
                bool yaml = signature.StartsWith("%YAML", StringComparison.Ordinal);
                inspection["unityYaml"] = yaml;
                var text = yaml ? signature + Encoding.UTF8.GetString(reader.ReadBytes(limit - (int)stream.Position)) : "";
                inspection["bytesRead"] = stream.Position;
                inspection["entireFileRead"] = stream.Position == stream.Length;
                if (!yaml) return;
                if (stream.Position < stream.Length)
                    text = text.Substring(0, text.LastIndexOf('\n') + 1);
                var missing = new JArray();
                facts["unresolvedScriptGuids"] = missing;
                var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                foreach (Match match in Regex.Matches(text,
                    @"^[ \t]*m_Script:[^\r\n]*?\bguid:[ \t]*([0-9a-fA-F]{32})\b", RegexOptions.Multiline))
                {
                    var guid = match.Groups[1].Value;
                    if (seen.Add(guid) && string.IsNullOrEmpty(AssetDatabase.GUIDToAssetPath(guid))) missing.Add(guid);
                }
            }
        }
    }
}
