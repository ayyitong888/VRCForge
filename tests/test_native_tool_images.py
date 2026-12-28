import base64
import hashlib
import io
import json

from PIL import Image

import native_tool_images
from native_request_composition import attach_native_request_composition
from native_tool_images import bind_tool_images, collect_tool_images


def _png(size=(8, 6), color=(24, 80, 160, 255)):
    output = io.BytesIO()
    Image.new("RGBA", size, color).save(output, format="PNG")
    return output.getvalue()


def _image_content(png, *, uri=""):
    image = {
        "type": "image",
        "data": base64.b64encode(png).decode("ascii"),
        "mimeType": "image/png",
    }
    if uri:
        image["uri"] = uri
    return image


def _successful_step(tool, result, *, action_id="action-1"):
    return {
        "tool": tool,
        "status": "succeeded",
        "actionId": action_id,
        "outcome": {"status": "succeeded"},
        "result": result,
    }


def test_missing_and_revised_images_do_not_consume_valid_batch_slots():
    frames = [_image_content(_png(color=(i, 80, 160, 255)), uri=f"vrcforge://preview/{i}") for i in range(6)]
    invalid = {**frames[0], "uri": frames[0]["uri"] + "?revision=2", "data": "!"}
    steps = [_successful_step("capture", {"content": [*frames, invalid]})]
    parts = collect_tool_images(steps, None, "")
    assert [p["image_url"]["url"].split(",")[1] for p in parts if p["type"] == "image_url"] == [
        f["data"] for f in frames[1:]
    ]
    assert "image unavailable" in parts[-1]["text"] and invalid["uri"] in parts[-1]["text"]


def test_inline_images_are_frozen_on_first_dispatch_and_fresh_receipts_revalidate(monkeypatch):
    from backend.sessions.tool_media import ToolMediaHistory
    frames = [_image_content(_png(color=(i, 80, 160, 255))) for i in range(8)]
    frames[0]["windowCapture"] = {"windowHandle": 7, "title": "Popup"}
    frames[0]["sha256"] = "unchanged"
    frames[1].update(width=8, height=6)
    steps = [{"tool": "capture", "toolCallId": str(i), "status": "failed" if i == 0 else "executed",
              "result": {"content": [frame]}} for i, frame in enumerate(frames)]
    decoded = []
    decode = native_tool_images._decode_image_content

    def track(item):
        decoded.append(item)
        return decode(item)

    monkeypatch.setattr(native_tool_images, "_decode_image_content", track)
    history = ToolMediaHistory("project")
    request = {"messages": [{"role": "system", "content": "Current runtime state (data): {}"}]}
    batch = native_tool_images.ToolMediaBatch(history, steps, None, "project", 0)
    first = batch.bind(request, 0)
    batch.remember(first)
    assert len(decoded) == len(frames)
    assert [row["runtimeTurnMedia"][0]["image_url"]["url"].split(",")[1]
            for row in first["messages"][:-1]] == [f["data"] for f in frames]
    decoded.clear()
    repeat = native_tool_images.ToolMediaBatch(history, steps, None, "project", 0)
    assert repeat.bind(request, 0) == first
    assert not decoded

    # A reused handle or digest cannot make replacement bytes or metadata valid.
    frames[0]["data"] = "!"
    frames[1].update(width=8.0, height=6)
    frames[2]["mimeType"] = "image/jpeg"
    assert native_tool_images.ToolMediaBatch(history, steps, None, "project", 0).bind(request, 0) == first
    revised = [dict(step, toolCallId="new-" + step["toolCallId"]) for step in steps]
    changed = native_tool_images.ToolMediaBatch(history, revised, None, "project", 0).content
    assert changed == collect_tool_images(revised, None, "project")
    assert sum("image unavailable" in p.get("text", "") for p in changed) == 3
    assert [p["image_url"]["url"].split(",")[1] for p in changed if p["type"] == "image_url"] == [
        f["data"] for f in frames[-5:]]


