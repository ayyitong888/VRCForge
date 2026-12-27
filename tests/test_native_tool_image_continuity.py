from __future__ import annotations

import base64
import hashlib
import io
import json
import uuid
from urllib.parse import parse_qs, urlsplit

import pytest
from PIL import Image

from backend.unity import scene as unity_scene
from backend.host import composition as server
from native_tool_images import bind_tool_images, collect_tool_images
from responses_native_protocol import build_responses_input
from scene_capture_preview import publish_scene_capture_preview
from backend.agent.contracts import PlannerTurnMetadata
from backend.agent.planner import RuntimePlannerService
from tests.native_planner_fixture import make_native_planner_turn
from test_native_context_guard import _Catalog, _Desktop, _NativeModel, _Turn
from test_texture_asset_preview import ASSET, preview_env


@pytest.fixture
def image_sources(preview_env, tmp_path):
    project, texture_path, _core, registry, _invoke = preview_env
    context_id = "runtime:native-tool-image-continuity"
    gateway_context = server.AGENT_GATEWAY.resources.context.set(context_id)
    registry_context = registry.context.set(context_id)
    try:
        texture = unity_scene.get_asset_info_sync({
            "projectPath": str(project),
            "assetPath": ASSET,
            "includePreview": True,
            "previewMaxSize": 32,
        }, registry=registry)["preview"]

        capture_dir = tmp_path / "approved-captures"
        capture_dir.mkdir()
        scenes = []
        for index, color in enumerate(((250, 20, 30, 255), (20, 240, 40, 255), (10, 30, 245, 255))):
            image_path = capture_dir / f"scene-{index}.png"
            Image.new("RGBA", (48, 32), color).save(image_path, format="PNG")
            scenes.append(publish_scene_capture_preview(
                registry,
                image_path,
                str(project),
                {"sessionId": "session-fixture", "approvalId": f"approval-{index}"},
                context_id,
            ))
        yield project, texture_path, registry, texture, scenes
    finally:
        registry.context.reset(registry_context)
        server.AGENT_GATEWAY.resources.context.reset(gateway_context)


def _step(tool, result, action_id):
    return {
        "tool": tool,
        "kind": "skill",
        "status": "executed",
        "actionId": action_id,
        "outcome": {"status": "ok"},
        "result": {"ok": True, **result},
    }


def _scene_step(preview, action_id):
    return _step("vrcforge_capture_screenshot", {"preview": preview}, action_id)


def _texture_step(preview, action_id):
    return _step("vrcforge_get_asset_info", {"preview": preview}, action_id)


def _image_parts(content):
    return [part for part in content if isinstance(part, dict) and part.get("type") == "image_url"]


def test_repeated_capture_binds_each_png_to_its_own_call(image_sources):
    project, _, registry, _, scenes = image_sources
    steps = [{**_scene_step(preview, "same-operation"), "toolCallId": call, "turnId": "current"}
             for call, preview in zip(("before", "after"), scenes)]
    receipt = json.dumps({"observations": [{"actionId": "same-operation"}]})
    messages = [{"role": "tool", "tool_call_id": call, "content": receipt} for call in ("before", "after")]
    content = collect_tool_images(steps, server.RUNTIME_PLANNER._tool_image_reader, str(project))
    bound = bind_tool_images({"messages": messages}, content, active_turn_start=0)
    sdk = build_responses_input(bound["messages"])
    order = []
    for item in sdk:
        if item.get("type") == "function_call_output":
            order.append(item["call_id"])
        elif isinstance(item.get("content"), list):
            order.extend(part["image_url"] for part in item["content"] if part["type"] == "input_image")
    expected_images = ["data:image/png;base64," + registry.read(step["result"]["preview"]["resourceUri"])["contents"][0]["blob"]
                       for step in steps]
    assert order == ["before", "after", *expected_images]
    captions = [json.loads(item["content"][item["content"].index("{"):]) for item in sdk if item.get("role") == "developer"]
    assert [caption["toolCallId"] for caption in captions] == ["before", "after"]
    from vrchat_blendshape_agent import _native_messages_to_anthropic
    blocks = _native_messages_to_anthropic(bound["messages"])[0]["content"]
    assert [block["tool_use_id"] for block in blocks[:2]] == ["before", "after"]
    assert [block["source"]["data"] for block in blocks if block["type"] == "image"] == [
        url.split(",")[1] for url in expected_images]


