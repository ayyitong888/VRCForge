using System;
using System.Collections.Generic;
using System.Linq;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEngine;
using UnityEngine.SceneManagement;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    [VRCForgeCommand(toolId: "vrc_physics_query", Access = VRCForgeCommandAccess.ReadOnly,
        Summary = "when-to-use: raycast or overlapBox against colliders in one loaded scene. when-NOT-to-use: do not infer player movement. Negative example: certify walkability from a single hit.")]
    public static class ScenePhysicsQuery
    {
        public const string ToolName = "vrc_physics_query";
        public class Parameters
        {
            [VRCForgeInput("Exact loaded scene path, default active.", IsRequired = false)] public string scenePath { get; set; }
            [VRCForgeInput("raycast or overlapBox.", IsRequired = true)] public string queryType { get; set; }
            [VRCForgeInput("Signed 32-bit mask.", IsRequired = true)] public int layerMask { get; set; }
            [VRCForgeInput("Ignore, Collide or UseGlobal.", IsRequired = true)] public string triggerPolicy { get; set; }
            [VRCForgeInput("Ray origin {x,y,z}.", IsRequired = false)] public object origin { get; set; }
            [VRCForgeInput("Ray direction {x,y,z}.", IsRequired = false)] public object direction { get; set; }
            [VRCForgeInput("Positive ray distance.", IsRequired = false)] public float distance { get; set; }
            [VRCForgeInput("Box center {x,y,z}.", IsRequired = false)] public object center { get; set; }
            [VRCForgeInput("Positive box half sizes {x,y,z}.", IsRequired = false)] public object halfExtents { get; set; }
            [VRCForgeInput("World Euler degrees {x,y,z}.", IsRequired = false)] public object rotation { get; set; }
            [VRCForgeInput("Maximum returned hits, 1 to 128.", IsRequired = false)] public int maxItems { get; set; } = 50;
        }

        private static Vector3 Vector(JToken value)
        {
            if (!(value is JObject v) || !new[] { "x", "y", "z" }.All(k =>
                v[k]?.Type == JTokenType.Integer || v[k]?.Type == JTokenType.Float))
                throw new ArgumentException("Expected numeric {x,y,z}.");
            var result = new Vector3((float)v["x"], (float)v["y"], (float)v["z"]);
            if (float.IsNaN(result.sqrMagnitude) || float.IsInfinity(result.sqrMagnitude))
                throw new ArgumentException("Vector must be finite.");
            return result;
        }

        public static object HandleCommand(JObject @params)
        {
            try
            {
                var p = @params.ToObject<Parameters>();
                var scene = string.IsNullOrEmpty(p.scenePath) ? SceneManager.GetActiveScene() : SceneManager.GetSceneByPath(p.scenePath);
                if (!scene.IsValid() || !scene.isLoaded) return VRCForgeToolResult.Failed("Scene is not loaded.");
                if (@params["layerMask"]?.Type != JTokenType.Integer || p.maxItems < 1 || p.maxItems > 128
                    || !Enum.TryParse(p.triggerPolicy, out QueryTriggerInteraction policy)
                    || !Enum.IsDefined(typeof(QueryTriggerInteraction), policy) || policy.ToString() != p.triggerPolicy)
                    return VRCForgeToolResult.Failed("Invalid mask, trigger policy or maxItems.");
                var physics = scene.GetPhysicsScene();
                var ray = p.queryType == "raycast";
                if (!ray && p.queryType != "overlapBox") return VRCForgeToolResult.Failed("Unknown queryType.");
                var position = Vector(@params[ray ? "origin" : "center"]);
                var vector = Vector(@params[ray ? "direction" : "halfExtents"]);
                var rotation = ray ? Quaternion.identity : Quaternion.Euler(Vector(@params["rotation"]));
                if (ray ? vector.normalized == Vector3.zero || !(p.distance > 0) || float.IsInfinity(p.distance)
                        : vector.x <= 0 || vector.y <= 0 || vector.z <= 0)
                    return VRCForgeToolResult.Failed("A ray needs direction and positive distance. Box half sizes must be positive.");

                // Additive scenes may share physics. Filter before limiting and report saturated buffers.
                Physics.SyncTransforms();
                var hits = new List<JObject>();
                int capacity = p.maxItems + 1, count;
                while (true)
                {
                    var rays = ray ? new RaycastHit[capacity] : null;
                    var overlaps = ray ? null : new Collider[capacity];
                    count = ray ? physics.Raycast(position, vector.normalized, rays, p.distance, p.layerMask, policy)
                                : physics.OverlapBox(position, vector, overlaps, rotation, p.layerMask, policy);
                    if (count == capacity && capacity < 8192) { capacity = Math.Min(8192, capacity * 2); continue; }
                    for (int i = 0; i < count; i++)
                    {
                        var collider = ray ? rays[i].collider : overlaps[i];
                        if (collider == null || collider.gameObject.scene != scene) continue;
                        var go = collider.gameObject;
                        var hit = new JObject {
                            ["gameObjectPath"] = ComponentCrudCore.GetHierarchyPath(go.transform),
                            ["globalObjectId"] = GlobalObjectId.GetGlobalObjectIdSlow(go).ToString(),
                            ["colliderGlobalObjectId"] = GlobalObjectId.GetGlobalObjectIdSlow(collider).ToString(),
                            ["colliderType"] = collider.GetType().FullName, ["layer"] = go.layer, ["isTrigger"] = collider.isTrigger };
                        if (ray)
                        {
                            var point = rays[i].point;
                            var normal = rays[i].normal;
                            hit["distance"] = rays[i].distance;
                            hit["point"] = new JObject { ["x"] = point.x, ["y"] = point.y, ["z"] = point.z };
                            hit["normal"] = new JObject { ["x"] = normal.x, ["y"] = normal.y, ["z"] = normal.z };
                        }
                        hits.Add(hit);
                    }
                    break;
                }
                if (ray) hits.Sort((a, b) => a.Value<float>("distance").CompareTo(b.Value<float>("distance")));
                var truncated = count == capacity || hits.Count > p.maxItems;
                return VRCForgeToolResult.Completed("Scene physics queried.", new {
                    scenePath = scene.path, sceneHandle = scene.handle, p.queryType, p.layerMask, p.triggerPolicy,
                    hits = hits.Take(p.maxItems).ToArray(), returnedCount = Math.Min(hits.Count, p.maxItems),
                    truncated, complete = !truncated, bufferSaturated = count == capacity
                });
            }
            catch (Exception ex) { return VRCForgeToolResult.FailedWithException("Physics query failed: " + ex.Message, ex); }
        }
    }
}
