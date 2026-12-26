using System;
using System.IO;
using System.Linq;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEngine;
using UnityEngine.SceneManagement;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    [VRCForgeCommand(toolId: "vrc_capture_views", Access = VRCForgeCommandAccess.ReadOnly,
        Summary = "When to use: capture ordered offscreen camera views, collider bounds, lighting or measured mesh crossings. When NOT to use: never hide renderers or edit a scene. Negative example: a picture cannot prove mesh clearance.")]
    public static class DiagnosticViews
    {
        public class Parameters
        {
            [VRCForgeInput("Exact active scene asset path.")] public string scenePath { get; set; }
            [VRCForgeInput("Ordered position/target vectors in world metres. Optional diagnostic: colliders or lighting.", IsRequired = false)] public JArray views { get; set; }
            [VRCForgeInput("Exact inner skin for automatic measured close-ups.", IsRequired = false)] public string innerPath { get; set; }
            [VRCForgeInput("Exact outer surface for automatic close-ups.", IsRequired = false)] public string outerPath { get; set; }
        }

        internal static Scene Scene(string path)
        {
            var scene = SceneManager.GetActiveScene();
            if (string.IsNullOrEmpty(path) || scene.path != path || !scene.isLoaded)
                throw new ArgumentException("Expected the exact saved active scene.");
            return scene;
        }

        internal static GameObject Resolve(Scene scene, string path)
        {
            var parts = (path ?? "").Split('/');
            var hits = scene.GetRootGameObjects().Where(o => o.name == parts[0]).Select(o => o.transform);
            foreach (var part in parts.Skip(1))
                hits = hits.SelectMany(t => t.Cast<Transform>()).Where(t => t.name == part);
            var found = hits.Take(2).ToArray();
            if (found.Length != 1) throw new ArgumentException("Expected a unique scene object: " + path);
            return found[0].gameObject;
        }

        internal static Vector3 Vector(JToken token)
        {
            if (token is not JArray v || v.Count != 3 || v.Any(x => (x.Type != JTokenType.Float && x.Type != JTokenType.Integer)
                || float.IsNaN((float)x) || float.IsInfinity((float)x))) throw new ArgumentException("Expected three finite numbers.");
            return new Vector3((float)v[0], (float)v[1], (float)v[2]);
        }

        internal static JArray XYZ(Vector3 v) => new JArray(v.x, v.y, v.z);

        internal static JObject Begin(string scenePath, string id)
        {
            Scene(scenePath);
            if (!Guid.TryParseExact(id, "N", out _)) throw new ArgumentException("Invalid observation id.");
            return new JObject { ["jobId"] = id, ["scenePath"] = scenePath, ["frames"] = new JArray(),
                ["width"] = 512, ["height"] = 512, ["truncated"] = false };
        }

        internal static void Capture(JObject result, JObject view, int sample, int viewIndex, Action<Camera,Texture2D> overlay = null)
        {
            var scene = Scene((string)result["scenePath"]);
            var position = Vector(view["position"]);
            var direction = Vector(view["target"]) - position;
            if (direction.sqrMagnitude < 1e-10f) throw new ArgumentException("Camera and target coincide.");
            var frames = (JArray)result["frames"];
            var root = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                "VRCForge/agentic-app/artifacts/dashboard/latest/runtime-observations", (string)result["jobId"]);
            for (var directory=new DirectoryInfo(root); directory!=null && directory.Parent!=null; directory=directory.Parent)
                if (directory.Exists && (directory.Attributes & FileAttributes.ReparsePoint)!=0)
                    throw new IOException("Observation artifacts cannot traverse links.");
            if (frames.Count == 0 && Directory.Exists(root)) throw new IOException("Artifact directory already exists.");
            var go = new GameObject("Observation camera") { hideFlags = HideFlags.HideAndDontSave };
            var previous = RenderTexture.active;
            RenderTexture rt = null;
            Texture2D image = null;
            try
            {
                var camera = go.AddComponent<Camera>();
                camera.enabled = false;
                camera.scene = scene;
                camera.transform.SetPositionAndRotation(position, Quaternion.LookRotation(direction,
                    Vector3.Cross(direction.normalized, Vector3.up).sqrMagnitude < 1e-6f ? Vector3.forward : Vector3.up));
                camera.nearClipPlane = .001f;
                camera.fieldOfView = 50;
                camera.clearFlags = CameraClearFlags.SolidColor;
                camera.backgroundColor = Color.gray;
                rt = RenderTexture.GetTemporary(512, 512, 24);
                camera.targetTexture = rt;
                camera.Render();
                RenderTexture.active = rt;
                image = new Texture2D(512, 512, TextureFormat.RGB24, false);
                image.ReadPixels(new Rect(0,0,512,512),0,0);
                var frame = new JObject { ["sampleIndex"] = sample, ["viewIndex"] = viewIndex,
                    ["camera"] = view, ["unityFrame"] = Time.frameCount, ["actualElapsedSeconds"] = EditorApplication.timeSinceStartup };
                if ((string)view["diagnostic"] == "colliders" || (string)view["diagnostic"] == "lighting")
                    Annotate(scene, camera, image, frame, (string)view["diagnostic"] == "colliders");
                overlay?.Invoke(camera, image);
                image.Apply();
                var bytes = image.EncodeToPNG();
                Directory.CreateDirectory(root);
                var file = Path.Combine(root, frames.Count.ToString("D3") + ".png");
                using (var stream = new FileStream(file, FileMode.CreateNew, FileAccess.Write, FileShare.None))
                    stream.Write(bytes, 0, bytes.Length);
                frame["imagePath"] = file;
                frame["sha256"] = RuntimeObservation.Digest(bytes);
                frames.Add(frame);
            }
            finally
            {
                RenderTexture.active = previous;
                UnityEngine.Object.DestroyImmediate(go);
                if (rt) RenderTexture.ReleaseTemporary(rt);
                if (image) UnityEngine.Object.DestroyImmediate(image);
            }
        }

        private static void Annotate(Scene scene, Camera camera, Texture2D image, JObject frame, bool collision)
        {
            int total = 0, drawn = 0;
            foreach (var root in scene.GetRootGameObjects())
            {
                if (collision)
                {
                    foreach (var c in root.GetComponentsInChildren<Collider>(true))
                    {
                        total++;
                        if (c.enabled && c.gameObject.activeInHierarchy && Box(c.bounds, c.isTrigger ? Color.yellow : Color.cyan)) drawn++;
                    }
                }
                else foreach (var r in root.GetComponentsInChildren<Renderer>(true))
                {
                    total++;
                    if (r.enabled && r.gameObject.activeInHierarchy && Box(r.bounds, r.lightmapIndex >= 0 && r.lightmapIndex < LightmapSettings.lightmaps.Length ? Color.green : Color.magenta)) drawn++;
                }
            }
            frame["legend"] = collision ? "Projected bounds only: cyan collider, yellow trigger" : "Projected bounds: green assigned lightmap, magenta no assigned map";
            frame["drawn"] = drawn;
            frame["notDrawn"] = total - drawn;
            bool Box(Bounds b, Color color)
            {
                var lo = new Vector2(512,512);
                var hi = Vector2.zero;
                for (int i=0; i<8; i++)
                {
                    var v = camera.WorldToScreenPoint(b.center + Vector3.Scale(b.extents,
                        new Vector3((i&1)==0?-1:1,(i&2)==0?-1:1,(i&4)==0?-1:1)));
                    if (v.z < camera.nearClipPlane) return false;
                    lo = Vector2.Min(lo,v);
                    hi = Vector2.Max(hi,v);
                }
                if (lo.x > hi.x || lo.y > hi.y) return false;
                int l=(int)lo.x, r=Math.Min(511,(int)hi.x), t=Math.Min(511,(int)hi.y), bottom=(int)lo.y;
                for (int x=l;x<=r;x++) { image.SetPixel(x,bottom,color); image.SetPixel(x,t,color); }
                for (int y=bottom;y<=t;y++) { image.SetPixel(l,y,color); image.SetPixel(r,y,color); }
                return true;
            }
        }

        public static object HandleCommand(JObject args)
        {
            var result = Begin((string)args["scenePath"], Guid.NewGuid().ToString("N"));
            var views = args["views"] as JArray ?? new JArray();
            if (views.Count > 16 || (views.Count == 0 && args["innerPath"] == null)) throw new ArgumentException("Supply 1–16 cameras or a mesh pair.");
            int index = 0;
            foreach (JObject view in views) Capture(result,view,0,index++);
            if (args["innerPath"] != null) SkinnedMeshLayerFit.Closeups(result,args,16-index);
            result["coverage"] = "Requested frusta only. Projected annotations do not establish visibility or clearance.";
            return VRCForgeToolResult.Completed("Offscreen observations.",result);
        }
    }
}