@pytest.mark.parametrize("system_role", ["system", "developer"])
def test_screenshot_and_sibling_read_finish_before_media(image_sources, system_role):
    project, _, _, _, scenes = image_sources
    steps = [{**_scene_step(preview, "screens"), "toolCallId": "capture"} for preview in scenes]
    content = collect_tool_images(steps, server.RUNTIME_PLANNER._tool_image_reader, str(project))
    calls = [{"id": name, "type": "function", "function": {"name": name, "arguments": "{}"}}
             for name in ("capture", "inspect")]
    messages = [{"role": "assistant", "content": None, "tool_calls": calls},
                {"role": "tool", "tool_call_id": "capture", "content": "two frames"},
                {"role": "tool", "tool_call_id": "inspect", "content": "targets"},
                {"role": "system", "content": "next state"}]
    bound = bind_tool_images({"messages": messages}, content)
    assert [(item["role"], item.get("tool_call_id"), bool(item.get("runtimeToolMedia")))
            for item in bound["messages"]] == [
        ("assistant", None, False),
        ("tool", "capture", False),
        ("tool", "inspect", False),
        ("system", None, True),
        ("system", None, False),
    ]
    items = build_responses_input(bound["messages"], namespace=None, system_role=system_role)
    assert [(item.get("type"), item.get("call_id")) for item in items[:4]] == [
        ("function_call", "capture"), ("function_call", "inspect"),
        ("function_call_output", "capture"), ("function_call_output", "inspect")]
    assert [item["role"] for item in items[4:]] == [system_role, "user", system_role]
    assert sum(part["type"] == "input_image" for part in items[5]["content"]) == len(scenes)
    assert items[-1]["content"] == "next state"


def test_parallel_screenshot_keeps_sibling_receipts_contiguous_across_protocols_and_quoting(image_sources):
    from backend.context.instructions import quote_tool_history_without_reasoning
    from test_provider_protocol_clients import _native_chat_settings
    from vrchat_blendshape_agent import (
        _native_messages_to_anthropic,
        _native_messages_to_gemini,
        build_openai_compatible_request_payload,
    )

    project, _, _, _, scenes = image_sources
    steps = [{**_scene_step(preview, "screens"), "toolCallId": "capture"} for preview in scenes]
    content = collect_tool_images(steps, server.RUNTIME_PLANNER._tool_image_reader, str(project))
    calls = [{"id": name, "type": "function", "function": {"name": name, "arguments": "{}"}}
             for name in ("capture", "inspect")]
    messages = [{"role": "assistant", "content": None, "tool_calls": calls},
                {"role": "tool", "tool_call_id": "capture", "content": json.dumps({"frames": len(scenes)})},
                {"role": "tool", "tool_call_id": "inspect", "content": json.dumps({"targets": ["Avatar"]})},
                {"role": "system", "content": "next state"}]
    bound = bind_tool_images({"messages": messages}, content)

    quoted = quote_tool_history_without_reasoning(bound["messages"])
    assert [item for item in quoted if item.get("role") == "tool"] == []
    prior_events = json.loads(quoted[0]["content"].split(": ", 1)[1])["priorToolEvents"]
    assert [event.get("tool_call_id") for event in prior_events if event.get("role") == "tool"] == ["capture", "inspect"]
    assert quoted[1].get("runtimeToolMedia") is True and len(quoted[1]["runtimeTurnMedia"]) == len(scenes)
    assert quoted[2]["content"] == "next state"

    chat = build_openai_compatible_request_payload(
        _native_chat_settings(), "sys", native_messages=bound["messages"],
    )["messages"]
    assert [(item["role"], item.get("tool_call_id")) for item in chat[:4]] == [
        ("assistant", None), ("tool", "capture"), ("tool", "inspect"), ("system", None)]
    assert chat[4]["role"] == "user" and sum(part["type"] == "image_url" for part in chat[4]["content"]) == len(scenes)
    assert chat[-1]["content"] == "next state"

    anthropic = _native_messages_to_anthropic(bound["messages"])
    assert [block["type"] for block in anthropic[0]["content"]] == ["tool_use", "tool_use"]
    assert [block.get("tool_use_id") for block in anthropic[1]["content"][:2]] == ["capture", "inspect"]
    assert sum(block["type"] == "image" for block in anthropic[1]["content"]) == len(scenes)

    gemini_contents, gemini_system = _native_messages_to_gemini(bound["messages"])
    assert "next state" in gemini_system
    assert [list(part)[0] for part in gemini_contents[0]["parts"]] == ["functionCall", "functionCall"]
    assert [part["functionResponse"]["name"] for part in gemini_contents[1]["parts"][:2]] == ["capture", "inspect"]
    assert sum("inline_data" in part for part in gemini_contents[1]["parts"]) == len(scenes)


