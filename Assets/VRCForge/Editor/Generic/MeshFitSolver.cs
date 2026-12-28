using System;
using System.Linq;
using System.Collections.Generic;
using Newtonsoft.Json.Linq;
using UnityEditor.SceneManagement;
using UnityEngine;
using UnityEngine.SceneManagement;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    [VRCForgeCommand(toolId:"vrc_solve_mesh_fit", Access=VRCForgeCommandAccess.ReadOnly,
        Summary="When to use: measure a skin and outer garment and evaluate shape weights on temporary renderers. When NOT to use: do not author weights. Negative example: front-view overlap alone is not a confirmed crossing.")]
    public static class MeshFitSolver
    {
        public class Parameters
        {
            [VRCForgeInput("Active saved scene.")] public string scenePath { get; set; }
            [VRCForgeInput("Exact inner skin.")] public string innerPath { get; set; }
            [VRCForgeInput("Optional independent bonePath and deltaEuler pose probes, degrees.", IsRequired=false)] public JArray poses { get; set; }
            [VRCForgeInput("Exact outer renderer.")] public string outerPath { get; set; }
        }
        public static object HandleCommand(JObject args) => VRCForgeToolResult.Completed("Measured current pose.", SkinnedMeshLayerFit.Solve(args));
    }

    internal static partial class SkinnedMeshLayerFit
    {
        internal static int[] DominantIndices(Mesh mesh)
        {
            var counts=mesh.GetBonesPerVertex();
            var weights=mesh.GetAllBoneWeights();
            var indices=new int[counts.Length];
            for (int i=0, cursor=0;i<indices.Length;cursor+=counts[i++])
                indices[i]=counts[i]==0 ? -1 : weights[cursor].boneIndex;
            return indices;
        }

        private sealed class Fit
        {
            internal readonly SkinnedMeshRenderer skin;
            internal readonly Renderer shell;
            internal readonly Surface inner, outer;
            internal readonly List<Witness> hits=new();
            internal readonly PairResult measured;
            internal readonly List<(string bone,Witness[] points)> clusters=new();

            internal Fit(JObject args)
            {
                var scene=DiagnosticViews.Scene((string)args["scenePath"]);
                var a=(string)args["innerPath"];
                var b=(string)args["outerPath"];
                skin=DiagnosticViews.Resolve(scene,a).GetComponents<SkinnedMeshRenderer>().Single();
                shell=DiagnosticViews.Resolve(scene,b).GetComponents<Renderer>().Single();
                if (skin==shell || !skin.sharedMesh || !skin.gameObject.activeInHierarchy || !shell.gameObject.activeInHierarchy ||
                    !skin.enabled || !shell.enabled) throw new ArgumentException("Expected distinct active layers.");
                inner=Surface.Read(skin);
                outer=Surface.Read(shell);
                measured=MeasurePair(a,inner,RendererComponentIndex(skin),b,outer,RendererComponentIndex(shell),
                    null,skin.transform.rotation,Vector3.up,hits);
                var bones=skin.bones;
                var ids=DominantIndices(skin.sharedMesh);
                var parent=hits.ToDictionary(w=>w.innerVertexIndex,w=>w.innerVertexIndex);
                int Root(int i)
                {
                    while (parent[i]!=i) { parent[i]=parent[parent[i]]; i=parent[i]; }
                    return i;
                }
                int Bone(int i)=>i<ids.Length ? ids[i] : -1;
                foreach (var edge in inner.edges.Values)
                    if (parent.ContainsKey(edge.a) && parent.ContainsKey(edge.b) && Bone(edge.a)==Bone(edge.b))
                        parent[Root(edge.b)]=Root(edge.a);
                foreach (var group in hits.GroupBy(w=>Root(w.innerVertexIndex)))
                {
                    int bone=Bone(group.Key);
                    var transform=bone>=0 && bone<bones.Length ? bones[bone] : null;
                    clusters.Add((transform ? ComponentCrudCore.GetHierarchyPath(transform):null,group.ToArray()));
                }
            }
        }

        internal static void Closeups(JObject result,JObject args,int remaining)
        {
            var fit=new Fit(args);
            result["clusterCount"]=fit.clusters.Count;
            result["confirmedVertices"]=fit.hits.Count;
            result["indeterminateVertices"]=fit.measured.indeterminateCount;
            result["omittedClusters"]=Math.Max(0,fit.clusters.Count-remaining);
            result["truncated"]=fit.clusters.Count>remaining;
            foreach (var (bone,points) in fit.clusters.Take(remaining))
            {
                var bounds=new Bounds(fit.inner.points[points[0].innerVertexIndex],Vector3.zero);
                foreach (var p in points) bounds.Encapsulate(fit.inner.points[p.innerVertexIndex]);
                var eye=bounds.center+points[0].normal*Mathf.Max(.04f,bounds.extents.magnitude*3);
                var view=new JObject { ["position"]=DiagnosticViews.XYZ(eye), ["target"]=DiagnosticViews.XYZ(bounds.center),
                    ["dominantBone"]=bone, ["vertexCount"]=points.Length, ["peakMm"]=points[0].normalDepthMm,
                    ["legend"]="Projected crossing depth, yellow to red relative to cluster peak. Occlusion not tested." };
                DiagnosticViews.Capture(result,view,0,((JArray)result["frames"]).Count,(camera,image)=>{
                    foreach (var p in points.Reverse())
                    {
                        var v=camera.WorldToScreenPoint(fit.inner.points[p.innerVertexIndex]);
                        var color=Color.Lerp(Color.yellow,Color.red,p.normalDepthMm/points[0].normalDepthMm);
                        for (int x=-3;x<=3;x++) for (int y=-3;y<=3;y++)
                            if (v.z>0 && x*x+y*y<=9 && v.x+x>=0 && v.y+y>=0 && v.x+x<image.width && v.y+y<image.height)
                                image.SetPixel((int)v.x+x,(int)v.y+y,color);
                    }
                });
            }
        }

        // Copy only transforms for native mesh measurements. No avatar scripts or animator run.
        internal sealed class PoseRig
        {
            private readonly Scene scene;
            internal readonly Dictionary<Transform,Transform> bones=new();
            internal PoseRig(Scene scene) => this.scene=scene;
            internal Transform Copy(Transform source)
            {
                if (!source) return null;
                if (bones.TryGetValue(source,out var existing)) return existing;
                var go=new GameObject("Joint"){hideFlags=HideFlags.HideAndDontSave};
                SceneManager.MoveGameObjectToScene(go,scene);
                var joint=go.transform;
                joint.SetParent(Copy(source.parent),false);
                joint.localPosition=source.localPosition;
                joint.localRotation=source.localRotation;
                joint.localScale=source.localScale;
                bones.Add(source,joint);
                return joint;
            }
        }

        // An identity probe keeps BakeMesh(useScale:true) vertices in world metres.
        // The original is measured separately with useScale:false and localToWorld.
        private sealed class Probe
        {
            internal SkinnedMeshRenderer skin;
            internal readonly Mesh baked;
            internal readonly Surface baseline;
            internal Probe(Renderer source,Surface surface,Scene scene,Mesh buffer,PoseRig rig)
            {
                baseline=surface;
                baked=buffer;
                if (source is not SkinnedMeshRenderer original || (rig==null && original.sharedMesh.blendShapeCount==0)) return;
                var go=new GameObject("Mesh fit probe"){hideFlags=HideFlags.HideAndDontSave};
                SceneManager.MoveGameObjectToScene(go,scene);
                skin=go.AddComponent<SkinnedMeshRenderer>();
                skin.sharedMesh=original.sharedMesh;
                skin.bones=rig==null ? original.bones : original.bones.Select(rig.Copy).ToArray();
                skin.rootBone=rig==null ? original.rootBone : rig.Copy(original.rootBone);
                skin.quality=original.quality;
                skin.updateWhenOffscreen=true;
                for (int i=0;i<skin.sharedMesh.blendShapeCount;i++) skin.SetBlendShapeWeight(i,original.GetBlendShapeWeight(i));
                var points=Bake();
                if (points.Length!=surface.points.Length || points.Where((p,i)=>(p-surface.points[i]).sqrMagnitude>1e-8f).Any())
                    throw new InvalidOperationException("Preview skin pose does not match measured world vertices.");
            }
            internal Vector3[] Bake()
            {
                skin.BakeMesh(baked,true);
                return baked.vertices;
            }
            internal Surface Read() => !skin ? baseline : Surface.Read(skin,Bake(),baked.normals);
        }

        sealed class Column
        {
            internal Probe probe;
            internal int index;
            internal float start, bound, x, cost;
            internal readonly List<(int row,float mm)> entries=new();
        }

        private static IEnumerable<Column> Columns(Probe probe,Fit fit,bool outside)
        {
            if (!probe.skin) yield break;
            var mesh=probe.skin.sharedMesh;
            var indices=new HashSet<int>(outside?fit.hits.SelectMany(w=>w.outerTriangleVertexIndices):fit.hits.Select(w=>w.innerVertexIndex));
            var deltas=new Vector3[mesh.vertexCount];
            for (int k=0;k<mesh.blendShapeCount;k++)
            {
                float start=probe.skin.GetBlendShapeWeight(k);
                var knots=new SortedSet<float>{0,100};
                bool relevant=false;
                for (int frame=0;frame<mesh.GetBlendShapeFrameCount(k);frame++)
                {
                    float weight=mesh.GetBlendShapeFrameWeight(k,frame);
                    if (weight>0 && weight<100) knots.Add(weight);
                    mesh.GetBlendShapeFrameVertices(k,frame,deltas,null,null);
                    relevant |= indices.Any(i=>deltas[i].sqrMagnitude>0);
                }
                if (!relevant) continue;
                Column best=null;
                float benefit=0;
                foreach (var bound in knots.Where(w=>w<start).Reverse().Take(1).Concat(knots.Where(w=>w>start).Take(1)))
                {
                    probe.skin.SetBlendShapeWeight(k,bound);
                    var points=probe.Bake();
                    probe.skin.SetBlendShapeWeight(k,start);
                    Vector3 Delta(int i)=>(points[i]-probe.baseline.points[i])*1000;
                    var column=new Column{probe=probe,index=k,start=start,bound=bound};
                    float score=0;
                    for (int row=0;row<fit.hits.Count;row++)
                    {
                        var hit=fit.hits[row];
                        var t=hit.outerTriangleVertexIndices;
                        var displacement=outside ? (Delta(t[0])+Delta(t[1])+Delta(t[2]))/3 : -Delta(hit.innerVertexIndex);
                        float effect=Vector3.Dot(displacement,hit.normal);
                        if (Mathf.Abs(effect)<1e-5f) continue;
                        column.entries.Add((row,effect));
                        score+=effect*hit.normalDepthMm;
                    }
                    if (score<=benefit) continue;
                    for (int i=0;i<points.Length;i++) if (!indices.Contains(i)) column.cost+=Delta(i).sqrMagnitude;
                    column.cost/=Math.Max(1,points.Length-indices.Count);
                    best=column;
                    benefit=score;
                }
                if (best!=null) yield return best;
            }
        }

        internal static object Solve(JObject args)
        {
            var fit=new Fit(args);
            var before=fit.measured;
            var after=before;
            var changes=new JArray();
            var residual=fit.hits;
            float maxCollateral=0;
            int candidates=0, expansions=0, noShapeResponse=0;
            var poses=args["poses"] as JArray ?? new JArray();
            if (poses.Count>4 || (poses.Count>0 && fit.shell is not SkinnedMeshRenderer))
                throw new ArgumentException("Pose verification requires two skinned layers and at most four offsets.");
            var tests=new JArray();
            if (fit.hits.Count>0 || poses.Count>0)
            {
                var scene=EditorSceneManager.NewPreviewScene();
                var mesh=new Mesh {hideFlags=HideFlags.HideAndDontSave};
                try
                {
                    var rig=poses.Count==0 ? null : new PoseRig(scene);
                    var inner=new Probe(fit.skin,fit.inner,scene,mesh,rig);
                    var outer=new Probe(fit.shell,fit.outer,scene,mesh,rig);
                    var columns=Columns(inner,fit,false).Concat(Columns(outer,fit,true)).ToList();
                    candidates=columns.Count;
                    expansions=columns.Count(c=>c.probe==outer);
                    var responsive=columns.SelectMany(c=>c.entries).Where(v=>v.mm>0).Select(v=>v.row).Distinct().Count();
                    noShapeResponse=fit.hits.Count-responsive;
                    var error=fit.hits.Select(w=>w.normalDepthMm+Contact*1000).ToArray();
                    for (int pass=0;pass<32;pass++)
                    {
                        float movement=0;
                        foreach (var c in columns)
                        {
                            float gradient=-c.cost*c.x-.001f, divisor=c.cost;
                            foreach (var (row,mm) in c.entries)
                            {
                                gradient+=mm*Mathf.Max(0,error[row]);
                                divisor+=mm*mm;
                            }
                            float delta=Mathf.Clamp01(c.x+gradient/divisor)-c.x;
                            c.x+=delta;
                            movement+=Mathf.Abs(delta);
                            foreach (var (row,mm) in c.entries) error[row]-=delta*mm;
                        }
                        if (movement<1e-5f) break;
                    }
                    foreach (var c in columns.Where(c=>c.x>0))
                    {
                        float weight=Mathf.Lerp(c.start,c.bound,c.x);
                        c.probe.skin.SetBlendShapeWeight(c.index,weight);
                        var source=c.probe.skin.sharedMesh;
                        var knots=Enumerable.Range(0,source.GetBlendShapeFrameCount(c.index))
                            .Select(i=>source.GetBlendShapeFrameWeight(c.index,i)).Append(0f).ToArray();
                        changes.Add(new JObject{ ["extrapolated"]=weight<knots.Min() || weight>knots.Max(),
                            ["positiveResponseCount"]=c.entries.Count(v=>v.mm>0), ["rendererPath"]=c.probe==inner?before.innerPath:before.outerPath,
                            ["index"]=c.index, ["shape"]=c.probe.skin.sharedMesh.GetBlendShapeName(c.index),
                            ["from"]=c.start, ["weight"]=weight });
                    }
                    var a=inner.Read();
                    var b=outer.Read();
                    residual=new List<Witness>();
                    after=MeasurePair(before.innerPath,a,before.innerRendererComponentIndex,
                        before.outerPath,b,before.outerRendererComponentIndex,null,fit.skin.transform.rotation,Vector3.up,residual);
                    foreach (var pose in poses)
                    {
                        var joint=DiagnosticViews.Resolve(fit.skin.gameObject.scene,(string)pose["bonePath"]).transform;
                        if (!rig.bones.TryGetValue(joint,out var copy))
                            throw new ArgumentException("Pose bone is outside the two skin hierarchies.");
                        copy.localRotation=joint.localRotation*Quaternion.Euler(DiagnosticViews.Vector(pose["deltaEuler"]));
                        var check=MeasurePair(before.innerPath,inner.Read(),before.innerRendererComponentIndex,
                            before.outerPath,outer.Read(),before.outerRendererComponentIndex,null,fit.skin.transform.rotation,Vector3.up);
                        copy.localRotation=joint.localRotation;
                        tests.Add(JObject.FromObject(new { pose, check.status, check.confirmedProtrudingCount,
                            check.maximumConfirmedDepthMm, check.indeterminateCount }));
                    }
                    var affected=fit.hits.Select(w=>w.innerVertexIndex).ToHashSet();
                    var faces=fit.hits.SelectMany(w=>w.outerTriangleVertexIndices).ToHashSet();
                    for (int i=0;i<a.points.Length;i++) if (!affected.Contains(i)) maxCollateral=Mathf.Max(maxCollateral,(a.points[i]-fit.inner.points[i]).magnitude*1000);
                    for (int i=0;i<b.points.Length;i++) if (!faces.Contains(i)) maxCollateral=Mathf.Max(maxCollateral,(b.points[i]-fit.outer.points[i]).magnitude*1000);
                }
                finally
                {
                    UnityEngine.Object.DestroyImmediate(mesh);
                    EditorSceneManager.ClosePreviewScene(scene);
                }
            }
            var remaining=residual.Select(w=>w.innerVertexIndex).ToHashSet();
            return new { before, after, testedWeights=changes, candidates, outerExpansionCandidates=expansions,
                poseChecks=tests, initialWitnessesWithoutPositiveColumn=noShapeResponse,
                alternatives=new { mask="No visibility test. Mask eligibility unknown.",
                    bone="Dominant weighted joints identify affected clusters only. No bone edit tested.",
                    expansion="Only adjacent outer shape intervals with measured positive aggregate response were considered." },
                maxOffTargetDisplacementMm=maxCollateral,
                unsolvableResidual=residual.Count, scope="Solved in current pose, adjacent intervals only. Optional pose checks remeasure the same weights. Residual counts confirmed crossings, not unknown vertices or a proof of infeasibility. Off-target displacement includes hidden vertices.",
                clusters=fit.clusters.Take(32).Select(c=>new { dominantBone=c.bone, count=c.points.Length, peakMm=c.points[0].normalDepthMm,
                    remaining=c.points.Count(w=>remaining.Contains(w.innerVertexIndex)) }).ToArray(),
                omittedClusters=Math.Max(0,fit.clusters.Count-32) };
        }
    }
}
