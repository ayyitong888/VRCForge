"""Common lock order for commits that depend on chat and runtime state."""

from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager


class SourceCommit:
    def __init__(self, chat_lock: AbstractContextManager, state_lock: AbstractContextManager) -> None:
        self._chat = chat_lock
        self._state = state_lock

    @contextmanager
    def hold(self) -> Iterator[None]:
        with self._chat, self._state:
            yield