def _source_captions(content):
    return [
        part["text"]
        for part in content
        if isinstance(part, dict) and part.get("type") == "text"
        and "VRCForge tool image observation" in str(part.get("text") or "")
    ]


@pytest.mark.parametrize("scene_first", [True, False])
def test_latest_scene_and_texture_survive_tool_order_and_duplicate_texture_reads(image_sources, scene_first):
    project, _texture_path, _registry, texture, scenes = image_sources
    scene = _scene_step(scenes[0], "scene-latest")
    texture_old = _texture_step(texture, "texture-old")
    texture_latest = _texture_step(texture, "texture-latest")
    steps = [scene, texture_old, texture_latest] if scene_first else [texture_old, texture_latest, scene]

    content = collect_tool_images(steps, server.RUNTIME_PLANNER._tool_image_reader, str(project))

    images = _image_parts(content)
    captions = _source_captions(content)
    assert len(images) == len(captions) == 2
    assert sum(texture["resourceUri"] in caption for caption in captions) == 1
    assert sum(scenes[0]["resourceUri"] in caption for caption in captions) == 1
    texture_caption = next(caption for caption in captions if texture["resourceUri"] in caption)
    assert "texture-latest" in texture_caption
    assert all(len(base64.b64decode(part["image_url"]["url"].partition(",")[2], validate=True)) <= 1024 * 1024
               for part in images)


def test_repeated_scene_source_deduplicates_and_latest_reference_replaces_old(image_sources):
    project, _texture_path, _registry, texture, scenes = image_sources
    steps = [
        _scene_step(scenes[0], "scene-old"),
        _texture_step(texture, "texture-once"),
        _scene_step(scenes[0], "scene-latest"),
    ]

    content = collect_tool_images(steps, server.RUNTIME_PLANNER._tool_image_reader, str(project))

    captions = _source_captions(content)
    images = _image_parts(content)
    assert len(captions) == len(images) == 2
    scene_caption = next(caption for caption in captions if scenes[0]["resourceUri"] in caption)
    assert "scene-latest" in scene_caption
    assert "scene-old" not in scene_caption


def test_many_texture_repeats_do_not_crowd_out_distinct_scene_images(image_sources):
    project, _texture_path, _registry, texture, scenes = image_sources
    steps = [_scene_step(scenes[0], "scene-keep")]
    steps.extend(_texture_step(texture, f"texture-repeat-{index}") for index in range(8))
    steps.extend(_scene_step(preview, f"scene-extra-{index}") for index, preview in enumerate(scenes[1:]))

    content = collect_tool_images(steps, server.RUNTIME_PLANNER._tool_image_reader, str(project))

    captions = _source_captions(content)
    images = _image_parts(content)
    assert len(captions) == len(images) == 4
    assert any(texture["resourceUri"] in caption for caption in captions)
    assert all(any(preview["resourceUri"] in caption for caption in captions) for preview in scenes)
    assert all(len(base64.b64decode(part["image_url"]["url"].partition(",")[2], validate=True)) <= 1024 * 1024
               for part in images)


