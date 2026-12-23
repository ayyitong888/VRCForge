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

        public int count;
        public Settings[] entries = Array.Empty<Settings>();
    }
}