def test_parallel_reply_keeps_earlier_images_and_all_new_angles():
    frames = [_image_content(_png(color=(i, 20, 80, 255))) for i in range(8)]
    steps = [{**_successful_step("capture", {"content": items}), "toolCallId": cid} for cid, items in (
        ("old", frames[:3]), ("pair", frames[3:5]), ("rest", frames[5:]),
    )]
    parts = collect_tool_images(steps, None, "")
    assert [p["image_url"]["url"].split(",")[1] for p in parts[1::2]] == [f["data"] for f in frames]
    assert parts[:6] == collect_tool_images(steps[:1], None, "")


def test_full_size_batch_names_the_frame_omitted_for_payload_size():
    output = io.BytesIO()
    Image.new("RGB", (1100, 1100)).save(output, "PNG", compress_level=0)
    frames = [_image_content(output.getvalue(), uri=f"vrcforge://preview/{i}") for i in range(5)]
    parts = collect_tool_images([_successful_step("capture", {"content": frames})], None, "")
    assert len([p for p in parts if p["type"] == "image_url"]) == 4
    assert "image byte budget" in parts[0]["text"] and frames[0]["uri"] in parts[0]["text"]


def test_retains_distinct_recent_mcp_images_as_typed_provider_content():
    older = _png(color=(0, 0, 0, 255))
    latest = _png(color=(255, 0, 0, 255))
    steps = [
        _successful_step("capture_old", {"content": [_image_content(older)]}, action_id="old"),
        _successful_step("capture_latest", {"content": [_image_content(latest)]}, action_id="latest"),
    ]

    content = collect_tool_images(steps, resource_reader=None, project_path="D:/Project")

    assert len(content) == 4
    assert "capture_old" in content[0]["text"]
    assert content[1]["image_url"]["url"].endswith(base64.b64encode(older).decode("ascii"))
    assert content[2]["type"] == "text"
    assert "capture_latest" in content[2]["text"]
    assert "latest" in content[2]["text"]
    assert "sha256" not in content[2]["text"]
    assert content[3] == {
        "type": "image_url",
        "image_url": {"url": "data:image/png;base64," + base64.b64encode(latest).decode("ascii")},
    }
    assert base64.b64encode(latest).decode("ascii") not in content[0]["text"]


def test_reads_only_exact_texture_preview_descriptor_through_injected_reader():
    png = _png()
    source_sha = "a" * 64
    image_sha = "0" * 64
    preview = {
        "schema": "vrcforge.texture_asset_preview.v1",
        "assetPath": "Assets/Outfits/dress.png",
        "assetGuid": "b" * 32,
        "sourceSha256": source_sha,
        "sha256": image_sha,
        "mimeType": "image/png",
        "width": 8,
        "height": 6,
        "resourceUri": "vrcforge://texture-preview/item?revision=1&store=abc",
    }
    calls = []

    def read_resource(received_preview, project_path):
        calls.append((received_preview, project_path))
        return {"contents": [{
            "uri": preview["resourceUri"],
            "mimeType": "image/png",
            "blob": base64.b64encode(png).decode("ascii"),
            "_meta": {"sha256": "1" * 64, "sourceSha256": "2" * 64},
        }]}

    content = collect_tool_images(
        [_successful_step("vrcforge_get_asset_info", {"preview": preview})],
        resource_reader=read_resource,
        project_path="D:/Project",
    )

    assert len(calls) == 1
    assert calls[0] == (preview, "D:/Project")
    assert content[0]["type"] == "text"
    assert preview["resourceUri"] in content[0]["text"]
    assert "sha256" not in content[0]["text"]
    assert content[1]["image_url"]["url"] == "data:image/png;base64," + base64.b64encode(png).decode("ascii")


