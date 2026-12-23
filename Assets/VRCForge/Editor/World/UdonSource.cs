using System;
using System.IO;
using System.Linq;
using System.Text;
using System.Collections.Generic;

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
                Require(!folder.Exists || !folder.Attributes.HasFlag(FileAttributes.ReparsePoint), "Linked folders are unsupported.");
            Require(!File.Exists(path) || !File.GetAttributes(path).HasFlag(FileAttributes.ReparsePoint), "Linked scripts are unsupported.");
        }

        internal static IEnumerable<string> MissingFolders(string path)
        {
            var folders = new Stack<string>();
            for (var parent = Path.GetDirectoryName(path); !string.IsNullOrEmpty(parent) && !Directory.Exists(parent);
                 parent = Path.GetDirectoryName(parent))
                folders.Push(parent.Replace('\\', '/'));
            return folders;
        }

        internal static string Write(string path, string source, string previous)
        {
            var created = new Stack<(string path, bool hadMeta)>();
            try
            {
                foreach (var folder in MissingFolders(path))
                {
                    bool hadMeta = File.Exists(folder + ".meta");
                    Directory.CreateDirectory(folder);
                    created.Push((folder, hadMeta));
                }
                return Publish(path, source, previous);
            }
            catch
            {
                foreach (var folder in created)
                {
                    if (Directory.EnumerateFileSystemEntries(folder.path).Any()) break;
                    Directory.Delete(folder.path);
                    if (!folder.hadMeta) File.Delete(folder.path + ".meta");
                }
                throw;
            }
        }

        private static string Publish(string path, string source, string previous)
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
