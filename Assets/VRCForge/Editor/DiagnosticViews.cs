using System;
using System.Collections.Generic;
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
            [VRCForgeInput("Exact active scene asset path. Defaults to the active scene.", IsRequired = false)] public string scenePath { get; set; }
            [VRCForgeInput("Exact avatar hierarchy path for automatic full, upper and lower captures.", IsRequired = false)] public string avatarPath { get; set; }
            [VRCForgeInput("Capture width; avatar triptychs default to 960 and manual/mesh views to 512.", IsRequired = false)] public int? width { get; set; }
            [VRCForgeInput("Capture height; avatar triptychs default to 1280 and manual/mesh views to 512.", IsRequired = false)] public int? height { get; set; }
            [VRCForgeInput("Ordered position/target vectors in world metres. Optional fieldOfView (1–179 vertical degrees) and diagnostic (colliders or lighting).", IsRequired = false)] public JArray views { get; set; }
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

        internal static T ResolveDescriptor<T>(IEnumerable<T> descriptors, string avatarPath) where T : Component
        {
            var requested = avatarPath ?? "";
            var path = ComponentCrudCore.NormalizePath(requested);
            var matches = descriptors.Where(item => requested.Length == 0 ||
                (path.Length != 0 && ComponentCrudCore.GetHierarchyPath(item.transform) == path)).Take(2).ToArray();
            if (matches.Length != 1)
                throw new InvalidOperationException(matches.Length == 0
                    ? $"Avatar descriptor not found: {avatarPath}"
                    : $"Avatar descriptor is ambiguous: {avatarPath}. Provide a unique hierarchy path.");
            var target = matches[0];
            if (requested.Length != 0 && Resolve(target.gameObject.scene, path) != target.gameObject)
                throw new InvalidOperationException($"Avatar hierarchy does not identify the descriptor: {avatarPath}");
            return target;
        }

        internal static GameObject Resolve(Scene scene, string path)
        {
            var parts = ComponentCrudCore.NormalizePath(path).Split('/');
            if (parts.Any(string.IsNullOrEmpty)) throw new ArgumentException("Expected a full hierarchy path.");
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

        internal sealed class ProjectionEvidence
        {
            internal string Region;
            internal Quaternion Rotation;
            internal Bounds Bounds;
            internal bool? IncludesFeet;
            internal string FramingBasis;

            internal void Describe(JObject image, Camera camera)
            {
                var verified = ProjectionFits(camera, this);
                image["viewRegion"] = Region;
                image["framingBasis"] = FramingBasis;
                image["projectionVerified"] = verified;
                if (Region == "lower")
                    image["includesFeet"] = IncludesFeet.HasValue ? new JValue(verified && IncludesFeet.Value) : JValue.CreateNull();
            }
        }

        internal static void ValidateDimensions(int width, int height)
        {
            if (width < 128 || height < 128 || width > RuntimeObservation.MaxObservationEdge || height > RuntimeObservation.MaxObservationEdge)
                throw new ArgumentException("Capture dimensions must be 128–2048 pixels per edge.");
        }

        internal static JObject Begin(string scenePath, string id, int width = 512, int height = 512)
        {
            Scene(scenePath);
            if (!Guid.TryParseExact(id, "N", out _)) throw new ArgumentException("Invalid observation id.");
            ValidateDimensions(width, height);
            return new JObject { ["jobId"] = id, ["scenePath"] = scenePath, ["frames"] = new JArray(),
                ["width"] = width, ["height"] = height, ["truncated"] = false };
        }

        internal static void Capture(JObject result, JObject view, int sample, int viewIndex, Action<Camera,Texture2D> overlay = null)
            => Capture(result, view, sample, viewIndex, overlay, null);

        private static void Capture(JObject result, JObject view, int sample, int viewIndex,
            Action<Camera,Texture2D> overlay, ProjectionEvidence evidence)
        {
            var scene = Scene((string)result["scenePath"]);
            var position = Vector(view["position"]);
            var direction = Vector(view["target"]) - position;
            if (direction.sqrMagnitude < 1e-10f) throw new ArgumentException("Camera and target coincide.");
            var width = (int)result["width"];
            var height = (int)result["height"];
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
                camera.transform.SetPositionAndRotation(position, evidence != null ? evidence.Rotation : Quaternion.LookRotation(direction,
                    Vector3.Cross(direction.normalized, Vector3.up).sqrMagnitude < 1e-6f ? Vector3.forward : Vector3.up));
                camera.nearClipPlane = .001f;
                camera.aspect = width / (float)height;
                if (evidence != null)
                {
                    camera.orthographic = true;
                    camera.orthographicSize = view.Value<float>("orthographicSize");
                    camera.farClipPlane = evidence.Bounds.size.z + 2f;
                }
                else
                {
                    var fov = view.Value<float?>("fieldOfView") ?? 50f;
                    if (!(fov >= 1f && fov <= 179f)) throw new ArgumentException("Expected a vertical field of view of 1–179 degrees.");
                    camera.fieldOfView = fov;
                }
                camera.clearFlags = CameraClearFlags.SolidColor;
                camera.backgroundColor = Color.gray;
                rt = RenderTexture.GetTemporary(width, height, 24);
                camera.targetTexture = rt;
                camera.Render();
                RenderTexture.active = rt;
                image = new Texture2D(width, height, TextureFormat.RGB24, false);
                image.ReadPixels(new Rect(0,0,width,height),0,0);
                var frame = new JObject { ["sampleIndex"] = sample, ["viewIndex"] = viewIndex,
                    ["camera"] = view.DeepClone(), ["unityFrame"] = Time.frameCount, ["actualElapsedSeconds"] = EditorApplication.timeSinceStartup };
                evidence?.Describe(frame, camera);
                if ((string)view["diagnostic"] == "colliders" || (string)view["diagnostic"] == "lighting")
                    Annotate(scene, camera, image, frame, (string)view["diagnostic"] == "colliders", width, height);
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

        private static void ReadRuntimeEvidence(JObject result, string avatarPath)
        {
            if (!EditorApplication.isPlaying) return;
            result["poseStable"] = false;
            var values = new JObject();
            result["parameterReadback"] = values;
            try
            {
                GestureManagerRuntimeBridge.ReadBindings(avatarPath, new GestureManagerRuntimeBridge.BindingFacts(), out var matches);
                if (matches.Length != 1) return;
                var binding = matches[0];
                var animator = RuntimeObservation.PublicMember(binding.Module, "AvatarAnimator") as Animator;
                if (!animator || !animator.isActiveAndEnabled || animator.gameObject != binding.Avatar) return;
                // Controllers returns only valid non-empty layers for this animator.
                // All three renders run in the same synchronous editor callback.
                var controllers = RuntimeObservation.Controllers(animator);
                foreach (var controller in controllers)
                    for (int i = 0; i < controller.GetLayerCount(); i++)
                        if (controller.IsInTransition(i)) return;
                foreach (var name in GestureManagerRuntimeBridge.UserParameterNames(binding))
                    if (GestureManagerRuntimeBridge.TryReadParameter(binding, name, out _, out var value, out _)
                        && !float.IsNaN(value) && !float.IsInfinity(value))
                        values[name] = value;
                result["poseStable"] = true;
            }
            catch (Exception ex)
            {
                // The pictures remain useful even when a runtime pose cannot be certified.
                result["parameterReadbackError"] = ex.GetType().Name;
            }
        }

        private static void CaptureAvatar(JObject result, Transform avatar, int width, int height)
        {
            AvatarViews(avatar, width, height, (view, evidence) =>
                Capture(result, view, 0, ((JArray)result["frames"]).Count, null, evidence));
        }

        internal static void AvatarViews(Transform avatar, int width, int height, Action<JObject, ProjectionEvidence> take)
        {
            // Bake once. Measure each region in the camera's own axes so arms need not
            // make the lower-body picture as wide as the full pose.
            var points = new List<Vector3>();
            foreach (var renderer in avatar.GetComponentsInChildren<Renderer>())
                if (renderer is MeshRenderer || renderer is SkinnedMeshRenderer)
                    SceneViewCaptureTool.TryFramingBounds(renderer, out _, points);
            if (points.Count == 0) throw new ArgumentException("The requested avatar has no visible mesh geometry.");
            var rotation = SceneViewCaptureTool.CaptureRotation(avatar);
            var inverse = Quaternion.Inverse(rotation);
            var full = new Bounds(inverse * points[0], Vector3.zero);
            for (int i = 0; i < points.Count; i++)
            {
                points[i] = inverse * points[i];
                full.Encapsulate(points[i]);
            }
            var animator = avatar.GetComponent<Animator>();
            Transform Bone(HumanBodyBones bone) => animator && animator.avatar && animator.avatar.isValid && animator.isHuman
                ? animator.GetBoneTransform(bone) : null;
            var hips = Bone(HumanBodyBones.Hips);
            var left = Bone(HumanBodyBones.LeftFoot);
            var right = Bone(HumanBodyBones.RightFoot);
            // Assign projected points to the nearer part of the posed skeleton.
            // The upper arm starts at the shoulder, the lower arm at the elbow.
            // A high hand must not become the top of the head in the torso view.
            Vector2[] Anchors(params Transform[] bones) =>
                bones.Where(b => b).Select(b => (Vector2)(inverse * b.position)).ToArray();
            var torso = Anchors(hips, Bone(HumanBodyBones.Head),
                Bone(HumanBodyBones.LeftUpperArm), Bone(HumanBodyBones.RightUpperArm));
            var arms = Anchors(Bone(HumanBodyBones.LeftLowerArm), Bone(HumanBodyBones.RightLowerArm),
                Bone(HumanBodyBones.LeftHand), Bone(HumanBodyBones.RightHand));
            var waist = hips ? inverse * hips.position : full.center;
            var overlap = full.size.y * .05f;
            waist.y = Mathf.Clamp(waist.y, full.min.y, full.max.y);
            var upper = new Bounds(waist, Vector3.zero);
            var lower = new Bounds(waist, Vector3.zero);
            // Without a Humanoid rig use the central portrait spanning waist to crown.
            var halfWidth = (full.max.y - waist.y + overlap) * width / (2f * height);
            foreach (var point in points)
            {
                if (point.y <= waist.y + overlap) lower.Encapsulate(point);
                if (point.y < waist.y - overlap) continue;
                bool inTorso = arms.Length > 0 && torso.Length > 0
                    ? NearestSquared(point, torso) <= NearestSquared(point, arms)
                    : Mathf.Abs(point.x - waist.x) <= halfWidth;
                if (inTorso) upper.Encapsulate(point);
            }
            bool? feet = left && right
                ? lower.Contains(inverse * left.position) && lower.Contains(inverse * right.position)
                : (bool?)null;
            Take("full", full);
            Take("upper", upper);
            Take("lower", lower);

            void Take(string region, Bounds bounds)
            {
                var target = rotation * bounds.center;
                var distance = bounds.extents.z + 1f;
                var position = target - rotation * Vector3.forward * distance;
                var size = Mathf.Max(bounds.extents.y, bounds.extents.x * height / width) / .90f;
                if (!(size > 0) || float.IsInfinity(size))
                    throw new ArgumentException("The projected subject has no finite extent.");
                var view = new JObject { ["position"] = XYZ(position), ["target"] = XYZ(target),
                    ["orthographicSize"] = size };
                take(view, new ProjectionEvidence
                {
                    Region = region, Rotation = rotation, Bounds = bounds, IncludesFeet = feet,
                    FramingBasis = hips ? "humanoid_bones_and_geometry" : "visible_geometry"
                });
            }
        }

        private static float NearestSquared(Vector2 point, Vector2[] anchors)
        {
            var distance = float.PositiveInfinity;
            foreach (var anchor in anchors)
                distance = Mathf.Min(distance, (point - anchor).sqrMagnitude);
            return distance;
        }

        internal static bool ProjectionFits(Camera camera, ProjectionEvidence evidence)
        {
            // For this aligned orthographic projection the two opposite corners give
            // the complete viewport and depth extrema, including shoe geometry.
            var a = camera.WorldToViewportPoint(evidence.Rotation * evidence.Bounds.min);
            var b = camera.WorldToViewportPoint(evidence.Rotation * evidence.Bounds.max);
            return a.z >= camera.nearClipPlane && b.z <= camera.farClipPlane
                && a.x >= .049f && a.y >= .049f && b.x <= .951f && b.y <= .951f;
        }

        private static void Annotate(Scene scene, Camera camera, Texture2D image, JObject frame, bool collision, int width, int height)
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
                var lo = new Vector2(width,height);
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
                int l=Math.Max(0,(int)lo.x), r=Math.Min(width-1,(int)hi.x), t=Math.Min(height-1,(int)hi.y), bottom=Math.Max(0,(int)lo.y);
                if (l > r || bottom > t) return false;
                for (int x=l;x<=r;x++) { image.SetPixel(x,bottom,color); image.SetPixel(x,t,color); }
                for (int y=bottom;y<=t;y++) { image.SetPixel(l,y,color); image.SetPixel(r,y,color); }
                return true;
            }
        }

        public static object HandleCommand(JObject args)
        {
            var views = args["views"] as JArray ?? new JArray();
            var avatarPath = args.Value<string>("avatarPath") ?? string.Empty;
            var automaticTriptych = views.Count == 0 && !string.IsNullOrEmpty(avatarPath);
            var scenePath = args.Value<string>("scenePath");
            if (string.IsNullOrWhiteSpace(scenePath)) scenePath = SceneManager.GetActiveScene().path;
            var width = args["width"] == null ? automaticTriptych ? 960 : 512 : args.Value<int>("width");
            var height = args["height"] == null ? automaticTriptych ? 1280 : 512 : args.Value<int>("height");
            var result = Begin(scenePath, Guid.NewGuid().ToString("N"), width, height);
            if (!string.IsNullOrEmpty(avatarPath))
            {
                var avatar = Resolve(Scene(scenePath), avatarPath).transform;
                avatarPath = ComponentCrudCore.GetHierarchyPath(avatar);
                result["avatarPath"] = avatarPath;
                ReadRuntimeEvidence(result, avatarPath);
                if (automaticTriptych) CaptureAvatar(result, avatar, width, height);
            }
            if (views.Count > 16 || (views.Count == 0 && !automaticTriptych && args["innerPath"] == null))
                throw new ArgumentException("Supply 1–16 cameras, an avatar path for automatic full/upper/lower captures, or a mesh pair.");
            int index = 0;
            foreach (JObject view in views) Capture(result, view, 0, index++);
            if (args["innerPath"] != null)
                SkinnedMeshLayerFit.Closeups(result, args, 16 - ((JArray)result["frames"]).Count);
            result["coverage"] = "Requested frusta only. Projected annotations do not establish visibility or clearance.";
            return VRCForgeToolResult.Completed("Offscreen observations.",result);
        }
    }
}