def test_scene_batches_keep_the_prefix_without_rereading_prior_pixels(image_sources, tmp_path):
    from backend.sessions.tool_media import ToolMediaHistory
    from native_tool_images import ToolMediaBatch
    project, _texture_path, registry, _texture, scenes = image_sources
    capture_dir = tmp_path / "more-approved-captures"
    capture_dir.mkdir()
    previews = list(scenes)
    for index in range(5):
        color = (100 + 10 * index, 110, 120, 255)
        extra_path = capture_dir / f"extra-scene-{index}.png"
        Image.new("RGBA", (24, 16), color).save(extra_path, format="PNG")
        previews.append(publish_scene_capture_preview(
            registry,
            extra_path,
            str(project),
            {"sessionId": "session-fixture", "approvalId": f"approval-extra-{index}"},
            "runtime:native-tool-image-continuity",
        ))
    steps = [_scene_step(preview, f"scene-{index}") for index, preview in enumerate(previews)]

    reads = []

    def read(preview, path):
        reads.append(preview["resourceUri"])
        return server.RUNTIME_PLANNER._tool_image_reader(preview, path)

    history = ToolMediaHistory("fixture")
    previous = []
    for end in range(4, 9):
        reads.clear()
        batch = ToolMediaBatch(history, steps[:end], read, str(project), 0)
        request = batch.bind({"messages": [{"role": "system", "content": "Current runtime state (data): {}"}]}, 0)
        batch.remember(request)
        current = request["messages"][:-1]
        labels = [json.loads(line.split(": ", 1)[1]) for m in current for line in m["content"].splitlines()]
        assert [d["sourceUri"] for d in labels] == [p["resourceUri"] for p in previews[:end]]
        images = [part for m in current for part in m["runtimeTurnMedia"]]
        assert len(images) == end
        assert all(len(base64.b64decode(part["image_url"]["url"].partition(",")[2], validate=True)) <= 1024 * 1024
                   for part in images)
        assert len(reads) == (4 if end == 4 else 1)
        assert current[:len(previous)] == previous
        previous = current


def test_latest_authentication_failure_is_unavailable_and_never_reuses_older_same_identity(image_sources):
    project, _texture_path, _registry, texture, _scenes = image_sources
    steps = [
        _texture_step(texture, "texture-valid-old"),
        _texture_step(texture, "texture-invalid-latest"),
    ]
    reads = []
    gateway_context = server.AGENT_GATEWAY.resources.context.set("runtime:unauthorized-context")
    try:
        def record_read(preview, project_path):
            reads.append(preview["resourceUri"])
            return server.RUNTIME_PLANNER._tool_image_reader(preview, project_path)

        content = collect_tool_images(steps, record_read, str(project))
    finally:
        server.AGENT_GATEWAY.resources.context.reset(gateway_context)

    assert not _image_parts(content)
    assert len(content) == 1
    assert "image unavailable" in content[0]["text"].lower()
    assert "texture-invalid-latest" in content[0]["text"]
    assert reads == [texture["resourceUri"]]


def test_latest_texture_revision_replaces_same_base_resource_and_keeps_scene(image_sources):
    project, texture_path, _registry, original_texture, scenes = image_sources
    Image.new("RGBA", (64, 32), (210, 40, 220, 255)).save(texture_path, format="PNG")
    latest_texture = unity_scene.get_asset_info_sync({
        "projectPath": str(project),
        "assetPath": ASSET,
        "includePreview": True,
        "previewMaxSize": 32,
    }, registry=_registry)["preview"]
    old_uri = urlsplit(original_texture["resourceUri"])
    latest_uri = urlsplit(latest_texture["resourceUri"])
    assert (old_uri.scheme, old_uri.netloc, old_uri.path) == (latest_uri.scheme, latest_uri.netloc, latest_uri.path)
    assert parse_qs(old_uri.query)["revision"] != parse_qs(latest_uri.query)["revision"]

    reads = []

    def record_read(preview, project_path):
        reads.append(preview["resourceUri"])
        return server.RUNTIME_PLANNER._tool_image_reader(preview, project_path)

    content = collect_tool_images(
        [
            _texture_step(original_texture, "texture-old-revision"),
            _scene_step(scenes[0], "scene-stays"),
            _texture_step(latest_texture, "texture-new-revision"),
        ],
        record_read,
        str(project),
    )

    captions = _source_captions(content)
    images = _image_parts(content)
    assert len(captions) == len(images) == 2
    texture_caption = next(caption for caption in captions if latest_texture["resourceUri"] in caption)
    assert "texture-new-revision" in texture_caption
    assert original_texture["resourceUri"] not in texture_caption
    assert scenes[0]["resourceUri"] in " ".join(captions)
    assert set(reads) == {latest_texture["resourceUri"], scenes[0]["resourceUri"]}
    assert original_texture["resourceUri"] not in reads


