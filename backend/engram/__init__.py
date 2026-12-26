"""The host binds the project evidence store for the lifetime of the Core transport."""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .structural_graph import StructuralGraph

active: StructuralGraph | None = None