def test_preview_resource_failure_returns_text_only_unavailable_observation():
    preview = {
        "schema": "vrcforge.texture_asset_preview.v1",
        "assetPath": "Assets/Outfits/dress.png",
        "assetGuid": "b" * 32,
        "sourceSha256": "a" * 64,
        "sha256": "c" * 64,
        "mimeType": "image/png",
        "width": 8,
        "height": 6,
        "resourceUri": "vrcforge://texture-preview/item?revision=1&store=abc",
    }

    content = collect_tool_images(
        [_successful_step("vrcforge_get_asset_info", {"preview": preview})],
        resource_reader=lambda *_: (_ for _ in ()).throw(ValueError("wrong session")),
        project_path="D:/Project",
    )

    assert len(content) == 1
    assert "image unavailable" in content[0]["text"].lower()
    assert "wrong session" not in content[0]["text"]
    assert "base64" not in content[0]["text"].lower()


def _capture_preview(uri, png):
    return {
        "schema": "vrcforge.scene_capture_preview.v1",
        "captureId": "capture-123",
        "resourceUri": uri,
        "mimeType": "image/png",
        "sourceSha256": hashlib.sha256(png).hexdigest(),
        "sha256": hashlib.sha256(png).hexdigest(),
        "width": 8,
        "height": 6,
    }


def test_single_screenshot_preview_uses_only_exact_tool_and_verified_resource():
    png = _png(color=(10, 20, 30, 255))
    preview = _capture_preview("vrcforge://scene-capture/one?revision=1", png)
    calls = []

    def read_resource(received_preview, project_path):
        calls.append((received_preview, project_path))
        return {"contents": [{
            "uri": preview["resourceUri"],
            "mimeType": "image/png",
            "blob": base64.b64encode(png).decode("ascii"),
            "_meta": {"sha256": preview["sha256"], "sourceSha256": preview["sourceSha256"]},
        }]}

    wrong_tool = _successful_step("arbitrary_tool", {"preview": preview})
    assert collect_tool_images([wrong_tool], read_resource, "D:/Project") == []
    assert calls == []

    content = collect_tool_images(
        [_successful_step("vrcforge_capture_screenshot", {
            "preview": preview, "captureScope": "avatar", "angle": "front",
            "cameraEvidence": {"targetPath": "Scene/Subject"},
        })],
        read_resource,
        "D:/Project",
    )
    assert len(calls) == 1
    assert calls[0] == (preview, "D:/Project")
    assert preview["resourceUri"] in content[0]["text"]
    label = json.loads(content[0]["text"].split(": ", 1)[1])
    assert (label["captureScope"], label["angle"], label["cameraTargetPath"]) == (
        "avatar", "front", "Scene/Subject",
    )
    assert "sha256" not in content[0]["text"]
    assert content[1]["image_url"]["url"] == "data:image/png;base64," + base64.b64encode(png).decode("ascii")


def test_multi_screenshot_keeps_distinct_angles_together():
    old_png = _png(color=(0, 0, 0, 255))
    latest_png = _png(color=(250, 120, 30, 255))
    old_preview = _capture_preview("vrcforge://scene-capture/old?revision=1", old_png)
    latest_preview = _capture_preview("vrcforge://scene-capture/latest?revision=1", latest_png)
    calls = []

    def read_resource(preview, _project_path):
        calls.append(preview["resourceUri"])
        png = latest_png if preview is latest_preview else old_png
        return {"contents": [{
            "uri": preview["resourceUri"],
            "mimeType": "image/png",
            "blob": base64.b64encode(png).decode("ascii"),
            "_meta": {"sha256": preview["sha256"], "sourceSha256": preview["sourceSha256"]},
        }]}

    content = collect_tool_images(
        [_successful_step("vrcforge_capture_multi_screenshot", {
            "captures": [
                {"angle": "front", "captureScope": "avatar", "cameraEvidence": {"targetPath": "Subject"}, "preview": old_preview},
                {"angle": "back", "captureScope": "face", "cameraEvidence": {"targetPath": "Subject/Head"}, "preview": latest_preview},
            ],
        })],
        read_resource,
        "D:/Project",
    )

    assert calls == [latest_preview["resourceUri"], old_preview["resourceUri"]]
    labels = [json.loads(item["text"].split(": ", 1)[1]) for item in content[::2]]
    assert [(item["angle"], item["captureScope"], item["cameraTargetPath"]) for item in labels] == [
        ("front", "avatar", "Subject"), ("back", "face", "Subject/Head"),
    ]
    assert old_preview["resourceUri"] in content[0]["text"]
    assert content[1]["image_url"]["url"].endswith(base64.b64encode(old_png).decode("ascii"))
    assert latest_preview["resourceUri"] in content[2]["text"]
    assert content[3]["image_url"]["url"] == "data:image/png;base64," + base64.b64encode(latest_png).decode("ascii")


