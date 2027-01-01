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
from PIL import Image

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
        image = Image.new("RGB", (512, 512), (i * 12, 23, 45))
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
    assert projected["settledSampleIndices"] == [3, 5]
    assert "states" not in projected["frames"][0]
    parts = collect_tool_images([step], reader, str(tmp_path))
    views = [v for p in parts[::2] for v in json.loads(p["text"].partition(": ")[2])["views"]]
    for i, view in enumerate(views):
        frame = raw["frames"][i // 2]
        assert view == dict(sampleIndex=i // 2 - 1, viewIndex=i % 2, fileIndex=i,
                            actualElapsedSeconds=frame["actualElapsedSeconds"], parameterValue=frame["parameterValue"],
                            stability=frame["stability"], **({"sampleRole": "baseline"} if i < 2 else {}))
    assert len(views) == 14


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
        return receipt["settledSampleIndices"]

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
    assert labels == [dict(sampleIndex=i // 2 - 1, viewIndex=i % 2, fileIndex=i, actualElapsedSeconds=0,
                           **({"sampleRole": "baseline"} if i < 2 else {})) for i in range(14)]
    for i in range(14):
        x, y = i % 2 * 512, i // 2 % 2 * 512
        tile = images[i // 4].crop((x, y, x + 512, y + 512))
        assert tile.getpixel((120, 260)) == pytest.approx((i * 12, 23, 45), abs=4)
        # A two-pixel seam and its neighboring background remain distinguishable.
        assert [tile.getpixel((px, 255))[1] for px in range(239, 243)] == pytest.approx(
            [23, 164, 164, 23], abs=15)
        assert tile.crop((3, 2, 110, 22)).convert("L").getextrema()[1] > 220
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
    assert "baseline, view 1" in missing[0]["text"] and "image unavailable" in missing[0]["text"]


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


def test_sheet_compresses_detailed_tiles_before_the_byte_limit(monkeypatch):
    from backend.context import observation_sheets
    from backend.context.observation_sheets import render
    buf = io.BytesIO()
    edge = 512
    noise = Image.frombytes("RGB", (edge, edge), random.Random(4).randbytes(edge * edge * 3))
    noise.save(buf, "PNG")
    group = dict(columns=2, cells=[dict(width=edge, height=edge, sampleIndex=i, viewIndex=0) for i in range(4)])
    def read(*_):
        return dict(png=buf.getvalue(), contextId="owner", sha256="source")
    data, mime = render(group, read, "project", None, 4)
    assert mime in ("image/jpeg", "image/webp") and len(data) < len(buf.getvalue()) * 2
    with Image.open(io.BytesIO(data)) as sheet:
        assert Image.MIME[sheet.format] == mime and sheet.size == (edge * 2, edge * 2)
    monkeypatch.setattr(observation_sheets, "MAX_PREVIEW_BYTES", len(data) - 1)
    with pytest.raises(ValueError, match="byte"):
        render(group, read, "project", None, 4)


def test_compaction_keeps_undispatched_sheets_but_does_not_replay_old_calls(tmp_path):
    from backend.sessions.tool_media import ToolMediaHistory
    from native_tool_images import ToolMediaBatch

    step, _, reader = observation(tmp_path)
    history = ToolMediaHistory("owner")
    request = {"messages": [{"role": "system", "content": "Current runtime state (data): {}"}]}
    steps = [dict(step, turnId="turn", toolCallId="initial")]
    first = ToolMediaBatch(history, steps, reader, str(tmp_path), 0)
    # Newly arrived pixels still reach the model when a summary precedes dispatch.
    first.bind(request, 0)
    history.compact()
    sent = first.bind(request, 0)
    first.remember(sent)
    assert len(sent["messages"][0]["runtimeTurnMedia"]) == 4
    history.compact()
    old = ToolMediaBatch(history, steps, lambda *_: pytest.fail("replayed an old call"), str(tmp_path), 0)
    assert old.bind(request, 0) == request


def test_observation_sheet_deduplication_resets_on_compaction_for_new_calls(tmp_path):
    from backend.sessions.tool_media import ToolMediaHistory
    from native_tool_images import ToolMediaBatch

    step, _, reader = observation(tmp_path)
    history = ToolMediaHistory("owner")
    request = {"messages": [{"role": "system", "content": "Current runtime state (data): {}"}]}
    steps = []

    def dispatch(call_id, read):
        steps.append(dict(step, turnId="turn", toolCallId=call_id))
        batch = ToolMediaBatch(history, steps, read, str(tmp_path), 0)
        sent = batch.bind(request, 0)
        batch.remember(sent)
        return sent

    first = dispatch("initial", reader)
    assert dispatch("duplicate", lambda *_: pytest.fail("read duplicate frames")) == first
    history.compact()
    reread = dispatch("reread", reader)
    assert reread["messages"][0].get("runtimeTurnMedia") == first["messages"][0]["runtimeTurnMedia"]
    assert "reread" in reread["messages"][0]["content"]


def test_omitted_sheet_is_available_on_new_read(tmp_path):
    from backend.sessions.tool_media import ToolMediaHistory
    from native_tool_images import ToolMediaBatch

    step, _, reader = observation(tmp_path)
    history = ToolMediaHistory("owner")
    request = {"messages": [{"role": "system", "content": "Current runtime state (data): {}"}]}
    batch = ToolMediaBatch(history, [dict(step, toolCallId="first")], None, str(tmp_path), 0)
    batch.remember(batch.bind(request, 0))
    retry = ToolMediaBatch(history, [dict(step, toolCallId="retry")], reader, str(tmp_path), 0)
    assert len(pixels(retry.content)) == 4