@pytest.mark.parametrize("hash_mode", ["missing", "incorrect"])
def test_preview_descriptor_hashes_are_not_required_for_current_resource(image_sources, hash_mode):
    project, _texture_path, _registry, texture, scenes = image_sources
    tampered_latest = dict(texture)
    scene = dict(scenes[0])
    for preview in (tampered_latest, scene):
        for key in ("sha256", "sourceSha256"):
            if hash_mode == "missing":
                preview.pop(key, None)
            else:
                preview[key] = "0" * 64
    reads = []

    def record_read(preview, project_path):
        reads.append(preview["resourceUri"])
        return server.RUNTIME_PLANNER._tool_image_reader(preview, project_path)

    content = collect_tool_images(
        [
            _texture_step(texture, "texture-valid-old"),
            _scene_step(scene, "scene-valid"),
            _texture_step(tampered_latest, "texture-tampered-new"),
        ],
        record_read,
        str(project),
    )

    captions = _source_captions(content)
    images = _image_parts(content)
    assert len(images) == 2
    assert len(captions) == 2
    assert all("image unavailable" not in caption.lower() for caption in captions)
    assert "texture-tampered-new" in " ".join(captions)
    assert "texture-valid-old" not in " ".join(captions)
    assert scenes[0]["resourceUri"] in " ".join(captions)
    assert scenes[0]["resourceUri"] in reads
    assert texture["resourceUri"] in reads


def test_native_texture_and_scene_resources_are_read_and_decoded_once(image_sources, monkeypatch):
    project, _texture_path, registry, texture, scenes = image_sources
    calls = {"validate": 0, "gateway_read": 0, "image_open": 0}
    original_validate = registry.validate_reference
    original_gateway_read = server.AGENT_GATEWAY.resources.read_mcp_resource
    original_image_open = Image.open

    def validate(*args, **kwargs):
        calls["validate"] += 1
        return original_validate(*args, **kwargs)

    def gateway_read(*args, **kwargs):
        calls["gateway_read"] += 1
        return original_gateway_read(*args, **kwargs)

    def image_open(*args, **kwargs):
        calls["image_open"] += 1
        return original_image_open(*args, **kwargs)

    monkeypatch.setattr(registry, "validate_reference", validate)
    monkeypatch.setattr(server.AGENT_GATEWAY.resources, "read_mcp_resource", gateway_read)
    monkeypatch.setattr(Image, "open", image_open)
    content = collect_tool_images(
        [_texture_step(texture, "texture-once"), _scene_step(scenes[0], "scene-once")],
        server.RUNTIME_PLANNER._tool_image_reader,
        str(project),
    )

    assert len(_image_parts(content)) == 2
    assert calls == {"validate": 2, "gateway_read": 0, "image_open": 2}