def test_capture_preview_rejects_wrong_schema_but_ignores_hash_metadata():
    png = _png()
    preview = _capture_preview("vrcforge://scene-capture/hash?revision=1", png)
    bad_schema = {**preview, "schema": "vrcforge.texture_asset_preview.v1"}
    calls = []

    def read_resource(value, _project_path):
        calls.append(value)
        return {"contents": [{
            "uri": value["resourceUri"],
            "mimeType": "image/png",
            "blob": base64.b64encode(png).decode("ascii"),
            "_meta": {"sha256": "0" * 64, "sourceSha256": preview["sourceSha256"]},
        }]}

    wrong_schema = collect_tool_images(
        [_successful_step("vrcforge_capture_screenshot", {"preview": bad_schema})],
        read_resource,
        "D:/Project",
    )
    assert len(wrong_schema) == 1 and "image unavailable" in wrong_schema[0]["text"].lower()
    assert calls == []

    wrong_hash = collect_tool_images(
        [_successful_step("vrcforge_capture_screenshot", {"preview": preview})],
        read_resource,
        "D:/Project",
    )
    assert wrong_hash[1]["type"] == "image_url"
    assert wrong_hash[1]["image_url"]["url"] == "data:image/png;base64," + base64.b64encode(png).decode("ascii")

    preview_without_hash = dict(preview)
    preview_without_hash.pop("sha256")
    preview_without_hash.pop("sourceSha256")
    without_hash = collect_tool_images(
        [_successful_step("vrcforge_capture_screenshot", {"preview": preview_without_hash})],
        lambda value, _project_path: {"contents": [{
            "uri": value["resourceUri"],
            "mimeType": "image/png",
            "blob": base64.b64encode(png).decode("ascii"),
        }]},
        "D:/Project",
    )
    assert without_hash[1]["type"] == "image_url"


def test_rejects_bad_bytes_mime_dimensions_and_oversized_mcp_images():
    png = _png()
    encoded = base64.b64encode(png).decode("ascii")
    bad_dimensions = {"type": "image", "data": encoded, "mimeType": "image/png", "width": 2048, "height": 6}
    bad_mime = {"type": "image", "data": encoded, "mimeType": "image/jpeg"}
    bad_bytes = {"type": "image", "data": base64.b64encode(b"not an image").decode("ascii"), "mimeType": "image/png"}

    for item in (bad_dimensions, bad_mime, bad_bytes):
        content = collect_tool_images(
            [_successful_step("capture", {"content": [item]})], None, "D:/Project"
        )
        assert len(content) == 1 and "image unavailable" in content[0]["text"].lower()

    from backend.common.media import MAX_PREVIEW_BYTES
    oversized = b"x" * (MAX_PREVIEW_BYTES + 1)
    content = collect_tool_images(
        [_successful_step("capture", {"content": [_image_content(oversized)]})], None, "D:/Project"
    )
    assert len(content) == 1 and "image unavailable" in content[0]["text"].lower()


def test_ignores_failed_steps_and_does_not_search_user_or_old_history():
    png = _png()
    failed = _successful_step("capture", {"content": [_image_content(png)]})
    failed["status"] = "failed"
    assert collect_tool_images([failed], None, "D:/Project") == []
    unknown_status = _successful_step("capture", {"content": [_image_content(png)]})
    unknown_status["status"] = "queued"
    unknown_status["outcome"] = {}
    assert collect_tool_images([unknown_status], None, "D:/Project") == []
    assert collect_tool_images([], None, "D:/Project") == []


