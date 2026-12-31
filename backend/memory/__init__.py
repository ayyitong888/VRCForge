"""Accepted memory domain helpers and projections."""

from collections.abc import Mapping
from typing import Any


def memory_index_item(row: Mapping[str, Any]) -> dict[str, Any]:
    """The turn overview and scoped list expose the same first-level preview."""
    text = row["text"]
    preview = text[:180]
    return {**{key: row[key] for key in ("memoryId", "scope", "kind", "source")},
            "preview": preview, "truncated": len(text) > len(preview)}
