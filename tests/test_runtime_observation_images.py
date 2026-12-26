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


def test_four_ordered_sheets_reuse_only_current_owned_pixels(tmp_path, monkeypatch):
    step, registry, reader = observation(tmp_path)
    cache = {}

    def project(root=tmp_path):
        return collect_tool_images([step], reader, str(root), sheet_cache=cache)

    parts = project()
    images = pixels(parts)
    assert [im.size for im in images] == [(1024, 1024)] * 3 + [(1024, 512)]
    labels = [v for p in parts[::2] for v in json.loads(p["text"].partition(": ")[2])["views"]]
    assert labels == [dict(sampleIndex=i // 2 - 1, viewIndex=i % 2) for i in range(14)]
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
    result["frames"] *= 2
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
    noise = Image.frombytes(mode, (512, 512), random.Random(4).randbytes(512 * 512 * len(mode)))
    if mode == "L":
        noise.paste(0, (0, 0, 512, 96))
    noise.save(buf, "PNG")
    group = dict(columns=2, cells=[dict(width=512, height=512, sampleIndex=i, viewIndex=0) for i in range(4)])
    def read(*_):
        return dict(png=buf.getvalue(), contextId="owner", sha256="source")
    if mode == "RGB":
        with pytest.raises(ValueError, match="byte"):
            render(group, read, "project", None, 4)
    else:
        data, mime = render(group, read, "project", None, 4)
        assert mime == "image/jpeg" and JpegImagePlugin.get_sampling(Image.open(io.BytesIO(data))) == 0
