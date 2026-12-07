"""Encode managed desktop captures for bounded vision requests."""

from __future__ import annotations

import base64
import io
import struct
import zlib
from pathlib import Path
from typing import Any

from backend.common.atomic_io import stable_hash
from chat_attachment_limits import RUNTIME_ATTACHMENT_DATA_URL_MAX_CHARS
from desktop_capture import desktop_vision_size


def _png_chunk(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)


def desktop_screenshot_attachment(path: Path, *, allowed_root: Path) -> dict[str, Any]:
    resolved = path.resolve()
    root = allowed_root.resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError("Desktop screenshot is outside the managed capture directory.") from exc
    image_bytes = resolved.read_bytes()
    if image_bytes.startswith(b"BM"):
        if len(image_bytes) < 54:
            raise ValueError("Desktop screenshot is not a supported BMP file.")
        pixel_offset = struct.unpack_from("<I", image_bytes, 10)[0]
        width, signed_height, planes, bit_count, compression = struct.unpack_from("<iiHHI", image_bytes, 18)
        if width <= 0 or signed_height == 0 or planes != 1 or bit_count != 32 or compression != 0:
            raise ValueError("Desktop screenshot must be an uncompressed 32-bit BMP.")
        height = abs(signed_height)
        source_stride = width * 4
        if pixel_offset + source_stride * height > len(image_bytes):
            raise ValueError("Desktop screenshot pixel data is incomplete.")
        original_width, original_height = width, height
        target_width, target_height = desktop_vision_size(width, height)
        top_down = signed_height < 0
        scanlines = bytearray()
        for target_y in range(target_height):
            source_y = min(height - 1, int(target_y * height / target_height))
            if not top_down:
                source_y = height - 1 - source_y
            row_offset = pixel_offset + source_y * source_stride
            scanlines.append(0)
            for target_x in range(target_width):
                source_x = min(width - 1, int(target_x * width / target_width))
                offset = row_offset + source_x * 4
                blue, green, red = image_bytes[offset : offset + 3]
                scanlines.extend((red, green, blue))
        header = struct.pack(">IIBBBBB", target_width, target_height, 8, 2, 0, 0, 0)
        png = b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", header) + _png_chunk(b"IDAT", zlib.compress(bytes(scanlines), 6)) + _png_chunk(b"IEND", b"")
    elif image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        from PIL import Image

        try:
            with Image.open(io.BytesIO(image_bytes)) as image:
                if image.format != "PNG":
                    raise ValueError("Desktop screenshot does not contain a valid PNG image.")
                image.load()
                original_width, original_height = image.size
                target_width, target_height = desktop_vision_size(original_width, original_height)
                source = image
                if (target_width, target_height) != (original_width, original_height):
                    source = image.resize((target_width, target_height), Image.Resampling.LANCZOS)
                output = io.BytesIO()
                source.convert("RGB").save(output, format="PNG")
                png = output.getvalue()
        except (OSError, Image.DecompressionBombError) as exc:
            raise ValueError("Desktop screenshot does not contain a valid PNG image.") from exc
    else:
        raise ValueError("Desktop screenshot must be a PNG or supported BMP file.")
    data_url = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
    if len(data_url) > RUNTIME_ATTACHMENT_DATA_URL_MAX_CHARS:
        raise ValueError("Desktop screenshot is too large for bounded vision analysis.")
    return {
        "id": f"desktop-{stable_hash(str(resolved))[:16]}",
        "name": "current-desktop.png",
        "type": "image/png",
        "size": len(png),
        "width": target_width,
        "height": target_height,
        "originalWidth": original_width,
        "originalHeight": original_height,
        "payloadKind": "data_url",
        "dataUrl": data_url,
        "replayable": False,
    }
