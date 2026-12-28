"""Model projection of published runtime frames, including historical resource boundaries."""

import base64
import hashlib
import io
import json
import random
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image, JpegImagePlugin

from backend.context.resources import read_native_tool_image_resource
from native_tool_images import collect_tool_images
from runtime_frame_resources import publish_verified_frames
from runtime_state_resources import project_receipt
from test_runtime_frame_resource_review import fixture


def observation(tmp_path):
    root, result, target, registry = fixture(tmp_path)
    registry.context.set("owner")
    rows = []
    for i in range(14):
        frame = dict(result["frames"][0], sampleIndex=i // 2 - 1, viewIndex=i % 2)
        path = root / result["jobId"] / f"{i:03d}.png"
        image = Image.new("RGB", (512, 512), (i, 23, 45))
        image.paste((221, 164, 143), (240, 24, 242, 512))
        image.save(path)
        frame.update(imagePath=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        rows.append(frame)
    result.update(frames=rows, width=512, height=512, sampledFrameCount=6, stateBatch={"additionalViews": [{}]})
    with registry.project_context(tmp_path):
        published = publish_verified_frames(registry, result, root, target)
    result["frames"] = [dict(a, additionalViews=[b]) for a, b in zip(published[::2], published[1::2])]
    step = dict(tool="vrcforge_get_runtime_observation", status="executed", result=result)
    reader = partial(read_native_tool_image_resource, SimpleNamespace(context=registry.context, registry=registry))
    return step, registry, reader


def pixels(parts):
    return [Image.open(io.BytesIO(base64.b64decode(p["image_url"]["url"].split(",")[1])))
            for p in parts if p["type"] == "image_url"]


def test_switch_frames_are_diagnostic_even_when_the_animator_reports_no_transition(tmp_path):
    step, registry, reader = observation(tmp_path)
    raw = step["result"]
    raw.update(parameterName="Look", requestedValue=1)
    # A batch captures before the next write, even if both share a Unity frame.
    raw["stepReceipts"] = [
        dict(parameterName=name, beforeValue=before, afterValue=after, actualElapsedSeconds=t, unityFrame=i)
        for i, (name, before, after, t) in enumerate([
            ("Look", 1, 2, .4), ("Look", 2, 2, .43), ("Look", 2, 2, 1.5),
            ("Pose", 0, 1, 1.6), ("Pose", 1, 1, 2.7),
        ], 10)
    ]
    for frame, (elapsed, value, clip) in zip(raw["frames"], [
        (0, 0, "Base"), (.04, 1, "First"), (.42, 2, "Changing"), (.46, 2, "Changing"),
        (1.53, 2, "Second"), (1.61, 2, "Second"), (2.75, 2, "Second"),
    ]):
        frame.update(unityFrame=10 + frame["sampleIndex"], actualElapsedSeconds=elapsed, parameterValue=value,
                     stability="no_transition_observed_stability_unconfirmed",
                     states=[dict(inTransition=False, currentClips={"clips": [{"name": clip}]})])
    projected = step["result"] = project_receipt(registry, raw, {})
    expected = ["diagnostic_only"] * 7
    expected[4] = expected[6] = "confirm_settled_target_first"
    assert projected["outfitClipping"] == {"diagnostic_only": [-1, 0, 1, 2, 4], "confirm_settled_target_first": [3, 5]}
    assert "states" not in projected["frames"][0]
    parts = collect_tool_images([step], reader, str(tmp_path))
    views = [v for p in parts[::2] for v in json.loads(p["text"].partition(": ")[2])["views"]]
    assert [(v["sampleIndex"], v["viewIndex"], v["outfitClipping"]) for v in views] == [
        (i - 1, view, role) for i, role in enumerate(expected) for view in (0, 1)]


def test_timed_observation_needs_a_later_matching_sample_after_each_change():
    # Timed sampling applies due writes before capturing in that Unity frame.
    raw = dict(schema="vrcforge.runtime_observation.v1", status="completed", verified=True,
               parameterName="Look", requestedValue=1,
               stepReceipts=[dict(parameterName="Look", beforeValue=1, afterValue=2,
                                  actualElapsedSeconds=2.0, unityFrame=4)])
    raw["frames"] = [
        dict(sampleIndex=i - 1, unityFrame=i, actualElapsedSeconds=t, parameterValue=value,
             states=[dict(inTransition=transition)])
        for i, (t, value, transition) in enumerate([
            (0, 0, False), (.05, 1, False), (1.2, 1, False), (1.8, 1, False),
            (2., 2, False), (3.3, 2, True),
        ])]

    def checks():
        receipt = project_receipt(None, raw, None, state_detail="inline")
        return receipt["outfitClipping"]["confirm_settled_target_first"]

    assert checks() == [2]
    raw["frames"][-1].update(states=[dict(inTransition=False)], parameterValue=1)
    assert checks() == [2]
    raw["frames"][-1]["parameterValue"] = 2
    assert checks() == [2, 4]
    raw["frames"][-1]["actualElapsedSeconds"] = 2.05
    assert checks() == [2]


def test_four_ordered_sheets_reuse_only_current_owned_pixels(tmp_path, monkeypatch):
    step, registry, reader = observation(tmp_path)
    cache = {}

    def project(root=tmp_path):
        return collect_tool_images([step], reader, str(root), sheet_cache=cache)

    parts = project()
    images = pixels(parts)
    assert [im.size for im in images] == [(1024, 1024)] * 3 + [(1024, 512)]
    labels = [v for p in parts[::2] for v in json.loads(p["text"].partition(": ")[2])["views"]]
    assert labels == [dict(sampleIndex=i // 2 - 1, viewIndex=i % 2, outfitClipping="diagnostic_only")
                      for i in range(14)]
    for i in range(14):
        x, y = i % 2 * 512, i // 2 % 2 * 512
        tile = images[i // 4].crop((x, y, x + 512, y + 512))
        assert tile.getpixel((0, 511)) == (i, 23, 45)
        assert [tile.getpixel((px, 255)) for px in range(239, 243)] == [
            (i, 23, 45), (221, 164, 143), (221, 164, 143), (i, 23, 45)]
    monkeypatch.setattr(Image.Image, "save", lambda *a, **kw: pytest.fail("unchanged sheet recomposed"))
    assert project() == parts
    assert not pixels(project(tmp_path / "other"))
    registry.context.set("other")
    assert not pixels(project())
    registry.context.set("owner")
    other = step["result"]["frames"][0]["additionalViews"][0]
    Path(other["imagePath"]).write_bytes(b"changed")
    missing = project()
    assert len(pixels(missing)) == 3
    assert "sample -1, view 1" in missing[0]["text"] and "image unavailable" in missing[0]["text"]


def test_incomplete_or_oversized_observation_is_not_a_complete_image(tmp_path):
    step, _, reader = observation(tmp_path)
    result = step["result"]
    result["frames"] *= 5  # 70 tiles exceed four 2048px sheets at 512px per tile.
    result["sampledFrameCount"] = len(result["frames"]) - 1
    parts = collect_tool_images([step], reader, str(tmp_path))
    assert not pixels(parts) and "exceed" in parts[0]["text"]
    result["frames"][0]["additionalViews"].clear()
    parts = collect_tool_images([step], reader, str(tmp_path))
    assert not pixels(parts) and "incomplete" in parts[0]["text"]
    result["status"] = "partial"
    assert collect_tool_images([step], reader, str(tmp_path)) == []


@pytest.mark.parametrize("mode", ["L", "RGB"])
def test_noisy_sheet_uses_full_chroma_jpeg_or_reports_byte_limit(mode):
    from backend.context.observation_sheets import render
    buf = io.BytesIO()
    edge = 1024
    noise = Image.frombytes(mode, (edge, edge), random.Random(4).randbytes(edge * edge * len(mode)))
    if mode == "L":
        noise.paste(0, (0, 0, edge, 192))
    noise.save(buf, "PNG")
    group = dict(columns=2, cells=[dict(width=edge, height=edge, sampleIndex=i, viewIndex=0) for i in range(4)])
    def read(*_):
        return dict(png=buf.getvalue(), contextId="owner", sha256="source")
    if mode == "RGB":
        with pytest.raises(ValueError, match="byte"):
            render(group, read, "project", None, 4)
    else:
        data, mime = render(group, read, "project", None, 4)
        assert mime == "image/jpeg" and JpegImagePlugin.get_sampling(Image.open(io.BytesIO(data))) == 0
