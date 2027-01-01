"""Shared media limits, source reads and still-image encoding."""

from __future__ import annotations

import base64
import hashlib
import io
import os
import re
from pathlib import Path
from typing import Any

from backend.common.paths import stat_identity


PDF_MAGIC = b"%PDF-"
PDF_MAX_BYTES = 10 * 1024 * 1024
MAX_IMAGE_SOURCE_BYTES = 32 * 1024 * 1024
MAX_PREVIEW_BYTES = 4 * 1024 * 1024
CAPTURE_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", re.I)
MIN_PREVIEW_EDGE = 16
MAX_PREVIEW_EDGE = 2048
_MIME_BY_SIGNATURE = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"BM", "image/bmp"),
)


class LocalImageReadError(ValueError):
    """A bounded image read failed before any provider input was created."""

    def __init__(self, message: str, *, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


class SourceByteLimitExceeded(ValueError):
    pass


def read_image_source(path: Path, maximum: int | None = None) -> bytes:
    identity = stat_identity(path, kind="Texture preview source file")
    if maximum is not None and not 0 < identity["size"] <= maximum:
        raise SourceByteLimitExceeded("Texture preview source exceeds its byte limit.")
    with path.open("rb") as handle:
        opened = os.fstat(handle.fileno())
        if (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns) != (identity["device"], identity["inode"], identity["size"], identity["mtimeNs"]):
            raise ValueError("Texture preview source changed while opening.")
        content = handle.read() if maximum is None else handle.read(maximum + 1)
        closed = os.fstat(handle.fileno())
    if len(content) != identity["size"] or (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns) != (closed.st_dev, closed.st_ino, closed.st_size, closed.st_mtime_ns) or stat_identity(path, kind="Texture preview source file") != identity:
        raise ValueError("Texture preview source changed while reading.")
    return content


def make_image_content(data: bytes, preview_max_size: int, *, source_sha256: str = "") -> tuple[dict[str, Any], str, int, int]:
    """Validate bounded source bytes and normalize one still image for tool transport.

    File/archive and HTTP callers enforce their own source-byte limits before
    sharing this pixel, format, animation, and preview-size validation.
    """
    from PIL import Image

    mime = ""
    if data.startswith(b"RIFF") and len(data) >= 12 and data[8:12] == b"WEBP":
        mime = "image/webp"
    else:
        mime = next((candidate for signature, candidate in _MIME_BY_SIGNATURE if data.startswith(signature)), "")
    if not mime:
        raise LocalImageReadError("File content is not a supported still image.", reason="unsupported_image")
    expected_format = {
        "image/png": "PNG", "image/jpeg": "JPEG", "image/gif": "GIF",
        "image/bmp": "BMP", "image/webp": "WEBP",
    }[mime]
    try:
        with Image.open(io.BytesIO(data), formats=[expected_format]) as original:
            width, height = original.size
            if width < 1 or height < 1 or getattr(original, "n_frames", 1) != 1:
                raise LocalImageReadError("Image dimensions must be positive and animated images are not supported.", reason="image_dimensions_invalid")
            original.thumbnail((preview_max_size, preview_max_size), Image.Resampling.LANCZOS)
            rgba = original.convert("RGBA")
        with rgba:
            edge = preview_max_size
            preview_bytes = b""
            preview_width = preview_height = 0
            while edge >= MIN_PREVIEW_EDGE:
                with rgba.copy() as thumbnail:
                    thumbnail.thumbnail((edge, edge), Image.Resampling.LANCZOS)
                    output = io.BytesIO()
                    thumbnail.save(output, format="PNG")
                    candidate = output.getvalue()
                    candidate_width, candidate_height = thumbnail.size
                if 0 < len(candidate) <= MAX_PREVIEW_BYTES:
                    preview_bytes = candidate
                    preview_width, preview_height = candidate_width, candidate_height
                    break
                if edge == MIN_PREVIEW_EDGE:
                    break
                edge = max(MIN_PREVIEW_EDGE, edge // 2)
    except LocalImageReadError:
        raise
    except (OSError, Image.DecompressionBombError, ValueError) as exc:
        raise LocalImageReadError("Image failed format, size, dimension, or animation validation.", reason="invalid_image") from exc
    if not preview_bytes:
        raise LocalImageReadError(f"Image preview exceeds the {MAX_PREVIEW_BYTES}-byte transport limit.", reason="preview_too_large")
    return {
        "type": "image",
        "data": base64.b64encode(preview_bytes).decode("ascii"),
        "mimeType": "image/png",
        "sha256": source_sha256 if source_sha256 and preview_bytes == data else hashlib.sha256(preview_bytes).hexdigest(),
        "width": preview_width,
        "height": preview_height,
        "sourceWidth": width,
        "sourceHeight": height,
        "downscaled": (width, height) != (preview_width, preview_height),
    }, mime, preview_width, preview_height
