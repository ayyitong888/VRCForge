"""Project a verified runtime observation into ordered, native-resolution image sheets."""

import io
import math
from collections.abc import Mapping

from PIL import Image, ImageDraw, ImageFont

from backend.common.media import MAX_PREVIEW_BYTES, MAX_PREVIEW_EDGE

SHEET = "vrcforge.runtime_observation_sheet.v1"


def groups(result, limit):
    """Keep positions even when a Resource is unavailable. Never shift later views."""
    frames = result.get("frames")
    batch = result.get("stateBatch")
    scene = result.get("schema") == "vrcforge.scene_observation.v1"
    followups = result.get("outfitClipping", {}).get("confirm_settled_target_first", [])
    extra = batch.get("additionalViews", []) if isinstance(batch, Mapping) else []
    if (not isinstance(frames, list) or not frames or not isinstance(extra, list)
            or (not scene and result.get("sampledFrameCount") != len(frames) - 1)):
        yield {"error": "Completed observation has incomplete frame coverage."}
        return
    cells = []
    for frame in frames:
        if (not isinstance(frame, Mapping) or not isinstance(frame.get("additionalViews", []), list)
                or len(frame.get("additionalViews", [])) != len(extra)):
            yield {"error": "Observation frame or view list is incomplete."}
            return
        for index, view in enumerate((frame, *frame.get("additionalViews", []))):
            sample = frame.get("sampleIndex")
            if (not isinstance(view, Mapping) or type(sample) is not int
                    or (not scene and view.get("viewIndex", 0 if batch is None else None) != index)):
                yield {"error": "Observation sample or view order is unavailable."}
                return
            cells.append({"schema": "vrcforge.runtime_observation_frame.v1", "jobId": result.get("jobId"),
                          **({"scenePath": result["scenePath"]} if scene else {
                              "avatarPath": result.get("avatarPath"),
                              "outfitClipping": "confirm_settled_target_first" if sample in followups else "diagnostic_only"}),
                          "fileIndex": len(cells),
                          **({"viewRegion": view["viewRegion"]} if scene and view.get("viewRegion") else {}),
                          "width": result.get("width"), "height": result.get("height"),
                          "sampleIndex": sample, "viewIndex": view["viewIndex"] if scene else index, "resourceUri": view.get("resourceUri")})
    width, height = result.get("width"), result.get("height")
    if not all(type(n) is int and 0 < n <= MAX_PREVIEW_EDGE for n in (width, height)):
        yield {"error": "Observation dimensions are unavailable or exceed the image limit."}
        return
    size = math.ceil(len(cells) / limit)
    max_columns, max_rows = MAX_PREVIEW_EDGE // width, MAX_PREVIEW_EDGE // height
    if size > max_columns * max_rows:
        yield {"error": f"{len(cells)} views exceed {limit} native-resolution sheets of {MAX_PREVIEW_EDGE}px."}
        return
    if height > width:
        # Keep side-by-side portraits at native resolution, including short triptychs.
        size = max(size, min(len(cells), max_columns))
        columns = min(range(math.ceil(size / max_rows), min(size, max_columns) + 1),
                      key=lambda n: (max(width * n, height * math.ceil(size / n)), n * math.ceil(size / n)))
    else:
        columns = min(max_columns, max(math.ceil(math.sqrt(size)), math.ceil(size / max_rows)))
    for start in range(0, len(cells), size):
        yield {"cells": cells[start:start + size], "columns": columns}


def render(group, reader, project, cache, limit):
    if "error" in group:
        raise ValueError(group["error"])
    cells, columns = group["cells"], group["columns"]
    labels, images = [], []
    for cell in cells:
        label = f"sample {cell['sampleIndex']}, view {cell['viewIndex']}"
        if cell.get("viewRegion"):
            label += " " + cell["viewRegion"]
        labels.append(label)
        try:
            images.append(reader(cell, project))
        except Exception:
            raise ValueError(f"Sheet omitted: {label} Resource missing, changed or inaccessible in this project/session.") from None

    # Only the current turn owns encoded sheets. Recheck every source before reuse.
    key = (project, columns, tuple((image["contextId"], image["sha256"], label)
                                  for image, label in zip(images, labels)))
    if cache is not None and key in cache:
        return cache[key]
    width, height = cells[0]["width"], cells[0]["height"]
    sheet = Image.new("RGB", (min(columns, len(cells)) * width, math.ceil(len(cells) / columns) * height))
    draw, font = ImageDraw.Draw(sheet), ImageFont.load_default(size=12 if width < 200 else 16)
    for i, (image, label) in enumerate(zip(images, labels)):
        x, y = i % columns * width, i // columns * height
        with Image.open(io.BytesIO(image["png"])) as tile:
            sheet.paste(tile, (x, y))
        draw.rectangle(draw.textbbox((x + 3, y + 2), label, font=font, stroke_width=2), fill="black")
        draw.text((x + 3, y + 2), label, fill="white", font=font)
    for fmt, options in (("PNG", {}), ("JPEG", {"quality": 95, "subsampling": 0})):
        output = io.BytesIO()
        sheet.save(output, fmt, **options)
        if output.tell() <= MAX_PREVIEW_BYTES:
            result = output.getvalue(), "image/" + fmt.lower()
            if cache is not None:
                if len(cache) >= limit:
                    cache.pop(next(iter(cache)))
                cache[key] = result
            return result
    raise ValueError(f"Sheet from {labels[0]} to {labels[-1]} exceeds the {MAX_PREVIEW_BYTES}-byte image budget.")
