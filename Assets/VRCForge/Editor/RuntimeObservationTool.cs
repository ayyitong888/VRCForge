using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Security.Cryptography;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEngine;
using UnityEngine.Animations;
using UnityEngine.Playables;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    [InitializeOnLoad]
    internal static class RuntimeObservation
    {
        internal const int MaxFrames = 32;
        internal const int MaxObservationEdge = 2048;
        internal const long MaxObservationPixelSamples = 24L * 1024 * 1024 / 3;
        internal static readonly Dictionary<string, Job> Jobs = new Dictionary<string, Job>();
        private static volatile Job active;
        internal static bool HasActiveWrite => active != null;
        static RuntimeObservation()
        {
            // The authenticated stop route has already matched the owning session and turn.
            // Signal only; the Editor thread owns restoration and resource disposal.
            BuildTestJobs.Register(RuntimeObservationStartTool.ToolName, id =>
            {
                var job = active;
                return job?.Batch != null && (job.Series?[0].Id ?? job.Id) == id && job.Batch.Stop.Request();
            }, _ => null);
        }
        private static void Reload() => Interrupt("assembly_reload");
        private static void Quit() => active?.Finish("editor_quitting");
        private static void PlayChanged(PlayModeStateChange state)
        {
            if (state == PlayModeStateChange.ExitingPlayMode) Interrupt("play_mode_ended");
        }
        private static void ReleaseOwner()
        {
            EditorApplication.update -= Watch;
            EditorApplication.playModeStateChanged -= PlayChanged;
            EditorApplication.quitting -= Quit;
            AssemblyReloadEvents.beforeAssemblyReload -= Reload;
            active = null;
        }
        internal const string InterruptedKey = "VRCForge.RuntimeObservation.Interrupted";
        private static void Interrupt(string reason)
        {
            var job = active;
            if (job == null) return;
            job.Finish(reason);
            if (job.Batch != null) SessionState.SetString(InterruptedKey, (job.Series?[0] ?? job).Result(-1).ToString(Newtonsoft.Json.Formatting.None));
        }
        private static void Watch()
        {
            if (active != null)
            {
                active.RecordWatch();
            }
        }
        internal static object PublicMember(object value, string name)
        {
            if (value == null) return null;
            var type = value.GetType();
            return type.GetProperty(name, BindingFlags.Public | BindingFlags.Instance)?.GetValue(value)
                ?? type.GetField(name, BindingFlags.Public | BindingFlags.Instance)?.GetValue(value);
        }
        internal static void ValidateLimits(double duration, int frames, int width, int height, bool batch = false)
        {
            if (double.IsNaN(duration) || double.IsInfinity(duration) || duration < .1 || duration > 10 || frames < (batch ? 1 : 2) || frames > MaxFrames
                || width < 128 || height < 128 || width > MaxObservationEdge || height > MaxObservationEdge
                || (long)(frames + 1) * width * height > MaxObservationPixelSamples)
                throw new ArgumentException("Observation requires 0.1–10 seconds, 2–32 frames, 128–2048 pixels per edge, and at most 24 MiB raw pixels.");
        }
        internal static int DueIndex(double elapsed, double duration, int frames)
        {
            return Math.Min(frames - 1, (int)Math.Floor(elapsed / (duration / (frames - 1))));
        }
        internal static string Digest(byte[] bytes)
        {
            using (var hash = SHA256.Create()) return BitConverter.ToString(hash.ComputeHash(bytes)).Replace("-", "").ToLowerInvariant();
        }
        private static string CoreIdentity()
        {
            var descriptor = JObject.Parse(File.ReadAllText(Path.Combine(Path.GetDirectoryName(Application.dataPath), "Library/VRCForge/mcp-core.json")));
            return string.Join("|", new[] { "projectId", "instanceId", "processId", "processStartTime" }.Select(key => descriptor[key]?.ToString() ?? ""));
        }
        internal static List<AnimatorControllerPlayable> Controllers(Animator animator)
        {
            var graphs = UnityEditor.Playables.Utility.GetAllGraphs();
            var found = new List<AnimatorControllerPlayable>();
            var visited = new HashSet<Playable>();
            var queue = new Queue<Playable>();
            foreach (var graph in graphs)
            {
                if (!graph.IsValid()) continue;
                for (int i = 0; i < graph.GetOutputCount(); i++)
                {
                    var output = graph.GetOutput(i);
                    if (output.GetPlayableOutputType() == typeof(AnimationPlayableOutput)
                        && ((AnimationPlayableOutput)output).GetTarget() == animator) queue.Enqueue(output.GetSourcePlayable());
                }
            }
            while (queue.Count > 0)
            {
                var value = queue.Dequeue();
                if (!value.IsValid() || !visited.Add(value)) continue;
                if (value.GetPlayableType() == typeof(AnimatorControllerPlayable))
                {
                    var controller = (AnimatorControllerPlayable)value;
                    if (controller.GetLayerCount() > 0) found.Add(controller);
                    // Its layers expose the required state evidence. Internal clip/mixer
                    // inputs do not represent additional controller branches; keep walking
                    // the queued sibling branches targeting this same Animator instead.
                    continue;
                }
                for (int i = 0; i < value.GetInputCount(); i++) queue.Enqueue(value.GetInput(i));
            }
            if (found.Count == 0)
                throw new InvalidOperationException("No running AnimatorControllerPlayable layers target the GM AvatarAnimator: controllerCount=0, visitedNodeCount=" + visited.Count + ".");
            return found;
        }
        internal static JObject ClipSnapshot(AnimatorClipInfo[] infos)
        {
            var clips = new JArray();
            for (int i = 0; i < infos.Length; i++)
            {
                var clip = infos[i].clip;
                var path = clip ? AssetDatabase.GetAssetPath(clip) : "";
                clips.Add(new JObject { ["name"] = clip ? clip.name : "", ["weight"] = infos[i].weight,
                    ["assetPath"] = path, ["assetGuid"] = string.IsNullOrEmpty(path) ? "" : AssetDatabase.AssetPathToGUID(path),
                    ["assetIdentity"] = !clip ? "missing_clip" : string.IsNullOrEmpty(path) ? "runtime_no_asset" : "asset" });
            }
            return new JObject { ["clips"] = clips, ["totalCount"] = infos.Length };
        }
        internal static void PageDetails(JObject result, int page)
        {
            bool more = false;
            foreach (var field in ((JArray)result["frames"]).Descendants().OfType<JProperty>().ToArray())
            {
                if (!(field.Value is JArray entries)) continue;
                int size;
                switch (field.Name)
                {
                    case "clips": size = 16; break;
                    case "messages": size = 8; break;
                    case "keywords": size = 128; break;
                    case "passes": size = 32; break;
                    default: continue;
                }
                var offset = (int)Math.Min(entries.Count, (long)page * size);
                var remaining = entries.Count - offset > size;
                var owner = (JObject)field.Parent;
                field.Value = new JArray(entries.Skip(offset).Take(size));
                owner[field.Name == "clips" ? "truncated" : field.Name + "Truncated"] = remaining;
                more |= remaining;
            }
            // All sample rows are present. Only nested metadata has another page.
            result["truncated"] ??= false;
            result["detailTruncated"] = result["hasMore"] = more;
            if (more) result["nextRequest"] = new JObject { ["tool"] = "vrcforge_get_runtime_observation",
                ["arguments"] = new JObject { ["jobId"] = result["jobId"], ["avatarPath"] = result["avatarPath"],
                    ["detailPage"] = page + 1, ["stateDetail"] = "inline" } };
        }

        internal static object Start(JObject args)
        {
            Job job = null;
            try
            {
                if (active != null) throw new InvalidOperationException("An observation job is already running; query its status.");
                if (!EditorApplication.isPlaying) throw new InvalidOperationException("Play Mode is required.");
                var stop = (args["stateBatch"] as JObject)?.Annotation<BatchStop>() ?? new BatchStop();
                if (stop.Requested) return CancelledBeforeTrigger();
                var path = args.Value<string>("avatarPath") ?? "";
                if (string.IsNullOrWhiteSpace(path) || path != path.Trim())
                    throw new ArgumentException("Use the exact Avatar path without leading or trailing whitespace.");
                var facts = new GestureManagerRuntimeBridge.BindingFacts();
                GestureManagerRuntimeBridge.ReadBindings(path, facts, out var matches);
                if (facts.targetManagerCount != 1)
                    return VRCForgeToolResult.RejectedBeforeMutation("runtime_observation_rejected",
                        $"Expected one active GM binding for '{path}', found {facts.targetManagerCount} ({facts.bindingState}).",
                        "runtime_observation", "preflight", details: facts);
                var manager = matches[0];
                var avatar = PublicMember(manager.Module, "Avatar") as GameObject;
                var animator = PublicMember(manager.Module, "AvatarAnimator") as Animator;
                if (!avatar || !animator || animator.gameObject != avatar || !animator.isActiveAndEnabled)
                    throw new InvalidOperationException("GM does not expose an active AvatarAnimator on its actual Avatar instance.");
                var controllers = Controllers(animator);
                var identity = CoreIdentity();
                var probes = PrepareRendererProbes(args["rendererProbes"], avatar, path);
                Job Prepare(JObject input)
                {
                    if (input.Value<string>("avatarPath") != path)
                        throw new ArgumentException("All observation tasks require the bound Avatar.");
                    return PrepareJob(input, manager, avatar, animator, controllers, probes, stop, identity);
                }
                job = Prepare(args);
                if (job.Batch?.StateIndices != null)
                {
                    var tasks = args["observationTasks"] as JArray ?? new JArray();
                    if (tasks.Count >= 8) throw new ArgumentException("At most eight live observation tasks.");
                    var series = new[] { job }.Concat(tasks.Cast<JObject>().Select(Prepare)).ToArray();
                    if (series.Any(item => item.Batch?.StateIndices == null) || series.Select(item => item.Id).Distinct().Count() != series.Length)
                        throw new ArgumentException("Expected distinct paired observation tasks.");
                    for (int i = 0; i < series.Length; i++)
                    {
                        series[i].Series = series;
                        series[i].TaskIndex = i;
                    }
                }
                if (stop.Requested) return CancelledBeforeTrigger();
                job.Begin();
                if (!job.Started) return CancelledBeforeTrigger();
                return VRCForgeToolResult.Completed(job.Done ? "Runtime observation stopped." :
                    "Runtime observation started; query the bound job until terminal.", job.Result());
            }
            catch (Exception exception)
            {
                job?.Finish(exception.Message);
                if (job?.Started == true) return VRCForgeToolResult.Completed("Runtime observation stopped.", job.Result());
                return VRCForgeToolResult.RejectedBeforeMutation("runtime_observation_rejected", exception.Message, "runtime_observation", "preflight", exception: exception);
            }
        }
        private static Job PrepareJob(JObject args, GestureManagerRuntimeBridge.ManagerBinding manager,
            GameObject avatar, Animator animator, List<AnimatorControllerPlayable> controllers, List<RendererProbe> probes, BatchStop stop, string identity)
        {
            var duration = args.Value<double>("durationSeconds");
            var delay = args.Value<double?>("settleDelaySeconds") ?? 1.1;
            if (!(delay > 0 && delay <= 10) || args["settleDelaySeconds"] != null && args["stateBatch"]?["stateIndices"] == null)
                throw new ArgumentException("settleDelaySeconds requires paired states and a delay in (0, 10].");
            var width = args.Value<int>("width"); var height = args.Value<int>("height");
            var batch = args["stateBatch"] as JObject;
            if (args["stateBatch"] != null && batch == null) throw new ArgumentException("stateBatch must be an object.");
            if (args["parameterSteps"] != null && !(args["parameterSteps"] is JArray)) throw new ArgumentException("parameterSteps must be an array.");
            var stepTokens = args["parameterSteps"] as JArray ?? new JArray();
            var count = batch == null ? args.Value<int>("frameCount") : (stepTokens.Count + 1) * (batch["stateIndices"] == null ? 1 : 2);
            ValidateLimits(duration, count, width, height, batch != null);
            var name = args.Value<string>("parameterName") ?? "";
            if (!GestureManagerRuntimeBridge.TryReadParameter(manager, name, out var parameter, out var before, out var initialType)) throw new ArgumentException("The exact existing GM parameter was not found.");
            var requested = args.Value<float>("value");
            if (float.IsNaN(requested) || float.IsInfinity(requested)) throw new ArgumentException("Parameter value must be finite.");
            var steps = new List<ParameterStep>(); double previousStepTime = -1;
            foreach (var token in stepTokens)
            {
                var step = token as JObject;
                if (step == null || step.Properties().Select(property => property.Name).Except(new[] { "timeSeconds", "parameterName", "value" }).Any()
                    || new[] { "timeSeconds", "parameterName", "value" }.Any(key => step[key] == null)
                    || !new[] { JTokenType.Integer, JTokenType.Float }.Contains(step["timeSeconds"].Type)
                    || step["parameterName"].Type != JTokenType.String
                    || !new[] { JTokenType.Integer, JTokenType.Float }.Contains(step["value"].Type))
                    throw new ArgumentException("Each parameter step requires exactly timeSeconds, parameterName, and value.");
                var time = step.Value<double>("timeSeconds"); var stepName = step.Value<string>("parameterName") ?? ""; var stepValue = step.Value<float>("value");
                if (double.IsNaN(time) || double.IsInfinity(time) || time < 0 || time > duration || time <= previousStepTime || string.IsNullOrWhiteSpace(stepName)
                    || float.IsNaN(stepValue) || float.IsInfinity(stepValue)) throw new ArgumentException("parameterSteps must be finite, in range, and strictly increasing.");
                if (!GestureManagerRuntimeBridge.TryReadParameter(manager, stepName, out var stepParameter, out var initial, out var stepType))
                    throw new ArgumentException("The exact existing GM parameter was not found: " + stepName);
                if (!ValidStepValue(stepType, stepValue)) throw new ArgumentException("parameterSteps value does not match parameter type: " + stepName);
                steps.Add(new ParameterStep { TimeSeconds = time, Name = stepName, Value = stepValue, Parameter = stepParameter, Type = stepType, Initial = initial });
                previousStepTime = time;
            }
            var id = args.Value<string>("jobId") ?? "";
            if (!Guid.TryParseExact(id, "N", out _) || Jobs.ContainsKey(id)) throw new ArgumentException("Observation job identity is invalid or already used.");
            var root = Path.GetFullPath(Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "VRCForge/agentic-app/artifacts/dashboard/latest/runtime-observations"));
            var output = Path.GetFullPath(args.Value<string>("outputDirectory") ?? "");
            if (!string.Equals(output, Path.Combine(root, id), StringComparison.OrdinalIgnoreCase)) throw new ArgumentException("Only the exact managed observation artifact directory is allowed.");
            if (Directory.Exists(output) || File.Exists(output)) throw new IOException("Observation artifact destination already exists.");
            var primary = batch?["primaryRegion"] != null ? (Vector3.zero, Quaternion.identity, 60f) : View(args);
            var job = new Job { Primary = primary, Id = id, Manager = manager, Avatar = avatar, Animator = animator, Controllers = controllers,
                Parameter = parameter, ParameterName = name, Requested = requested, Before = before, Steps = steps, Probes = probes,
                Duration = duration, SettleDelaySeconds = delay, Count = count, Width = width, Height = height, Output = output, Identity = identity,
                AvatarId = avatar.GetInstanceID(), AnimatorId = animator.GetInstanceID(), ScenePath = avatar.scene.path };
            if (batch != null) job.Batch = new StateBatch(job, batch, primary, initialType, stop);
            return job;
        }

        private static VRCForgeToolResult CancelledBeforeTrigger() =>
            VRCForgeToolResult.RejectedBeforeMutation("cancelled_by_user", "Runtime observation cancelled before the first parameter write.", "runtime_observation", "preflight");

        private static Vector3 Vector(JToken token)
        {
            if (!(token is JObject)) throw new ArgumentException("Camera vectors require x/y/z.");
            var values = new[] { "x", "y", "z" }.Select(key => token[key]?.Value<float>() ?? float.NaN).ToArray();
            if (values.Any(value => float.IsNaN(value) || float.IsInfinity(value))) throw new ArgumentException("Camera vectors must be finite.");
            return new Vector3(values[0], values[1], values[2]);
        }
        // Owned by the existing authenticated Avatar observation job; no material instantiation,
        // writes, persistent handles, or independent sampling lifetime.
        internal sealed class RendererProbe
        {
            internal Renderer Renderer;
            internal string Path;
            internal int MaterialIndex, ComponentIndex;
            internal string[] Names;
            internal string[] BlendShapeNames = Array.Empty<string>();
            internal JObject Request;
            internal readonly MaterialPropertyBlock RendererBlock = new MaterialPropertyBlock();
            internal readonly MaterialPropertyBlock IndexedBlock = new MaterialPropertyBlock();
        }
        internal static List<RendererProbe> PrepareRendererProbes(JToken token, GameObject avatar, string avatarPath)
        {
            var result = new List<RendererProbe>();
            if (token == null) return result;
            if (!(token is JArray rows)) throw new ArgumentException("rendererProbes must be an array.");
            foreach (var row in rows)
            {
                var probe = row as JObject;
                if (probe == null || probe.Properties().Any(p => !new[] { "rendererPath", "materialIndex", "rendererComponentIndex", "propertyNames", "blendShapeNames" }.Contains(p.Name))
                    || probe["rendererPath"]?.Type != JTokenType.String || probe["materialIndex"]?.Type != JTokenType.Integer
                    || (probe["rendererComponentIndex"] != null && probe["rendererComponentIndex"].Type != JTokenType.Integer)
                    || !(probe["propertyNames"] is JArray names) || names.Count < 1
                    || names.Any(name => name.Type != JTokenType.String || !System.Text.RegularExpressions.Regex.IsMatch(name.Value<string>(), @"\A[A-Za-z_][A-Za-z0-9_]{0,127}\z"))
                    || names.Values<string>().Distinct(StringComparer.Ordinal).Count() != names.Count)
                    throw new ArgumentException("Invalid rendererProbes fields or property names.");
                var blendShapeNamesToken = probe["blendShapeNames"];
                if (blendShapeNamesToken != null && !(blendShapeNamesToken is JArray))
                    throw new ArgumentException("rendererProbes blendShapeNames must be an array.");
                var blendShapeNames = blendShapeNamesToken as JArray;
                if (blendShapeNames != null && (blendShapeNames.Count < 1
                    || blendShapeNames.Any(name => name.Type != JTokenType.String || string.IsNullOrWhiteSpace(name.Value<string>()) || name.Value<string>().Length > 128)
                    || blendShapeNames.Values<string>().Distinct(StringComparer.Ordinal).Count() != blendShapeNames.Count))
                    throw new ArgumentException("rendererProbes blendShapeNames must contain distinct non-empty names.");
                var path = probe.Value<string>("rendererPath");
                if (path != path.Trim() || path.Length > 2048 || (path != avatarPath && !path.StartsWith(avatarPath + "/", StringComparison.Ordinal))
                    || path.Split('/').Any(part => part == "" || part == "." || part == ".."))
                    throw new ArgumentException("rendererProbes require exact Avatar descendant paths.");
                var target = avatar.transform;
                if (path != avatarPath)
                    foreach (var part in path.Substring(avatarPath.Length + 1).Split('/'))
                    {
                        var matches = new List<Transform>();
                        for (var i = 0; i < target.childCount; i++) if (target.GetChild(i).name == part) matches.Add(target.GetChild(i));
                        if (matches.Count != 1) throw new ArgumentException("Renderer path is missing or ambiguous: " + path);
                        target = matches[0];
                    }
                var components = target.GetComponents<Renderer>();
                var componentIndex = probe.Value<int?>("rendererComponentIndex") ?? 0;
                if (componentIndex < 0 || componentIndex >= components.Length || (components.Length != 1 && probe["rendererComponentIndex"] == null))
                    throw new ArgumentException("Exact rendererComponentIndex required for missing/ambiguous Renderer: " + path);
                var item = new RendererProbe { Renderer = components[componentIndex], Path = path, ComponentIndex = componentIndex,
                    MaterialIndex = probe.Value<int>("materialIndex"), Names = names.Values<string>().ToArray(),
                    BlendShapeNames = blendShapeNames?.Values<string>().ToArray() ?? Array.Empty<string>(), Request = (JObject)probe.DeepClone() };
                if (item.BlendShapeNames.Length > 0 && !(item.Renderer is SkinnedMeshRenderer))
                    throw new ArgumentException("BlendShape probes require an exact SkinnedMeshRenderer: " + path);
                ReadRendererProbe(item, avatar); // Validate every slot/declaration before the initial parameter write.
                result.Add(item);
            }
            return result;
        }
        internal static string ProbePropertyType(Material material, string name, out string textureBase)
        {
            textureBase = null;
            var shader = material.shader;
            var index = shader.FindPropertyIndex(name);
            if (index >= 0)
            {
                var type = shader.GetPropertyType(index).ToString();
                if (new[] { "Float", "Range", "Vector", "Color", "Texture" }.Contains(type)) return type;
                throw new ArgumentException("Unsupported declared shader property type: " + name + " (" + type + ").");
            }
            // Unity generates texture scale/offset vectors even when not separately declared.
            if (name.EndsWith("_ST", StringComparison.Ordinal))
            {
                var candidate = name.Substring(0, name.Length - 3);
                var textureIndex = shader.FindPropertyIndex(candidate);
                if (textureIndex >= 0 && shader.GetPropertyType(textureIndex) == UnityEngine.Rendering.ShaderPropertyType.Texture)
                { textureBase = candidate; return "Vector"; }
            }
            throw new ArgumentException("Shader property is not declared: " + name);
        }
        internal static JObject ProbeObject(UnityEngine.Object value)
        {
            var path = value ? AssetDatabase.GetAssetPath(value) : "";
            return new JObject { ["name"] = value ? value.name : "", ["instanceId"] = value ? value.GetInstanceID() : 0,
                ["assetPath"] = path, ["assetGuid"] = string.IsNullOrEmpty(path) ? "" : AssetDatabase.AssetPathToGUID(path),
                ["identityKind"] = !value ? "null" : string.IsNullOrEmpty(path) ? "runtime_no_asset" : "asset" };
        }
        internal static JObject ReadProbeProperty(Material material, MaterialPropertyBlock block, string blockSource, string name)
        {
            var type = ProbePropertyType(material, name, out var textureBase);
            var id = Shader.PropertyToID(name);
            var overridden = type == "Float" || type == "Range" ? block.HasFloat(id)
                : type == "Texture" ? block.HasTexture(id) : block.HasVector(id);
            JToken value;
            if (type == "Float" || type == "Range") value = overridden ? block.GetFloat(id) : material.GetFloat(id);
            else if (type == "Texture") value = ProbeObject(overridden ? block.GetTexture(id) : material.GetTexture(id));
            else
            {
                Vector4 vector;
                if (overridden) vector = block.GetVector(id);
                else if (textureBase != null)
                {
                    var scale = material.GetTextureScale(textureBase); var offset = material.GetTextureOffset(textureBase);
                    vector = new Vector4(scale.x, scale.y, offset.x, offset.y);
                }
                else vector = type == "Color" ? (Vector4)material.GetColor(id) : material.GetVector(id);
                value = new JArray(vector.x, vector.y, vector.z, vector.w);
            }
            return new JObject { ["name"] = name, ["type"] = type, ["value"] = value,
                ["valueSource"] = overridden ? blockSource : textureBase != null ? "material_texture_scale_offset" : "material" };
        }
        internal static JObject ReadRendererProbe(RendererProbe probe, GameObject avatar)
        {
            var renderer = probe.Renderer;
            if (!renderer || !renderer.transform.IsChildOf(avatar.transform)) throw new InvalidOperationException("Observed Renderer left the bound Avatar.");
            var pathNames = new Stack<string>();
            for (var current = renderer.transform; current != null; current = current.parent) pathNames.Push(current.name);
            if (string.Join("/", pathNames) != probe.Path) throw new InvalidOperationException("Observed Renderer path changed.");
            var components = renderer.GetComponents<Renderer>();
            if (probe.ComponentIndex >= components.Length || components[probe.ComponentIndex] != renderer) throw new InvalidOperationException("Observed Renderer component identity changed.");
            var materials = renderer.sharedMaterials;
            if (probe.MaterialIndex < 0 || probe.MaterialIndex >= materials.Length || !materials[probe.MaterialIndex] || !materials[probe.MaterialIndex].shader)
                throw new InvalidOperationException("Observed material slot or shader missing: " + probe.Path);
            var material = materials[probe.MaterialIndex]; var shader = material.shader;
            renderer.GetPropertyBlock(probe.RendererBlock);
            renderer.GetPropertyBlock(probe.IndexedBlock, probe.MaterialIndex);
            var indexed = !probe.IndexedBlock.isEmpty;
            var properties = ReadProbeProperties(material, probe.RendererBlock, probe.IndexedBlock, probe.Names);
            var blendShapes = ReadRendererBlendShapes(renderer, probe.Path, probe.BlendShapeNames);
            var keywords = material.shaderKeywords;
            var passes = new JArray();
            for (int i = 0; i < material.passCount; i++)
            {
                var name = material.GetPassName(i);
                passes.Add(new JObject { ["index"] = i, ["name"] = name, ["enabled"] = material.GetShaderPassEnabled(name) });
            }
            var messages = ShaderUtil.GetShaderMessages(shader);
            var shaderInfo = ProbeObject(shader);
            shaderInfo["isSupported"] = shader.isSupported;
            shaderInfo["messages"] = new JArray(messages.Select(message => new JObject {
                ["severity"] = message.severity.ToString(), ["message"] = message.message, ["line"] = message.line }));
            shaderInfo["messageCount"] = messages.Length;
            var result = new JObject { ["rendererPath"] = probe.Path, ["rendererComponentIndex"] = probe.ComponentIndex, ["rendererInstanceId"] = renderer.GetInstanceID(),
                ["rendererEnabled"] = renderer.enabled, ["activeInHierarchy"] = renderer.gameObject.activeInHierarchy, ["materialIndex"] = probe.MaterialIndex,
                ["sharedMaterial"] = ProbeObject(material), ["renderMode"] = ShaderMaterialScanner.RenderMode(material),
                ["shader"] = shaderInfo, ["keywords"] = new JArray(keywords),
                ["keywordCount"] = keywords.Length,
                ["passes"] = passes, ["passCount"] = material.passCount,
                ["rendererBlockEmpty"] = probe.RendererBlock.isEmpty, ["materialBlockEmpty"] = probe.IndexedBlock.isEmpty,
                ["selectedBlock"] = indexed ? "material_property_block" : "renderer_property_block", ["properties"] = properties };
            if (blendShapes != null) result["blendShapes"] = blendShapes;
            return result;
        }
        internal static JArray ReadRendererBlendShapes(Renderer renderer, string path, string[] names)
        {
            if (names == null || names.Length == 0) return null;
            var skinned = renderer as SkinnedMeshRenderer;
            if (skinned == null) throw new ArgumentException("BlendShape probes require an exact SkinnedMeshRenderer: " + path);
            var mesh = skinned.sharedMesh;
            if (mesh == null) throw new InvalidOperationException("Observed SkinnedMeshRenderer has no shared mesh: " + path);
            var result = new JArray();
            foreach (var name in names)
            {
                var index = mesh.GetBlendShapeIndex(name);
                if (index < 0) throw new ArgumentException("BlendShape is missing on renderer: " + path + " / " + name);
                var weight = skinned.GetBlendShapeWeight(index);
                if (float.IsNaN(weight) || float.IsInfinity(weight)) throw new InvalidOperationException("Observed BlendShape weight is not finite: " + path + " / " + name);
                result.Add(new JObject { ["name"] = name, ["index"] = index, ["weight"] = weight });
            }
            return result;
        }
        internal static JArray ReadProbeProperties(Material material, MaterialPropertyBlock rendererBlock, MaterialPropertyBlock indexedBlock, string[] names)
        {
            // Unity 2022.3 Renderer.SetPropertyBlock: only the indexed block is used when both exist.
            // Whole-block precedence: an absent indexed property falls to material, not renderer block.
            var indexed = !indexedBlock.isEmpty;
            var block = indexed ? indexedBlock : rendererBlock;
            return new JArray(names.Select(name => ReadProbeProperty(material, block, indexed ? "material_property_block" : "renderer_property_block", name)));
        }
        private static bool ValidStepValue(string type, float value)
        {
            if (float.IsNaN(value) || float.IsInfinity(value)) return false;
            if (string.Equals(type, "Bool", StringComparison.OrdinalIgnoreCase) || string.Equals(type, "Boolean", StringComparison.OrdinalIgnoreCase)) return value == 0f || value == 1f;
            if (string.Equals(type, "Int", StringComparison.OrdinalIgnoreCase) || string.Equals(type, "Integer", StringComparison.OrdinalIgnoreCase)) return value == Mathf.Round(value);
            return string.Equals(type, "Float", StringComparison.OrdinalIgnoreCase) || string.Equals(type, "Single", StringComparison.OrdinalIgnoreCase);
        }
        private static (Vector3 position, Quaternion rotation, float fov) View(JToken view)
        {
            var position = Vector(view["cameraPosition"]);
            var direction = Vector(view["targetPosition"]) - position;
            var up = Vector(view["upVector"]);
            var fov = view.Value<float>("fieldOfView");
            if (!(fov >= 1 && fov <= 179) || Vector3.Cross(direction, up).sqrMagnitude < .000001f || direction.sqrMagnitude < .000001f)
                throw new ArgumentException("Invalid observation view basis or field of view.");
            return (position, Quaternion.LookRotation(direction, up), fov);
        }

        internal sealed class BatchStop
        {
            internal volatile bool Requested;
            internal bool Request() { Requested = true; return true; }
        }

        internal sealed class StateBatch
        {
            internal readonly JObject Request;
            internal JArray StateIndices => Request["stateIndices"] as JArray;
            internal double TriggerTime;
            private readonly List<(Vector3 position, Quaternion rotation, float fov)> views =
                new List<(Vector3, Quaternion, float)>();
            private readonly Dictionary<string, ParameterStep> original = new Dictionary<string, ParameterStep>();
            private readonly List<string> touched = new List<string>();
            private readonly Job job;
            private readonly JArray restoration = new JArray();
            internal JArray Restoration => restoration;
            private int progress = -1;
            internal readonly BatchStop Stop;
            internal bool Cancelled => Stop.Requested;
            internal readonly Dictionary<SkinnedMeshRenderer, string> Targets;
            internal readonly HashSet<(string path, string shape)> Shapes;
            private int mismatches;
            internal int AppliedFrame;
            private int MissingRegions;
            internal float? TriggerReadback;
            internal StateBatch(Job owner, JObject request, (Vector3, Quaternion, float) primary, string initialType, BatchStop stop)
            {
                job = owner;
                Request = request;
                Stop = stop ?? new BatchStop();
                if (request["regions"] != null && !(request["regions"] is JArray)
                    || request["additionalViews"] != null && !(request["additionalViews"] is JArray))
                    throw new ArgumentException("Batch regions and additionalViews must be arrays.");
                views.Add(primary);
                var extraViews = request["additionalViews"] as JArray ?? new JArray();
                if (request["primaryRegion"] == null) views.AddRange(extraViews.Select(View));
                else foreach (var _ in extraViews) views.Add(primary);
                if (StateIndices != null && (StateIndices.Count != job.Steps.Count + 1 ||
                    (request["viewIndices"] as JArray)?.Count != views.Count || job.Steps.Any(step => step.Name != job.ParameterName)))
                    throw new ArgumentException("Paired observation requires one setting per pair and one index per view.");
                Targets = job.Probes.Where(p => p.BlendShapeNames.Length > 0).GroupBy(p => (SkinnedMeshRenderer)p.Renderer)
                    .ToDictionary(group => group.Key, group => group.First().Path);
                Shapes = new HashSet<(string, string)>(job.Probes.SelectMany(p => p.BlendShapeNames.Select(name => (p.Path, name))));
                if ((job.Count + 1L) * views.Count > MaxFrames + 1
                    || (job.Count + 1L) * views.Count * job.Width * job.Height * 3 > 24 * 1024 * 1024)
                    throw new ArgumentException("All states and baseline views must fit the observation budget.");
                if (!ValidStepValue(initialType, job.Requested)) throw new ArgumentException("Initial parameter type mismatch.");
                original.Add(job.ParameterName, new ParameterStep { Name = job.ParameterName, Type = initialType,
                    Parameter = job.Parameter, Value = (float)job.Before });
                foreach (var step in job.Steps)
                    if (!original.ContainsKey(step.Name)) original.Add(step.Name, new ParameterStep { Name = step.Name,
                        Parameter = step.Parameter, Type = step.Type, Value = step.Initial });
            }

            internal void Begin()
            {
                progress = Progress.Start("VRCForge runtime observation", job.Manager.AvatarPath);
                Progress.RegisterCancelCallback(progress, Stop.Request);
            }

            internal void Applying(string name)
            {
                AppliedFrame = Time.frameCount;
                TriggerTime = EditorApplication.timeSinceStartup - job.StartTime;
                touched.Remove(name);
                touched.Add(name);
            }

            internal void Restore()
            {
                if (progress >= 0) job.Cleanup(() => Progress.Remove(progress));
                foreach (var name in touched.AsEnumerable().Reverse())
                {
                    var step = original[name];
                    var row = new JObject { ["parameterName"] = name, ["initialValue"] = step.Value };
                    restoration.Add(row);
                    try
                    {
                        job.AssertBinding();
                        var value = Read(step);
                        if (value != step.Value)
                        {
                            GestureManagerRuntimeBridge.SetParameter(job.Manager, step.Parameter, step.Value);
                            value = Read(step);
                        }
                        row["actualValue"] = value;
                        if (value != step.Value) throw new InvalidOperationException("Restoration readback differs.");
                        row["restored"] = true;
                    }
                    catch (Exception ex)
                    {
                        row["restored"] = false;
                        row["error"] = ex.Message;
                        job.Error += " Restore " + name + ": " + ex.Message;
                    }
                }
            }

            private float Read(ParameterStep step)
            {
                if (!GestureManagerRuntimeBridge.TryReadParameter(job.Manager, step.Name, out var parameter, out var value, out var type)
                    || !ReferenceEquals(parameter, step.Parameter) || type != step.Type)
                    throw new InvalidOperationException("Observation parameter identity changed: " + step.Name);
                return value;
            }

            internal void Observe(JObject frame, int index, JArray states)
            {
                if (StateIndices != null && index >= 0)
                {
                    index /= 2;
                    frame["stateIndex"] = StateIndices[index];
                    frame["triggerElapsedSeconds"] = TriggerTime;
                }
                var parameters = new JArray();
                foreach (var pair in original)
                {
                    var expected = job.Steps.Take(index).LastOrDefault(step => step.Name == pair.Key)?.Value
                        ?? (index >= 0 && pair.Key == job.ParameterName ? job.Requested : pair.Value.Value);
                    var actual = pair.Key == job.ParameterName ? frame.Value<float>("parameterValue") : Read(pair.Value);
                    parameters.Add(new JObject { ["parameterName"] = pair.Key, ["expected"] = expected,
                        ["actual"] = actual, ["matches"] = actual == expected });
                }
                frame["parameters"] = parameters;
                var mismatch = parameters.Any(p => !p.Value<bool>("matches"));
                if (mismatch) mismatches++;
                frame["stability"] = states.Any(layer => layer.Value<bool>("inTransition")) ? "in_transition" :
                    mismatch ? "parameter_mismatch" : "no_transition_observed_stability_unconfirmed";
                var regionStart = EditorApplication.timeSinceStartup;
                var sample = new SkinnedMeshRegionInspection.SampleMeshes();
                var regions = new JArray();
                foreach (var token in Request["regions"] as JArray ?? new JArray())
                {
                    if (Cancelled) break;
                    var row = new JObject { ["requestIndex"] = regions.Count };
                    regions.Add(row);
                    try
                    {
                        var p = token.ToObject<InspectSkinnedMeshDeformationTool.InspectSkinnedMeshDeformationParameters>();
                        var go = ComponentCrudCore.ResolveGameObject(p.gameObjectPath);
                        if (!go.transform.IsChildOf(job.Avatar.transform) || ComponentCrudCore.GetHierarchyPath(go.transform) != p.gameObjectPath)
                            throw new ArgumentException("Region requires an exact path under the observed Avatar.");
                        var componentIndex = p.componentIndex ?? 0;
                        var renderer = (SkinnedMeshRenderer)ComponentCrudCore.ResolveComponent(go, typeof(SkinnedMeshRenderer), componentIndex);
                        row["rendererInstanceId"] = renderer.GetInstanceID();
                        row["activeInHierarchy"] = go.activeInHierarchy;
                        row["rendererEnabled"] = renderer.enabled;
                        if (!go.activeInHierarchy || !renderer.enabled || renderer.forceRenderingOff)
                            throw new InvalidOperationException("Renderer inactive, disabled or forced off.");
                        if (!renderer.sharedMesh || string.IsNullOrEmpty(p.boneRegion))
                            throw new ArgumentException("Region requires a mesh and boneRegion.");
                        var geometry = sample.Read(renderer);
                        var result = SkinnedMeshRegionInspection.Measure(renderer, componentIndex, p,
                            sample.Rest(renderer.sharedMesh), geometry.vertices, geometry.normals, sample);
                        if (result.Payload != null) row["measurement"] = JToken.FromObject(result.Payload);
                        if (!result.IsSuccessful) throw new InvalidOperationException(result.Message);
                    }
                    catch (Exception ex) { row["omitted"] = ex.Message; MissingRegions++; }
                }
                if (regions.Count > 0) frame["regionElapsedMs"] = (EditorApplication.timeSinceStartup - regionStart) * 1000;
                frame["regions"] = regions;
                frame["bakeMeshCount"] = sample.BakeCount;
            }

            internal void Render(JObject frame)
            {
                var automatic = new Dictionary<string, (JObject view, DiagnosticViews.ProjectionEvidence evidence)>();
                if (Request["primaryRegion"] != null)
                {
                    var start = EditorApplication.timeSinceStartup;
                    DiagnosticViews.AvatarViews(job.Avatar.transform, job.Width, job.Height,
                        (view, evidence) => automatic.Add(evidence.Region, (view, evidence)));
                    frame["framingElapsedMs"] = (EditorApplication.timeSinceStartup - start) * 1000;
                }
                var extra = new JArray();
                frame["additionalViews"] = extra;
                for (int i = 0; i < views.Count && !Cancelled; i++)
                {
                    var view = views[i];
                    var image = i == 0 ? frame : new JObject();
                    if (i > 0) extra.Add(image);
                    image["viewIndex"] = i;
                    if (StateIndices != null) image["sourceViewIndex"] = Request["viewIndices"][i];
                    if (automatic.Count > 0)
                    {
                        var region = i == 0 ? (string)Request["primaryRegion"] : (string)Request["additionalViews"][i - 1]["viewRegion"];
                        var (pose, evidence) = automatic[region];
                        var camera = job.Camera;
                        camera.transform.SetPositionAndRotation(DiagnosticViews.Vector(pose["position"]), evidence.Rotation);
                        camera.orthographic = true;
                        camera.orthographicSize = pose.Value<float>("orthographicSize");
                        camera.nearClipPlane = .001f;
                        camera.farClipPlane = evidence.Bounds.size.z + 2f;
                        image["camera"] = pose;
                        job.Render(image);
                        evidence.Describe(image, camera);
                    }
                    else
                    {
                        job.Camera.transform.SetPositionAndRotation(view.position, view.rotation);
                        job.Camera.fieldOfView = view.fov;
                        job.Render(image);
                    }
                }
            }

            internal void Describe(JObject result)
            {
                result["stateBatch"] = Request.DeepClone();
                result["initialPlayMode"] = true;
                if (Request["primaryRegion"] != null) result["primaryView"] = new JObject { ["viewRegion"] = Request["primaryRegion"] };
                else result["primaryView"] = JObject.FromObject(new { position = new { x = views[0].position.x, y = views[0].position.y, z = views[0].position.z },
                    rotation = new { x = views[0].rotation.x, y = views[0].rotation.y, z = views[0].rotation.z, w = views[0].rotation.w }, fieldOfView = views[0].fov });
                result["viewScope"] = "Private observation camera only; scene view, selection and visibility unchanged by capture.";
                result["restoration"] = restoration.DeepClone();
                result["omittedRegions"] = MissingRegions;
                result["unobservedStates"] = job.Count - job.Next;
                result["triggerReadback"] = TriggerReadback;
                result["parameterMismatchFrames"] = mismatches;
                result["coverageComplete"] = job.Done && job.Next == job.Count && MissingRegions == 0 && mismatches == 0 && string.IsNullOrEmpty(job.Error);
                result["verificationScope"] = "Sampling and artifact readback only. Check coverage, stability and visual results separately.";
                if (MissingRegions != 0) result["coverageStatus"] = "regions_omitted";
                else if (mismatches != 0) result["coverageStatus"] = "parameter_mismatch";
            }
        }


        internal sealed class Job
        {
            internal StateBatch Batch;
            internal (Vector3 position, Quaternion rotation, float fov) Primary;
            internal Job[] Series;
            internal double ArtifactElapsedMs;
            internal int TaskIndex, AvatarId, AnimatorId;
            internal string ScenePath;
            internal bool Waiting;
            internal void Begin()
            {
                Waiting = false;
                if (Batch?.Cancelled == true) { Finish("cancelled_by_user"); return; }
                Batch?.Begin();
                CreateCamera(Primary);
                CaptureTimed(-1, 0);
                if (Batch?.Cancelled == true) { Finish("cancelled_by_user"); return; }
                if (Series != null && Frames[0].Value<float>("parameterValue") != (float)Before)
                    throw new InvalidOperationException("Original GM baseline changed before observation.");
                if (active == null)
                {
                    var jobs = Series ?? new[] { this };
                    while (Jobs.Count + jobs.Length > 8) Jobs.Remove(Jobs.Keys.First());
                    foreach (var item in jobs) Jobs.Add(item.Id, item);
                    active = this;
                    AssemblyReloadEvents.beforeAssemblyReload += Reload;
                    EditorApplication.quitting += Quit;
                    EditorApplication.playModeStateChanged += PlayChanged;
                    EditorApplication.update += Watch;
                }
                StartTime = EditorApplication.timeSinceStartup;
                // The play loop needs a final tick even when the requested delay
                // equals the full duration. Share the existing watchdog grace.
                Deadline = StartTime + Duration + 2;
                Started = true;
                Batch?.Applying(ParameterName);
                GestureManagerRuntimeBridge.SetParameter(Manager, Parameter, Requested);
                var read = GestureManagerRuntimeBridge.TryReadParameter(Manager, ParameterName, out var current, out var triggerReadback, out _);
                if (read && Batch != null) Batch.TriggerReadback = triggerReadback;
                if (!read || !ReferenceEquals(Parameter, current) || triggerReadback != Requested)
                    throw new InvalidOperationException("GM parameter trigger readback differs from the request.");
                if (Batch?.Cancelled == true) { Finish("cancelled_by_user"); return; }
                Pump.Tick = Tick;
                Pump.Lost = () => Finish("frame_pump_destroyed");
            }
            internal readonly List<JObject> Images = new List<JObject>();
            internal string Id, Output, Identity, ParameterName, Error = "";
            internal GestureManagerRuntimeBridge.ManagerBinding Manager;
            internal GameObject Avatar, CameraObject;
            internal Animator Animator;
            internal List<AnimatorControllerPlayable> Controllers;
            internal object Parameter;
            internal float Requested;
            internal object Before;
            internal List<ParameterStep> Steps = new List<ParameterStep>();
            internal List<RendererProbe> Probes = new List<RendererProbe>();
            internal int NextStep;
            internal readonly JArray StepReceipts = new JArray();
            internal double Duration, StartTime, Deadline, SettleDelaySeconds;
            internal double BaselineElapsedMs, SamplingElapsedMs, RegionElapsedMs, SettleWaitElapsedMs;
            private double settlingSince = -1;
            internal double LastWatchTime, LastTickTime, LastCaptureStartTime, LastCaptureEndTime, DeadlineElapsed;
            internal double LastProbeElapsedMs, LastRenderElapsedMs, LastReadPixelsElapsedMs;
            internal int Count, Width, Height, Next, LastFrame = -1;
            internal int LastWatchFrame = -1, LastTickFrame = -1, LastCaptureStartFrame = -1, LastCaptureEndFrame = -1;
            internal string LastPhase = "created";
            internal string LastCapturePhase = "none";
            internal bool DiagnosticFrozen, DiagnosticIsPlaying, DiagnosticIsPaused, DiagnosticIsFocused;
            internal int DiagnosticFrame = -1;
            internal bool Started, Done;
            internal Camera Camera;
            internal RenderTexture Target;
            internal RuntimeObservationFramePump Pump;
            internal readonly List<Texture2D> Pixels = new List<Texture2D>();
            internal readonly JArray Frames = new JArray();
            internal void CreateCamera((Vector3 position, Quaternion rotation, float fov) primary)
            {
                CameraObject = new GameObject("VRCForge_RuntimeObservation") { hideFlags = HideFlags.HideAndDontSave };
                Camera = CameraObject.AddComponent<Camera>(); Camera.enabled = false;
                Camera.transform.SetPositionAndRotation(primary.position, primary.rotation);
                Camera.fieldOfView = primary.fov; Camera.aspect = Width / (float)Height; Camera.nearClipPlane = .01f; Camera.farClipPlane = 1000;
                Camera.cullingMask = ~0;
                if (Batch?.Request["primaryRegion"] != null)
                {
                    Camera.scene = Avatar.scene;
                    Camera.clearFlags = CameraClearFlags.SolidColor;
                    Camera.backgroundColor = Color.gray;
                }
                Target = new RenderTexture(Width, Height, 24) { hideFlags = HideFlags.HideAndDontSave };
                if (!Target.Create()) throw new InvalidOperationException("Observation render texture unavailable.");
                Camera.targetTexture = Target;
                Pump = CameraObject.AddComponent<RuntimeObservationFramePump>();
            }
            internal JArray ReadStates(JArray bindings)
            {
                var result = new JArray();
                for (int c = 0; c < Controllers.Count; c++)
                {
                    var controller = Controllers[c];
                    if (!controller.IsValid()) throw new InvalidOperationException("GM playable controller was destroyed.");
                    for (int i = 0; i < controller.GetLayerCount(); i++)
                    {
                        var state = controller.GetCurrentAnimatorStateInfo(i);
                        var next = controller.GetNextAnimatorStateInfo(i);
                        var clips = controller.GetCurrentAnimatorClipInfo(i);
                        var nextClips = controller.GetNextAnimatorClipInfo(i);
                        var name = controller.GetLayerName(i);
                        var weight = controller.GetLayerWeight(i);
                        if (bindings != null)
                            BlendshapeDriverScanner.AddPlayLayer(Animator, Manager.AvatarPath, c, name, weight, clips, nextClips,
                                Batch.Targets, Batch.Shapes, bindings, includeCurve: true);
                        result.Add(new JObject { ["controllerIndex"] = c, ["layerIndex"] = i,
                            ["layerName"] = name, ["layerWeight"] = weight,
                            ["currentClips"] = ClipSnapshot(clips),
                            ["nextClips"] = ClipSnapshot(nextClips), ["stateHash"] = state.fullPathHash,
                            ["normalizedTime"] = state.normalizedTime, ["inTransition"] = controller.IsInTransition(i), ["nextStateHash"] = next.fullPathHash });
                    }
                }
                if (result.Count == 0 || !result.OfType<JObject>().Any(row => row.Value<int>("stateHash") != 0)) throw new InvalidOperationException("Animator state evidence is empty or contains no active state.");
                return result;
            }
            internal void AssertBinding()
            {
                if (!EditorApplication.isPlaying || !Avatar || !Animator || !Manager.Behaviour || !Manager.Behaviour.isActiveAndEnabled
                    || Avatar.scene.path != ScenePath || ComponentCrudCore.GetHierarchyPath(Avatar.transform) != Manager.AvatarPath
                    || !ReferenceEquals(PublicMember(Manager.Behaviour, "Module"), Manager.Module)
                    || PublicMember(Manager.Module, "Avatar") as GameObject != Avatar
                    || PublicMember(Manager.Module, "AvatarAnimator") as Animator != Animator)
                    throw new InvalidOperationException("Original Play binding unavailable.");
            }
            internal void AssertIdentity()
            {
                AssertBinding();
                if (CoreIdentity() != Identity) throw new InvalidOperationException("Observation Core changed.");
                var current = RuntimeObservation.Controllers(Animator);
                if (!current.SequenceEqual(Controllers)) throw new InvalidOperationException("The target playable graph changed.");
            }
            internal void RecordWatch()
            {
                LastWatchTime = EditorApplication.timeSinceStartup;
                LastWatchFrame = Time.frameCount;
                if (Batch?.Cancelled == true) { Finish("cancelled_by_user"); return; }
                if (Waiting && Time.frameCount != LastFrame && LastWatchTime <= Deadline)
                {
                    try { Begin(); }
                    catch (Exception exception) { Finish(exception.Message); }
                    return;
                }
                if (EditorApplication.timeSinceStartup > Deadline)
                {
                    DeadlineElapsed = EditorApplication.timeSinceStartup - StartTime;
                    Finish("sampling_deadline_expired");
                }
            }
            internal void Capture(int index, double elapsed)
            {
                LastCapturePhase = "identity";
                if (index < 0) AssertIdentity();
                if (!GestureManagerRuntimeBridge.TryReadParameter(Manager, ParameterName, out var parameter, out var value, out var type)
                    || !ReferenceEquals(parameter, Parameter)) throw new InvalidOperationException("GM parameter disappeared.");
                LastCapturePhase = "states";
                var bindings = Batch?.Shapes.Count > 0 ? new JArray() : null;
                var states = ReadStates(bindings);
                LastCapturePhase = "probes";
                var probeStarted = EditorApplication.timeSinceStartup;
                var probes = Probes.Count == 0 ? null : new JArray(Probes.Select(probe => ReadRendererProbe(probe, Avatar)));
                LastProbeElapsedMs = (EditorApplication.timeSinceStartup - probeStarted) * 1000.0;
                var frame = new JObject { ["sampleIndex"] = index,
                    ["requestedElapsedSeconds"] = index < 0 ? -1 : Batch == null ? index * Duration / (Count - 1) :
                        Series != null ? Batch.TriggerTime + (index % 2) * SettleDelaySeconds : index == 0 ? 0 : Steps[index - 1].TimeSeconds,
                    ["actualElapsedSeconds"] = elapsed, ["unityFrame"] = Time.frameCount, ["parameterValue"] = value,
                    ["parameterType"] = type, ["states"] = states, ["probeElapsedMs"] = LastProbeElapsedMs };
                var position = Avatar.transform.position;
                var rotation = Avatar.transform.rotation;
                frame["avatarRoot"] = new JObject {
                    ["worldPosition"] = new JArray(position.x, position.y, position.z),
                    ["worldRotation"] = new JArray(rotation.x, rotation.y, rotation.z, rotation.w)
                };
                if (bindings != null) frame["activeCurveBindings"] = bindings;
                if (probes != null) frame["rendererProbes"] = probes;
                Batch?.Observe(frame, index, states);
                Frames.Add(frame);
                if (Batch == null) Render(frame);
                else Batch.Render(frame);
            }
            internal void Render(JObject image)
            {
                var previous = RenderTexture.active;
                Texture2D texture = null;
                try
                {
                    LastCapturePhase = "render";
                    var renderStarted = EditorApplication.timeSinceStartup;
                    Camera.Render(); RenderTexture.active = Target;
                    LastRenderElapsedMs = (EditorApplication.timeSinceStartup - renderStarted) * 1000.0;
                    LastCapturePhase = "read_pixels";
                    texture = new Texture2D(Width, Height, TextureFormat.RGB24, false);
                    var readStarted = EditorApplication.timeSinceStartup;
                    texture.ReadPixels(new Rect(0, 0, Width, Height), 0, 0); texture.Apply();
                    LastReadPixelsElapsedMs = (EditorApplication.timeSinceStartup - readStarted) * 1000.0;
                    Pixels.Add(texture); texture = null;
                    image["fileIndex"] = Images.Count;
                    Images.Add(image);
                    image["renderElapsedMs"] = LastRenderElapsedMs;
                    image["readPixelsElapsedMs"] = LastReadPixelsElapsedMs;
                }
                finally { RenderTexture.active = previous; if (texture) UnityEngine.Object.DestroyImmediate(texture); }
            }
            private void CaptureTimed(int index, double elapsed)
            {
                LastCaptureStartTime = EditorApplication.timeSinceStartup;
                LastCaptureStartFrame = Time.frameCount;
                LastPhase = "capture_start";
                var previous = Frames.Count;
                try { Capture(index, elapsed); LastCapturePhase = "complete"; }
                finally
                {
                    LastCaptureEndTime = EditorApplication.timeSinceStartup;
                    LastCaptureEndFrame = Time.frameCount;
                    LastPhase = "capture_end";
                    var elapsedMs = (LastCaptureEndTime - LastCaptureStartTime) * 1000;
                    if (index < 0) BaselineElapsedMs = elapsedMs;
                    else
                    {
                        // Regional mesh measurements block Unity's main thread. They
                        // are neither an animation wait nor a missed sampling tick.
                        var region = Frames.Count > previous ? Frames.Last.Value<double>("regionElapsedMs") : 0;
                        RegionElapsedMs += region;
                        SamplingElapsedMs += Math.Max(0, elapsedMs - region);
                        Deadline += region / 1000;
                    }
                }
            }

            internal void Tick()
            {
                if (Done || !Started || LastFrame == Time.frameCount) return;
                try
                {
                    LastTickTime = EditorApplication.timeSinceStartup;
                    LastTickFrame = Time.frameCount;
                    LastPhase = "tick";
                    LastFrame = Time.frameCount;
                    var elapsed = EditorApplication.timeSinceStartup - StartTime;
                    int triggersCaptured = Series == null ? Next : Next / 2;
                    if (Series != null && LastTickTime > Deadline)
                    {
                        DeadlineElapsed = elapsed;
                        Finish("sampling_deadline_expired");
                        return;
                    }
                    if (Batch != null && !Batch.Cancelled && triggersCaptured > NextStep && NextStep < Steps.Count && elapsed < Steps[NextStep].TimeSeconds)
                        return;
                    if (Series != null && !Batch.Cancelled && Next % 2 == 1 && elapsed - Batch.TriggerTime < SettleDelaySeconds)
                    {
                        if (settlingSince < 0) settlingSince = LastTickTime;
                        return;
                    }
                    AssertIdentity();
                    // A paired trigger is complete only after its delayed frame. NextStep counts writes after the initial one.
                    // A late tick may consume one due step only after the preceding state has been seen.
                    if (Batch != null)
                    {
                        if (Batch.Cancelled) { Finish("cancelled_by_user"); return; }
                        if (triggersCaptured == NextStep)
                        {
                            if (Time.frameCount == Batch.AppliedFrame) return;
                            // A continuing transition is diagnostic evidence. Do not consume the
                            // whole task waiting for unrelated looping layers to go idle.
                            if (elapsed < Batch.TriggerTime + SettleDelaySeconds && Controllers.Any(controller =>
                                Enumerable.Range(0, controller.GetLayerCount()).Any(controller.IsInTransition)))
                            {
                                if (settlingSince < 0) settlingSince = LastTickTime;
                                return;
                            }
                            if (settlingSince >= 0)
                            {
                                SettleWaitElapsedMs += (LastTickTime - settlingSince) * 1000;
                                settlingSince = -1;
                            }
                            CaptureTimed(Next, elapsed);
                            Next++;
                            if (Batch.Cancelled) { Finish("cancelled_by_user"); return; }
                            elapsed = EditorApplication.timeSinceStartup - StartTime;
                            if (Series != null && EditorApplication.timeSinceStartup > Deadline)
                            {
                                DeadlineElapsed = elapsed;
                                Finish("sampling_deadline_expired");
                                return;
                            }
                            if (Next == Count) { Finish(""); return; }
                            if (Series != null && Next % 2 == 1) return;
                        }
                    }
                    while (NextStep < Steps.Count && elapsed >= Steps[NextStep].TimeSeconds)
                    {
                        var step = Steps[NextStep];
                        var observedBefore = false; var observedAfter = false; float beforeValue = 0f, afterValue = 0f; var observedType = "";
                        try
                        {
                            if (!GestureManagerRuntimeBridge.TryReadParameter(Manager, step.Name, out var currentParameter, out var before, out var type) || !ReferenceEquals(currentParameter, step.Parameter) || type != step.Type)
                                throw new InvalidOperationException("Runtime observation step parameter identity changed: " + step.Name);
                            beforeValue = before; observedBefore = true; observedType = type;
                            if (Batch?.Cancelled == true) { Finish("cancelled_by_user"); return; }
                            Batch?.Applying(step.Name);
                            GestureManagerRuntimeBridge.SetParameter(Manager, step.Parameter, step.Value);
                            var readbackAvailable = GestureManagerRuntimeBridge.TryReadParameter(Manager, step.Name, out var afterParameter, out var after, out var afterType);
                            if (readbackAvailable) { afterValue = after; observedAfter = true; observedType = afterType; }
                            if (!readbackAvailable || !ReferenceEquals(afterParameter, step.Parameter) || afterType != step.Type || after != step.Value)
                                throw new InvalidOperationException("Runtime observation step readback differs: " + step.Name);
                            StepReceipts.Add(new JObject { ["timeSeconds"] = step.TimeSeconds, ["parameterName"] = step.Name,
                                ["requestedValue"] = step.Value, ["actualElapsedSeconds"] = elapsed, ["unityFrame"] = Time.frameCount,
                                ["beforeValue"] = before, ["afterValue"] = after, ["parameterType"] = afterType, ["status"] = "applied" });
                            NextStep++;
                            if (Batch != null) return;
                        }
                        catch (Exception stepException)
                        {
                            var failedReceipt = new JObject { ["timeSeconds"] = step.TimeSeconds, ["parameterName"] = step.Name,
                                ["requestedValue"] = step.Value, ["actualElapsedSeconds"] = elapsed, ["unityFrame"] = Time.frameCount,
                                ["status"] = "failed", ["error"] = stepException.Message };
                            if (observedBefore) failedReceipt["beforeValue"] = beforeValue;
                            if (observedAfter) failedReceipt["afterValue"] = afterValue;
                            if (!string.IsNullOrEmpty(observedType)) failedReceipt["parameterType"] = observedType;
                            StepReceipts.Add(failedReceipt);
                            for (var remaining = NextStep + 1; remaining < Steps.Count; remaining++) StepReceipts.Add(new JObject { ["timeSeconds"] = Steps[remaining].TimeSeconds, ["parameterName"] = Steps[remaining].Name, ["requestedValue"] = Steps[remaining].Value, ["status"] = "not_applied" });
                            NextStep = Steps.Count;
                            throw;
                        }
                    }
                    if (Batch != null) return;
                    var due = DueIndex(elapsed, Duration, Count);
                    if (due < Next) return;
                    CaptureTimed(due, elapsed);
                    Next = due + 1;
                    if (elapsed >= Duration || Next >= Count) Finish("");
                }
                catch (Exception exception) { Finish(exception.Message); }
            }
            internal void Cleanup(Action action)
            {
                try { action(); }
                catch (Exception exception) { Error += "; cleanup: " + exception.Message; }
            }
            internal void Finish(string error)
            {
                if (Done) return;
                if (!DiagnosticFrozen)
                {
                    DiagnosticFrozen = true;
                    DiagnosticIsPlaying = EditorApplication.isPlaying;
                    DiagnosticIsPaused = EditorApplication.isPaused;
                    DiagnosticIsFocused = Application.isFocused;
                    DiagnosticFrame = Time.frameCount;
                }
                for (var remaining = NextStep; remaining < Steps.Count; remaining++)
                    StepReceipts.Add(new JObject { ["timeSeconds"] = Steps[remaining].TimeSeconds, ["parameterName"] = Steps[remaining].Name,
                        ["requestedValue"] = Steps[remaining].Value, ["status"] = "not_applied" });
                NextStep = Steps.Count;
                Done = true; Error = error ?? "";
                if (Pump) { Pump.Tick = null; Pump.Lost = null; }
                try
                {
                    Batch?.Restore();
                    if (Started)
                    {
                        if (Directory.Exists(Output) || File.Exists(Output)) throw new IOException("Artifact directory was created by another operation.");
                        Directory.CreateDirectory(Output);
                        var artifactStart = EditorApplication.timeSinceStartup;
                        long bytesWritten = 0;
                        for (int i = 0; i < Pixels.Count; i++)
                        {
                            var bytes = Pixels[i].EncodeToPNG(); bytesWritten += bytes.Length;
                            if (bytesWritten > 32 * 1024 * 1024) throw new IOException("Encoded observation artifacts exceed 32 MiB.");
                            var path = Path.Combine(Output, i.ToString("D3") + ".png");
                            using (var stream = new FileStream(path, FileMode.CreateNew, FileAccess.Write, FileShare.None)) { stream.Write(bytes, 0, bytes.Length); stream.Flush(true); }
                            var saved = File.ReadAllBytes(path);
                            if (!saved.SequenceEqual(bytes)) throw new IOException("Artifact persisted readback mismatch.");
                            Images[i]["imagePath"] = path; Images[i]["sha256"] = Digest(saved);
                            ArtifactElapsedMs = (EditorApplication.timeSinceStartup - artifactStart) * 1000;
                        }
                    }
                }
                catch (Exception exception) { Error = string.IsNullOrEmpty(Error) ? exception.Message : Error + "; " + exception.Message; }
                finally
                {
                    foreach (var pixel in Pixels) if (pixel) Cleanup(() => UnityEngine.Object.DestroyImmediate(pixel));
                    Pixels.Clear(); Images.Clear();
                    if (Camera) Cleanup(() => Camera.targetTexture = null);
                    if (Target) { Cleanup(() => Target.Release()); Cleanup(() => UnityEngine.Object.DestroyImmediate(Target)); }
                    if (CameraObject) Cleanup(() => UnityEngine.Object.DestroyImmediate(CameraObject));
                    if (active == this)
                    {
                        if (Series != null && Batch.Cancelled && string.IsNullOrEmpty(Error)) Error = "cancelled_by_user";
                        if (Series != null && string.IsNullOrEmpty(Error) && TaskIndex + 1 < Series.Length)
                        {
                            var following = Series[TaskIndex + 1];
                            following.Waiting = true;
                            following.LastFrame = Time.frameCount;
                            following.Deadline = EditorApplication.timeSinceStartup + following.Duration;
                            active = following;
                        }
                        else ReleaseOwner();
                    }
                }
            }
            private void DescribeSeries(JObject result)
            {
                var failed = Series.FirstOrDefault(item => !string.IsNullOrEmpty(item.Error));
                var status = failed != null ? "partial" : Series.All(item => item.Done) ? "completed" : "pending";
                result["observationRunId"] = Series[0].Id;
                result["scenePath"] = ScenePath;
                result["avatarInstanceId"] = AvatarId;
                result["animatorInstanceId"] = AnimatorId;
                result["taskIndex"] = TaskIndex;
                result["taskCount"] = Series.Length;
                result["runStatus"] = status;
                result["taskReceipts"] = new JArray(Series.Select(item => new JObject {
                    ["jobId"] = item.Id, ["taskIndex"] = item.TaskIndex, ["parameterName"] = item.ParameterName,
                    ["status"] = item.Done ? string.IsNullOrEmpty(item.Error) ? "completed" : "partial" :
                        item.Started ? "pending" : "not_started",
                    ["stateIndices"] = item.Batch.StateIndices, ["viewIndices"] = item.Batch.Request["viewIndices"],
                    ["error"] = item.Error, ["mutationStarted"] = item.Started,
                    ["sampledFrameCount"] = item.Next, ["requestedFrameCount"] = item.Count,
                    ["settleWaitElapsedMs"] = item.SettleWaitElapsedMs, ["samplingElapsedMs"] = item.SamplingElapsedMs,
                    ["regionElapsedMs"] = item.RegionElapsedMs, ["artifactElapsedMs"] = item.ArtifactElapsedMs,
                    ["restoration"] = item.Batch.Restoration
                }));
                if (status == "pending") result["framesDeferred"] = true;
                if (status != "completed")
                {
                    result["status"] = status;
                    result["commitState"] = status;
                    result["verified"] = result["coverageComplete"] = false;
                    result["committed"] = status == "pending" ? JValue.CreateNull() : new JValue(false);
                    if (failed != null) result["error"] = failed.Error;
                }
            }

            internal JObject Result(int detailPage = 0)
            {
                var sampled = Frames.OfType<JObject>().Count(frame => frame.Value<int>("sampleIndex") >= 0);
                var complete = Done && string.IsNullOrEmpty(Error) && Started;
                var elapsed = Frames.OfType<JObject>().Where(frame => frame.Value<int>("sampleIndex") >= 0).Select(frame => frame.Value<double>("actualElapsedSeconds")).ToArray();
                var gaps = elapsed.Skip(1).Select((value, index) => value - elapsed[index]).ToArray();
                var result = new JObject { ["schema"] = "vrcforge.runtime_observation.v1", ["jobId"] = Id, ["status"] = !Done ? "pending" : complete ? "completed" : "partial",
                    ["avatarPath"] = Manager.AvatarPath, ["managerPath"] = Manager.ManagerPath, ["avatarInstanceId"] = AvatarId,
                    ["animatorInstanceId"] = AnimatorId, ["coreIdentity"] = Identity,
                    ["parameterName"] = ParameterName, ["requestedValue"] = Requested, ["beforeValue"] = JToken.FromObject(Before),
                    ["durationSeconds"] = Duration, ["width"] = Width, ["height"] = Height, ["requestedFrameCount"] = Count, ["sampledFrameCount"] = sampled,
                    ["undersampled"] = sampled < Count,
                    ["coverageStatus"] = sampled < Count ? "undersampled" : "requested_samples_observed",
                    ["actualCadence"] = new JObject { ["maxGapSeconds"] = gaps.Length > 0 ? gaps.Max() : (JToken)JValue.CreateNull(),
                        ["actualSpanSeconds"] = elapsed.Length > 0 ? elapsed.Last() : (JToken)JValue.CreateNull() },
                    ["frames"] = Series != null && active?.Series == Series ? new JArray() : Frames.DeepClone(), ["error"] = Error,
                    ["parameterSteps"] = new JArray(Steps.Select(step => new JObject { ["timeSeconds"] = step.TimeSeconds, ["parameterName"] = step.Name, ["value"] = step.Value })),
                    ["stepReceipts"] = StepReceipts.DeepClone(),
                    ["mutationStarted"] = Started, ["committed"] = Done ? (JToken)complete : JValue.CreateNull(),
                    ["verified"] = complete, ["persistent"] = false, ["commitState"] = !Started ? "not_started" : !Done ? "pending" : complete ? "runtime_observed" : "partial" };
                if (Series == null)
                {
                    result["observationRunId"] = Id;
                    result["scenePath"] = ScenePath;
                }
                else result["settleDelaySeconds"] = SettleDelaySeconds;
                result["diagnostics"] = new JObject {
                    ["baselineElapsedMs"] = BaselineElapsedMs, ["settleWaitElapsedMs"] = SettleWaitElapsedMs,
                    ["samplingElapsedMs"] = SamplingElapsedMs, ["regionElapsedMs"] = RegionElapsedMs,
                    ["artifactElapsedMs"] = ArtifactElapsedMs,
                    ["lastPhase"] = LastPhase, ["lastWatchTime"] = LastWatchTime, ["lastWatchFrame"] = LastWatchFrame,
                    ["lastTickTime"] = LastTickTime, ["lastTickFrame"] = LastTickFrame,
                    ["lastCaptureStartTime"] = LastCaptureStartTime, ["lastCaptureStartFrame"] = LastCaptureStartFrame,
                    ["lastCaptureEndTime"] = LastCaptureEndTime, ["lastCaptureEndFrame"] = LastCaptureEndFrame,
                    ["lastCapturePhase"] = LastCapturePhase, ["deadlineElapsed"] = DeadlineElapsed,
                    ["lastProbeElapsedMs"] = LastProbeElapsedMs, ["lastRenderElapsedMs"] = LastRenderElapsedMs,
                    ["lastReadPixelsElapsedMs"] = LastReadPixelsElapsedMs,
                    ["isPlaying"] = Done ? DiagnosticIsPlaying : EditorApplication.isPlaying,
                    ["isPaused"] = Done ? DiagnosticIsPaused : EditorApplication.isPaused,
                    ["isFocused"] = Done ? DiagnosticIsFocused : Application.isFocused,
                    ["frameCount"] = Done ? DiagnosticFrame : Time.frameCount
                };
                if (Probes.Count > 0) result["rendererProbes"] = new JArray(Probes.Select(probe => probe.Request.DeepClone()));
                Batch?.Describe(result);
                if (Series != null) DescribeSeries(result);
                if (detailPage >= 0) PageDetails(result, detailPage);
                return result;
            }
        }
        internal sealed class ParameterStep { internal double TimeSeconds; internal string Name, Type; internal float Value, Initial; internal object Parameter; }
    }
    [VRCForgeCommand(toolId: "vrc_start_runtime_observation", Access = VRCForgeCommandAccess.RequiresApproval, Summary = "Start one finite GM parameter observation with real frame artifacts.", UsesContinuation = true, ContinuationAction = "vrc_get_runtime_observation", ContinuationTimeoutSeconds = 12)]
    public static class RuntimeObservationStartTool
    {
        internal const string ToolName = "vrc_start_runtime_observation";
        internal static bool HasActiveWrite => RuntimeObservation.HasActiveWrite;

        public class Parameters
        {
            [VRCForgeInput("Exact connected Avatar path without leading or trailing whitespace.")] public string avatarPath { get; set; }
            [VRCForgeInput("Exact existing GM parameter.")] public string parameterName { get; set; }
            [VRCForgeInput("Finite requested value.")] public float value { get; set; }
            [VRCForgeInput("0.1–10 seconds.")] public double durationSeconds { get; set; }
            [VRCForgeInput("Required for timed sampling (2–32). Ignored with stateBatch, which captures once per trigger.", IsRequired = false)] public int frameCount { get; set; }
            [VRCForgeInput("128–2048 pixels. The total raw frame budget is 24 MiB.")] public int width { get; set; }
            [VRCForgeInput("128–2048 pixels. The total raw frame budget is 24 MiB.")] public int height { get; set; }
            [VRCForgeInput("Explicit camera position. Omit for automatic region views.", IsRequired = false)] public JObject cameraPosition { get; set; }
            [VRCForgeInput("Explicit look target. Omit for automatic region views.", IsRequired = false)] public JObject targetPosition { get; set; }
            [VRCForgeInput("Explicit camera up. Omit for automatic region views.", IsRequired = false)] public JObject upVector { get; set; }
            [VRCForgeInput("Perspective FOV 1–179. Omit for automatic region views.", IsRequired = false)] public float fieldOfView { get; set; }
            [VRCForgeInput("Delay in seconds between paired state triggers and follow-ups, default 1.1.", IsRequired = false)] public double? settleDelaySeconds { get; set; }
            [VRCForgeInput("Optional ordered parameter steps; each has timeSeconds, parameterName, and value.", IsRequired = false)] public JArray parameterSteps { get; set; }
            [VRCForgeInput("Optional exact Avatar rendererPath/materialIndex probes, each with one or more distinct propertyNames and optional rendererComponentIndex; captures shared material and effective property blocks without instantiation.", IsRequired = false)] public JArray rendererProbes { get; set; }
            [VRCForgeInput("Optional stateBatch with additionalViews and regions. Observe each trigger in order and restore the original parameter values.", IsRequired = false)] public JObject stateBatch { get; set; }
            [VRCForgeInput("Approved paired observation continuations in the same Play binding.", IsRequired = false)] public JArray observationTasks { get; set; }
            [VRCForgeInput("App-owned unique job ID.")] public string jobId { get; set; }
            [VRCForgeInput("App-owned create-new artifact directory.")] public string outputDirectory { get; set; }
        }
        public static object HandleCommand(JObject args) { return RuntimeObservation.Start(args); }
    }
    [VRCForgeCommand(toolId: "vrc_get_runtime_observation", Summary = "Read one existing runtime observation job without triggering a parameter write.", Access = VRCForgeCommandAccess.ReadOnly)]
    public static class RuntimeObservationStatusTool
    {
        public class Parameters
        {
            [VRCForgeInput("Exact observation job ID.")] public string jobId { get; set; }
            [VRCForgeInput("Detail page from the previous status read.")] public int detailPage { get; set; }
            [VRCForgeInput("Exact observation Avatar.")] public string avatarPath { get; set; }
        }
        public static object HandleCommand(JObject args)
        {
            if (BlendshapeRepairTransaction.TryStatus(args, out var repair) ||
                BlendshapeRepairObservation.TryStatus(args, out repair)) return repair;
            var id = args.Value<string>("jobId") ?? "";
            if (!RuntimeObservation.Jobs.TryGetValue(id, out var job))
            {
                var saved = SessionState.GetString(RuntimeObservation.InterruptedKey, "");
                if (!string.IsNullOrEmpty(saved))
                {
                    var receipt = JObject.Parse(saved);
                    if (receipt.Value<string>("jobId") == id && receipt.Value<string>("avatarPath") == args.Value<string>("avatarPath"))
                    {
                        RuntimeObservation.PageDetails(receipt, Math.Max(0, args.Value<int>("detailPage")));
                        return VRCForgeToolResult.Completed("Interrupted observation.", receipt);
                    }
                }
                return VRCForgeToolResult.Failed("Observation job unavailable in this Editor lifetime.");
            }
            if (args.Value<string>("avatarPath") != job.Manager.AvatarPath) return VRCForgeToolResult.Failed("Observation Avatar identity mismatch.");
            return VRCForgeToolResult.Completed("Observation status read.", job.Result(Math.Max(0, args.Value<int>("detailPage"))));
        }
    }
}
