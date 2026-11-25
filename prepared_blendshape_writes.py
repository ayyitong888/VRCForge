"""Small, dependency-free primitives for sealed Blendshape write requests.

The dashboard owns Unity reads and the gateway owns approval authority.  This
module deliberately owns only canonical evidence comparison and the
process-lifetime undo lock, so it cannot become a second execution path.
"""

from __future__ import annotations

from threading import RLock
from typing import Any


BLENDSHAPE_UNDO_LOCK = RLock()


def require_exact_evidence(expected: Any, actual: Any, label: str) -> None:
    """Fail closed when an approval-time fact differs at execution time."""
    if expected != actual:
        raise RuntimeError(f"Prepared Blendshape {label} drifted after approval.")
