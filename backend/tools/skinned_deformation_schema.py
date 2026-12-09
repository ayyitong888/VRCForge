"""Canonical arguments for regional deformation and garment-fit inspection."""


def build_skinned_deformation_schema(project_path, game_object_path, bone_regions):
    exact_path = {**game_object_path, "minLength": 1}
    path_list = {"type": "array", "minItems": 1, "uniqueItems": True, "items": exact_path}
    names = {"type": "array", "minItems": 1, "uniqueItems": True,
             "items": {"type": "string", "minLength": 1}}
    plane_vector = {"type": "object", "additionalProperties": False, "required": ["x", "y", "z"],
                    "properties": {axis: {"type": "number"} for axis in ("x", "y", "z")}}
    chest_only = ("chestBlendshapeNames", "exclusiveChestBlendshapeNames", "measureChestShape", "orderedLayerRendererPaths")
    clothing_regions = [region for region in bone_regions if region.rsplit("_", 1)[0] in {"upper_arm", "forearm", "thigh", "calf"}]
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["projectPath", "gameObjectPath", "componentIndex"],
        "dependentRequired": {
            "referenceGameObjectPath": ["boneRegion"],
            "clothingRendererPaths": ["boneRegion"],
            "referencePlane": ["boneRegion"],
            "footwearRendererPaths": ["referencePlane"],
            "chestBlendshapeNames": ["boneRegion", "referenceGameObjectPath"],
            "exclusiveChestBlendshapeNames": ["chestBlendshapeNames"],
            "measureChestShape": ["chestBlendshapeNames"],
            "orderedLayerRendererPaths": ["boneRegion"],
        },
        "allOf": [
            {"if": {"required": ["referencePlane"]},
             "then": {"properties": {"boneRegion": {"enum": ["foot_left", "foot_right"]}}}},
            {"if": {"required": ["clothingRendererPaths"]},
             "then": {"properties": {"boneRegion": {"enum": clothing_regions}}}},
            {"if": {"anyOf": [{"required": [key]} for key in chest_only]},
             "then": {"properties": {"boneRegion": {"const": "chest"}}}},
        ],
        "properties": {
            "projectPath": project_path,
            "gameObjectPath": game_object_path,
            "componentIndex": {"type": "integer", "minimum": 0, "default": 0},
            "boneRegion": {"type": "string", "enum": bone_regions,
                           "description": "Measure the exact humanoid region on the evaluated renderer with clothing and drivers left active."},
            "includeSuspectBlendshapes": {"type": "boolean", "default": True,
                                           "description": "For a region with abnormal geometry, report up to five active shape keys ranked by vertex displacement. Set false to disable."},
            "referenceGameObjectPath": {**exact_path, "description": "Separate exact scene renderer with the same indexed rest geometry and matched pose."},
            "clothingRendererPaths": {**path_list, "minItems": 0, "description": "Exact verified skinned clothing renderers for limb coverage. Exclude accessories. Pass an empty list only after verifying there is no clothing."},
            "footwearRendererPaths": {**path_list, "description": "Exact footwear renderer paths for signed sole heights and shoe-surface comparison."},
            "referencePlane": {
                "type": "object", "additionalProperties": False, "required": ["point", "normal"],
                "properties": {key: plane_vector for key in ("point", "normal")},
                "description": "World point and nonzero normal defining a signed foot reference plane.",
            },
            "chestBlendshapeNames": {**names, "description": "Exact shape names defining chest measurement landmarks on the current and reference renderer."},
            "exclusiveChestBlendshapeNames": {**names, "description": "Exact alternatives proven mutually exclusive by the author's default animation. Omit for authored combinations."},
            "measureChestShape": {"type": "boolean", "default": True, "description": "Set false when chest shape metrics do not apply. Circumference and signed projection remain measurable."},
            "orderedLayerRendererPaths": {**path_list, "description": "Exact hierarchy paths ordered from nearest the body to outermost. Include disabled declared layers so the receipt can report them separately."},
        },
    }
