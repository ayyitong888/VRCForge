using UnityEngine;

namespace VRCForge.Editor
{
    internal sealed class WardrobeSceneSaveScope
    {
        private readonly SavedSceneSnapshot scene;

        internal bool TouchedScene => scene != null;

        internal WardrobeSceneSaveScope(GameObject target)
        {
            if (target != null)
                scene = ComponentCrudCore.ResolveSavedSceneFor(target);
        }

        internal void Save()
        {
            if (scene != null)
                ComponentCrudCore.MarkSceneDirtyAndResolve(scene);
        }
    }
}