def test_binds_idempotently_before_final_system_without_mutating_history_or_sidecar():
    png = _png()
    content = collect_tool_images(
        [_successful_step("capture", {"content": [_image_content(png)]})], None, "D:/Project"
    )
    original = attach_native_request_composition({
        "instructions": "instructions",
        "messages": [
            {"role": "user", "content": "ask"},
            {"role": "system", "content": "Current runtime state (data): {}"},
        ],
        "tools": [],
    })
    original_messages = json.loads(json.dumps(original["messages"]))

    bound = bind_tool_images(original, content)
    rebound = bind_tool_images(bound, content)

    assert original["messages"] == original_messages
    assert len(bound["messages"]) == 3
    assert bound["messages"] == rebound["messages"]
    assert bound["messages"][-1] == original_messages[-1]
    assert bound.get("_diagnosticComposition") == original.get("_diagnosticComposition")
    assert bound.get("_diagnosticOrigin") == original.get("_diagnosticOrigin")
    observation = bound["messages"][1]
    assert observation["role"] == "system" and observation["runtimeToolMedia"] is True
    assert "VRCForge tool image observation" in observation["content"]
    assert observation["runtimeTurnMedia"][0]["type"] == "image_url"
    assert "data:image/png;base64" not in json.dumps(original)
    assert bind_tool_images(bound, [])["messages"] == bound["messages"]


def test_repeated_action_id_does_not_bind_current_images_to_historical_receipt():
    png = _png()
    action_id = "action-reused-across-turns"
    content = collect_tool_images([
        _successful_step("vrcforge_capture_multi_screenshot", {
            "content": [_image_content(png, uri="vrcforge://capture/current/front")],
        }, action_id=action_id),
    ], None, "D:/Project")
    receipt = json.dumps({"observations": [{"actionId": action_id}]})
    request = {
        "messages": [
            {"role": "tool", "tool_call_id": "old", "content": receipt},
            {"role": "user", "content": "current turn"},
            {"role": "tool", "tool_call_id": "current", "content": receipt},
            {"role": "assistant", "content": "continue"},
        ],
    }

    bound = bind_tool_images(request, content, active_turn_start=1)

    assert all(message.get("runtimeToolMedia") is not True for message in bound["messages"][:2])
    current_media = next(message for message in bound["messages"] if message.get("runtimeToolMedia") is True)
    assert current_media["runtimeTurnMedia"]
    old_receipt = bound["messages"][0]
    current_receipt = next(message for message in bound["messages"] if message.get("tool_call_id") == "current")
    assert old_receipt["content"] == receipt
    assert current_receipt["content"] == receipt


def test_rejected_image_reports_specific_field_and_correction_without_raw_payload():
    png = _png()
    item = _image_content(png)
    item["mimeType"] = "image/svg+xml"
    content = collect_tool_images([_successful_step("capture", {"content": [item]})], None, "D:/Project")
    assert len(content) == 1
    assert "mimeType is unsupported" in content[0]["text"]
    assert "image/png" in content[0]["text"] and "image/jpeg" in content[0]["text"]
    assert item["data"] not in content[0]["text"]
    item["mimeType"] = "image/png"
    assert collect_tool_images([_successful_step("capture", {"content": [item]})], None, "D:/Project")[1]["type"] == "image_url"


def test_missing_or_wrong_image_hash_still_reaches_provider_as_image():
    png = _png()
    for item in (_image_content(png), {
        **_image_content(png),
        "sha256": "0" * 64,
        "_meta": {"sha256": "1" * 64},
    }):
        content = collect_tool_images([_successful_step("capture", {"content": [item]})], None, "D:/Project")
        request = bind_tool_images({"messages": [{"role": "user", "content": "inspect"}]}, content)
        observation = request["messages"][-1]
        assert observation["runtimeTurnMedia"][0]["type"] == "image_url"
        assert observation["runtimeTurnMedia"][0]["image_url"]["url"] == "data:image/png;base64," + base64.b64encode(png).decode("ascii")
        assert "sha256" not in observation["content"]
