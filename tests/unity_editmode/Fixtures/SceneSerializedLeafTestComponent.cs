using System;
using UnityEngine;

namespace VRCForge.Tests.EditMode
{
    public sealed class SceneSerializedLeafTestComponent : MonoBehaviour
    {
        [Serializable]
        public sealed class Settings
        {
            public float weight = 0.25f;
        }

        [SerializeReference]
        public Settings settings = new Settings();

        [Serializable]
        public struct CustomShape
        {
            public float radius;
            public Vector3 offset;
        }

        public Matrix4x4 matrix = Matrix4x4.identity;
        public CustomShape shape = new CustomShape { radius = 3.25f, offset = Vector3.up };
        public int count;
        public Settings[] entries = Array.Empty<Settings>();
    }
}
