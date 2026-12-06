from unity_core_test_source import tool_metadata


def test_registered_flatten_has_an_explicit_core_preview_lane():
    previews = tool_metadata("PreviewMode", "VRCForgePreviewMode")
    assert previews["vrc_flatten_material_variant"] == "Explicit"
