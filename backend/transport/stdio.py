"""Keep ordinary stdio messages in order while allowing cancellation during a call."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
import json
import socket
from threading import Event, Lock


class _Request:
    def __init__(self):
        self.stopped = Event()
        self.connection = None

    def cancel(self):
        self.stopped.set()
        channel = self.connection
        if channel is not None:
            try:
                # Interrupt this request only, even before the first HTTP header arrives.
                channel.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass  # The HTTP worker already closed it.


_current = ContextVar("stdio_request", default=None)


@contextmanager
def request_connection(channel):
    """The existing authenticated bridge owns and closes the socket after this exchange."""
    active = _current.get()
    if active is None:
        yield
        return
    active.connection = channel
    try:
        if active.stopped.is_set():
            raise InterruptedError("MCP request cancelled")
        yield
    finally:
        active.connection = None


def serve(messages, dispatch, sink):
    """One reader and one ordered worker per connection. EOF joins the worker."""
    pending = {}
    lock = Lock()

    def process(request, identity, message, error):
        if request.stopped.is_set():
            return
        token = _current.set(request)
        try:
            response, router = dispatch(message, error)
        finally:
            _current.reset(token)
            with lock:
                if pending.get(identity) is request:
                    del pending[identity]
        if response is None:
            return
        notices = router.drain_notifications() if router else ()
        if not request.stopped.is_set():
            sink.write(json.dumps(response, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n")
        for notice in notices:
            sink.write(json.dumps(notice, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n")
        sink.flush()

    futures = deque()
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="mcp-stdio") as worker:
        for message, error in messages:
            while futures and futures[0].done():
                futures.popleft().result()
            obj = message if isinstance(message, dict) else {}
            if (obj.get("jsonrpc") == "2.0" and "id" not in obj
                    and obj.get("method") == "notifications/cancelled"):
                args = obj.get("params")
                target = args.get("requestId") if isinstance(args, dict) else None
                if type(target) in (int, str):
                    with lock:
                        active = pending.pop(target, None)
                    if active:
                        active.cancel()
                continue
            identity = obj.get("id")
            request = _Request()
            if type(identity) in (int, str) and obj.get("method") != "initialize":
                with lock:
                    pending[identity] = request
            else:
                identity = None
            futures.append(worker.submit(copy_context().run, process, request, identity, message, error))
        for future in futures:
            future.result()
    return 0
