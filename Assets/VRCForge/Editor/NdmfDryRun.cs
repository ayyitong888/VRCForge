using System;
using System.Collections;
using System.Linq;
using System.Reflection;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;
using UnityEngine.SceneManagement;
using VRCForge.Core.MCP;
using Object=UnityEngine.Object;

namespace VRCForge.Editor
{
    [VRCForgeCommand(toolId:"vrc_inspect_ndmf_dry_run", Access=VRCForgeCommandAccess.ReadOnly,
        Summary="When to use: inspect an isolated batch editor avatar after preview processing. When NOT to use: never run third-party passes in a working project. Negative example: a partial preview cannot establish upload success.")]
    public static class NdmfDryRun
    {
        public class Parameters
        {
            [VRCForgeInput("Exact saved scene.")] public string scenePath { get; set; }
            [VRCForgeInput("Exact avatar root.")] public string avatarPath { get; set; }
            [VRCForgeInput("Include optimization in the isolated preview.",IsRequired=false)] public bool full { get; set; }
        }

        public static object HandleCommand(JObject args)
        {
            var scene=DiagnosticViews.Scene((string)args["scenePath"]);
            var root=DiagnosticViews.Resolve(scene,(string)args["avatarPath"]);
            var assembly=AppDomain.CurrentDomain.GetAssemblies().FirstOrDefault(a=>a.GetType("nadena.dev.ndmf.AvatarProcessor")!=null);
            object Unavailable(string reason) => VRCForgeToolResult.Completed("No preview executed.", new {
                available=assembly!=null, executed=false, reason, scenePath=scene.path, avatarPath=(string)args["avatarPath"],
                staticRenderers=root.GetComponentsInChildren<Renderer>(true).Length,
                weightedMeshes=root.GetComponentsInChildren<SkinnedMeshRenderer>(true).Count(s=>s.sharedMesh),
                components=root.GetComponentsInChildren<Component>(true).Length,
                scope="Saved hierarchy only. Build passes, generated meshes and parameter effects have not been evaluated." });
            if (assembly==null) return Unavailable("NDMF not loaded.");
            // A preview scene isolates rendering, not arbitrary plug-in code. Only an
            // explicitly isolated batch editor may opt in, never a tool argument.
            if (!IsolatedPreviewEditor.IsDedicated || EditorApplication.isPlayingOrWillChangePlaymode)
                return Unavailable("Use VRCForge > Open Isolated Preview Copy... with a trusted separate copy, then connect to the copy.");
            IsolatedPreviewEditor.Touch();
            Type TypeOf(string name)=>assembly.GetType("nadena.dev.ndmf."+name);
            var context=TypeOf("BuildContext");
            var phase=TypeOf("BuildPhase");
            var report=TypeOf("ErrorReport");
            const BindingFlags stat=BindingFlags.Static|BindingFlags.Public|BindingFlags.NonPublic;
            if (context==null || phase==null || report==null) return Unavailable("Missing preview API.");
            var process=TypeOf("AvatarProcessor").GetMethod("ProcessAvatar",stat,null,new[]{context,phase,phase},null);
            var constructor=context.GetConstructor(new[]{typeof(GameObject),typeof(string),typeof(bool)});
            var finish=context.GetMethod("Finish",BindingFlags.Instance|BindingFlags.NonPublic|BindingFlags.Public,null,Type.EmptyTypes,null);
            var capture=report.GetMethod("CaptureErrors",stat,null,new[]{typeof(Action)},null);
            var phases=(phase.GetField("BuiltInPhases",stat)?.GetValue(null) as IEnumerable)?.Cast<object>().ToArray();
            var fast=phase.GetField("Transforming",stat)?.GetValue(null);
            if (process==null || constructor==null || capture==null || finish==null || phases==null || phases.Length==0 ||
                TypeOf("NullAssetSaver")==null) return Unavailable("No verified non-persistent processing signature.");
            bool full=args.Value<bool>("full") || fast==null || !phases.Contains(fast);
            var last=full ? phases.Last() : fast;
            var dependencies=EditorUtility.CollectDependencies(new Object[]{root}).Where(o=>o && EditorUtility.IsPersistent(o))
                .Distinct().ToDictionary(o=>o,EditorUtility.GetDirtyCount);
            var original=root.GetComponentsInChildren<Transform>(true).Select(t=>t.GetInstanceID()).ToArray();
            var dirty=scene.isDirty;
            var preview=EditorSceneManager.NewPreviewScene();
            var result=new JObject { ["scenePath"]=scene.path, ["avatarPath"]=(string)args["avatarPath"], ["available"]=true, ["executed"]=false, ["full"]=full, ["lastPhase"]=last.ToString(),
                ["scope"]="Preview clone only. Dirty counts cover referenced persistent objects, not arbitrary plug-in IO. Earlier passes may optimize." };
            GameObject clone=null;
            try
            {
                var holder=new GameObject("Preview parent"){hideFlags=HideFlags.HideAndDontSave};
                SceneManager.MoveGameObjectToScene(holder,preview);
                holder.SetActive(false);
                clone=Object.Instantiate(root,holder.transform,true);
                clone.transform.SetParent(null,true);
                clone.hideFlags=HideFlags.HideAndDontSave;
                clone.name=root.name;
                if (clone.scene!=preview) throw new InvalidOperationException("Clone is outside the preview scene.");
                result["parameters"]=JObject.FromObject(NdmfParameterUsageBridge.Inspect(clone));
                Action run=()=>{
                    var ctx=constructor.Invoke(new object[]{clone,null,true});
                    var saver=context.GetProperty("AssetSaver")?.GetValue(ctx) as IDisposable;
                    using (saver)
                    {
                        if (saver?.GetType()!=TypeOf("NullAssetSaver")) throw new InvalidOperationException("Persistent asset saver rejected.");
                        result["executed"]=true;
                        try { process.Invoke(null,new[]{ctx,phases.First(),last}); }
                        finally { finish.Invoke(ctx,null); }
                        result["finished"]=true;
                    }
                };
                var errors=((IEnumerable)capture.Invoke(null,new object[]{run})).Cast<object>().ToArray();
                result["errorCount"]=errors.Length;
                result["errors"]=JArray.FromObject(errors.Take(12).Select(x=>x.ToString()));
                result["errorsTruncated"]=errors.Length>12;
                var skins=clone.GetComponentsInChildren<SkinnedMeshRenderer>(true);
                result["meshes"]=JArray.FromObject(skins.Take(48).Select(s=>new {
                    path=ComponentCrudCore.GetHierarchyPath(s.transform), vertices=s.sharedMesh?s.sharedMesh.vertexCount:0,
                    shapes=s.sharedMesh?s.sharedMesh.blendShapeCount:0, s.enabled }));
                result["omittedMeshes"]=Math.Max(0,skins.Length-48);
                result["transformCount"]=clone.GetComponentsInChildren<Transform>(true).Length;
            }
            catch (Exception ex) { result["error"]=ex.GetBaseException().Message; }
            finally
            {
                if (clone) Object.DestroyImmediate(clone);
                EditorSceneManager.ClosePreviewScene(preview);
            }
            result["changedDependencies"]=dependencies.Count(p=>!p.Key || EditorUtility.GetDirtyCount(p.Key)!=p.Value);
            result["sourceUnchanged"]=root && scene.isDirty==dirty &&
                original.SequenceEqual(root.GetComponentsInChildren<Transform>(true).Select(t=>t.GetInstanceID()));
            result["sideEffectDetected"]=!(bool)result["sourceUnchanged"] || (int)result["changedDependencies"]!=0;
            if ((bool)result["sideEffectDetected"] || !result.Value<bool>("finished") || result["error"]!=null || result.Value<int>("errorCount")>0)
                return VRCForgeToolResult.Failed("Preview incomplete or changes detected.",result);
            return VRCForgeToolResult.Completed("Isolated preview processed.",result);
        }
    }
}
