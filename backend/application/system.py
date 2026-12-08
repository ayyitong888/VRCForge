"""Capture the shutdown command for the currently owned listener."""
from __future__ import annotations

from collections.abc import Callable
from functools import partial
from typing import TypeVar


Server = TypeVar("Server")


def request_owned_shutdown(
    current_server: Callable[[], Server | None],
    signal_exit: Callable[[Server], bool],
) -> Callable[[], bool] | None:
    server = current_server()
    if server is None:
        return None
    return partial(signal_exit, server)
