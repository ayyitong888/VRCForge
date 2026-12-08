import base64
from copy import deepcopy

import pytest
from backend.unity import scene as unity_scene
from backend.host import composition as server
from test_texture_asset_preview import preview_env, ASSET


@pytest.fixture
def owned_preview(preview_env):
    project, _path, _core, registry, _invoke = preview_env
    gateway_token = server.AGENT_GATEWAY.resources.context.set("runtime:media-owner")
    registry_token = registry.context.set("runtime:media-owner")
    try:
        preview = unity_scene.get_asset_info_sync({"projectPath": str(project), "assetPath": ASSET,
                                             "includePreview": True}, registry=registry)["preview"]
        yield project, registry, preview
    finally:
        registry.context.reset(registry_token)
        server.AGENT_GATEWAY.resources.context.reset(gateway_token)


def test_native_tool_resource_reader_returns_verified_pixels_without_reopening_source(owned_preview):
    project, registry, preview = owned_preview
    expected = registry.read(preview["resourceUri"])
    (project / ASSET).unlink()
    actual = server.RUNTIME_PLANNER._tool_image_reader(preview, str(project))
    verified = actual["contents"][0].pop("_verifiedImage")
    assert verified.data == base64.b64decode(expected["contents"][0]["blob"], validate=True)
    assert verified.dimensions == (64, 32) and verified.mime == "image/png"
    assert verified.uri == preview["resourceUri"]
    assert actual == expected
    assert base64.b64decode(actual["contents"][0]["blob"], validate=True).startswith(b"\x89PNG\r\n\x1a\n")


@pytest.mark.parametrize("invalid", ["other-session", "no-session", "other-project", "wrong-sha", "wrong-guid", "wrong-schema"])
def test_native_tool_resource_reader_rejects_unowned_or_unbound_preview(owned_preview, tmp_path, invalid):
    project, _registry, original = owned_preview
    preview = deepcopy(original)
    token = None
    if invalid == "other-session":
        token = server.AGENT_GATEWAY.resources.context.set("runtime:other")
    elif invalid == "no-session":
        token = server.AGENT_GATEWAY.resources.context.set(None)
    elif invalid == "other-project":
        project = tmp_path / "different-project"
    elif invalid == "wrong-sha":
        preview.pop("sha256", None)
        stored = _registry.read(original["resourceUri"])["contents"][0]
        resolved = server.RUNTIME_PLANNER._tool_image_reader(preview, str(project))["contents"][0]
        assert resolved["_verifiedImage"].data == base64.b64decode(stored["blob"], validate=True)
        assert resolved["_meta"] == stored["_meta"]
        return
    elif invalid == "wrong-guid":
        preview["assetGuid"] = "0" * 32
    elif invalid == "wrong-schema":
        preview["schema"] = "not-a-preview"
    try:
        with pytest.raises(ValueError):
            server.RUNTIME_PLANNER._tool_image_reader(preview, str(project))
    finally:
        if token is not None:
            server.AGENT_GATEWAY.resources.context.reset(token)