@pytest.mark.parametrize("kind", ["scene", "texture"])
def test_animated_png_with_valid_resource_hash_is_unavailable(image_sources, kind):
    project, _texture_path, registry, texture, scenes = image_sources
    output = io.BytesIO()
    frames = [Image.new("RGBA", (48, 32), color) for color in ((255, 0, 0, 255), (0, 0, 255, 255))]
    frames[0].save(output, format="PNG", save_all=True, append_images=frames[1:], duration=100, loop=0)
    png = output.getvalue()
    context_id = server.AGENT_GATEWAY.resources.context.get()
    if kind == "scene":
        capture_id = str(uuid.uuid4())
        record = registry.publish(
            base_uri=f"vrcforge://scene-capture-preview/{capture_id}",
            name="Animated preview test",
            resource_type="scene_capture_preview",
            data={
                "schema": "vrcforge.scene_capture_preview.v1",
                "captureId": capture_id,
                "sourceSha256": "0" * 64,
                "sha256": hashlib.sha256(png).hexdigest(),
                "width": 48,
                "height": 32,
                "mimeType": "image/png",
                "pngBase64": base64.b64encode(png).decode("ascii"),
            },
            identity={
                "projectRoot": str(project),
                "captureId": capture_id,
                "sessionId": "session-fixture",
                "approvalId": "approval-animated-preview",
            },
            source_mode="approved_scene_capture",
            refresh_rule="Test fixture.",
            context_id=context_id,
        )
        preview = {
            "schema": "vrcforge.scene_capture_preview.v1",
            "captureId": capture_id,
            "resourceUri": record["uri"],
            "mimeType": "image/png",
            "width": 48,
            "height": 32,
        }
        step = _scene_step(preview, "scene-animated")
    else:
        identity = registry.validate_reference(
            texture["resourceUri"], expected_type="texture_asset_preview", context_id=context_id,
            expected_identity={"assetPath": texture["assetPath"], "assetGuid": texture["assetGuid"]},
        )["identity"]
        record = registry.publish(
            base_uri="vrcforge://texture-preview/animated-hash-test",
            name="Animated texture preview test",
            resource_type="texture_asset_preview",
            data={
                "schema": "vrcforge.texture_asset_preview.v1",
                "assetPath": texture["assetPath"],
                "assetGuid": texture["assetGuid"],
                "sourceSha256": "0" * 64,
                "sha256": hashlib.sha256(png).hexdigest(),
                "width": 48,
                "height": 32,
                "mimeType": "image/png",
                "pngBase64": base64.b64encode(png).decode("ascii"),
            },
            identity=identity,
            source_mode="captured_asset_source_image",
            refresh_rule="Test fixture.",
            context_id=context_id,
        )
        preview = {
            "schema": "vrcforge.texture_asset_preview.v1",
            "assetPath": texture["assetPath"],
            "assetGuid": texture["assetGuid"],
            "resourceUri": record["uri"],
            "mimeType": "image/png",
            "width": 48,
            "height": 32,
        }
        step = _texture_step(preview, "texture-animated")

    content = collect_tool_images([step], server.RUNTIME_PLANNER._tool_image_reader, str(project))

    assert not _image_parts(content)
    assert any("image unavailable" in caption.lower() for caption in _source_captions(content))


def test_real_native_planner_and_responses_input_receive_two_images_without_history_payload(image_sources):
    project, _texture_path, _registry, texture, scenes = image_sources
    steps = [
        _scene_step(scenes[0], "scene-provider"),
        _texture_step(texture, "texture-provider"),
    ]
    model = _NativeModel()
    planner = RuntimePlannerService(
        catalog=_Catalog(),
        desktop=_Desktop(),
        model=model,
        turn=_Turn(PlannerTurnMetadata(verified_context_limit=100_000)),
        tool_image_reader=server.RUNTIME_PLANNER._tool_image_reader,
    )
    native = make_native_planner_turn(planner, "Compare the scene and texture previews.")
    usage = {}

    with planner.turn_scope.bind({"provider": "fixture", "model": "native"}):
        planner.plan_agent_turn(
            "Compare the scene and texture previews.",
            {"projectPath": str(project)},
            {},
            loop_state=steps,
            context_usage=usage,
            native_turn=native,
        )

    assert len(model.requests) == 1
    request = model.requests[0]
    messages = request["messages"]
    request_images = [part for message in messages if message.get("runtimeToolMedia") and message["role"] == "system"
                      for part in message["runtimeTurnMedia"] if part.get("type") == "image_url"]
    assert len(request_images) == 2
    responses_input = build_responses_input(messages)
    response_images = [part for item in responses_input for part in item.get("content", [])
                       if isinstance(part, dict) and part.get("type") == "input_image"]
    assert len(response_images) == 2
    assert "data:image/" not in json.dumps(native.messages())
    assert all(preview["resourceUri"] not in json.dumps(native.messages()) for preview in [texture, scenes[0]])
