using System;
using System.IO;
using System.Linq;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;
using UnityEngine.SceneManagement;

namespace VRCForge.Editor
{
    // Only a local menu selection can launch a separate Editor. No model-supplied
    // executable, command line, directory or method is accepted by this launcher.
    internal static class IsolatedPreviewEditor
    {
        [MenuItem("VRCForge/Open Isolated Preview Copy...")]
        private static void Open()
        {
            var scene=SceneManager.GetActiveScene();
            if (scene.isDirty || !scene.path.StartsWith("Assets/",StringComparison.Ordinal))
            {
                EditorUtility.DisplayDialog("Isolated preview","Open the saved source scene first.","OK");
                return;
            }
            var selected=EditorUtility.OpenFolderPanel("Choose a separate disposable copy of this project","","");
            if (string.IsNullOrEmpty(selected)) return;
            var folder=Path.GetFullPath(selected);
            var current=Path.GetFullPath(Path.Combine(Application.dataPath,".."));
            if (folder.Equals(current,StringComparison.OrdinalIgnoreCase) || folder.Contains('"') || scene.path.Contains('"')
                || !File.Exists(Path.Combine(folder,scene.path)) || !Directory.Exists(Path.Combine(folder,"Assets/VRCForge"))
                || File.Exists(Path.Combine(folder,"Temp/UnityLockfile")))
            {
                EditorUtility.DisplayDialog("Isolated preview","Choose a closed project copy with the same saved scene and installed Core.","OK");
                return;
            }
            if (!EditorUtility.DisplayDialog("Run plug-ins in a separate Editor?",
                "Only use a trusted, disposable project copy. Plug-ins can run with your Windows permissions and can affect files outside the copy. Connect to this copy in VRCForge for preview. It closes after ten idle minutes.\n"+folder,
                "Open copy","Cancel")) return;
            // Same OS user, normal Core project/session authentication. The batch
            // Editor owns its timeout and shuts itself down. Release the OS handle here.
            using var process=System.Diagnostics.Process.Start(new System.Diagnostics.ProcessStartInfo {
                FileName=EditorApplication.applicationPath, UseShellExecute=false, CreateNoWindow=true,
                Arguments=$"-batchmode -projectPath \"{folder}\" -vrcforgeIsolatedPreview -vrcforgeScene \"{scene.path}\" -executeMethod VRCForge.Editor.IsolatedPreviewEditor.Start"
            });
        }

        internal static bool IsDedicated { get; private set; }
        private static double lastUse;
        internal static void Touch() => lastUse=EditorApplication.timeSinceStartup;

        public static void Start()
        {
            if (!Application.isBatchMode) return;
            var arguments=Environment.GetCommandLineArgs();
            int index=Array.IndexOf(arguments,"-vrcforgeScene");
            if (index<0 || index+1>=arguments.Length || !arguments.Contains("-vrcforgeIsolatedPreview")) return;
            var path=arguments[index+1];
            if (!path.StartsWith("Assets/",StringComparison.Ordinal) || path.Contains("..") || !path.EndsWith(".unity",StringComparison.Ordinal))
                throw new ArgumentException("Expected a project-relative scene path.");
            EditorSceneManager.OpenScene(path,OpenSceneMode.Single);
            IsDedicated=true;
            McpBridgeBootstrap.StartBridgeNow();
            Touch();
            EditorApplication.update+=CloseIdle;
        }

        private static void CloseIdle()
        {
            if (EditorApplication.timeSinceStartup-lastUse>600 && !EditorApplication.isCompiling && !EditorApplication.isPlayingOrWillChangePlaymode)
                EditorApplication.Exit(0);
        }
    }
}
