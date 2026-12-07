from __future__ import annotations

import json
import math
from typing import Any


def _split_lf_jsonl_lines(data: bytes, *, keepends: bool = False) -> list[bytes]:
    """Split JSONL only on its LF record delimiter, never on VT/FF."""

    if not data:
        return []
    chunks = data.split(b"\n")
    lines = [chunk + b"\n" if keepends else chunk for chunk in chunks[:-1]]
    if chunks[-1]:
        lines.append(chunks[-1])
    return lines


def _load_strict_json(text: str) -> Any:
    def reject_constant(value: str) -> None:
        raise ValueError(f"non-finite JSON constant is not supported: {value}")

    def parse_finite_float(value: str) -> float:
        parsed = float(value)
        if not math.isfinite(parsed):
            raise ValueError(f"non-finite JSON number is not supported: {value}")
        return parsed

    try:
        return json.loads(text, parse_constant=reject_constant, parse_float=parse_finite_float)
    except RecursionError as exc:
        raise ValueError("JSON nesting exceeds the supported limit") from exc
