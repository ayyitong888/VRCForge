from __future__ import annotations

from contextlib import AbstractContextManager, contextmanager
from typing import Iterator


@contextmanager
def local_state_write_guard(storage_lock: AbstractContextManager[object]) -> Iterator[None]:
    """Serialize direct local-state writes with checkpoint/recovery I/O."""
    with storage_lock:
        yield
