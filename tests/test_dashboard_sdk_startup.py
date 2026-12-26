"""Verify on_startup defers OpenAI SDK resources and client init loads them safely."""
import ast
import builtins
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import provider_runtime_adapters as adapters


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "backend/host/lifecycle.py"


class FirstWorkerReached(BaseException):
    pass


def execute_startup_prefix(import_hook=None):
    tree = ast.parse(SOURCE.read_text(encoding="utf-8-sig"))
    function = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "on_startup")
    function.decorator_list = []
    events = []

    def worker():
        events.append("worker")
        raise FirstWorkerReached()

    namespace = {
        "_MAINTENANCE_CANCEL_EVENT": Event(),
        "asyncio": SimpleNamespace(get_running_loop=lambda: "offline-loop"),
        "runtime": SimpleNamespace(
            event_bus=SimpleNamespace(set_loop=lambda loop: events.append("event_loop")),
            start_planner=worker,
        ),
    }
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(SOURCE), "exec"), namespace)
    original_import = builtins.__import__

    def tracked_import(name, *args, **kwargs):
        if name == "openai.resources":
            events.append("sdk_resources")
            if import_hook:
                return import_hook(name, *args, **kwargs)
            return SimpleNamespace()
        return original_import(name, *args, **kwargs)

    with patch("builtins.__import__", side_effect=tracked_import):
        try:
            namespace["on_startup"]().send(None)
        except FirstWorkerReached:
            pass
    return events


class SdkStartupTests(unittest.TestCase):
    def test_on_startup_does_not_eagerly_import_openai_resources(self):
        self.assertEqual(execute_startup_prefix(), ["event_loop", "worker"])

    def test_lazy_openai_resources_loader_is_thread_safe_and_handles_missing_sdk(self):
        calls = []
        original_import = builtins.__import__

        def tracked_import(name, *args, **kwargs):
            if name == "openai.resources":
                calls.append(name)
                return SimpleNamespace()
            return original_import(name, *args, **kwargs)

        with patch.object(adapters, "_OPENAI_RESOURCES_ATTEMPTED", False):
            with patch("builtins.__import__", side_effect=tracked_import):
                with ThreadPoolExecutor(max_workers=4) as pool:
                    results = list(pool.map(lambda _: adapters.ensure_openai_resources_loaded(), range(8)))
                self.assertEqual(results, [True] * 8)
                self.assertEqual(calls, ["openai.resources"])

        def missing(*args, **kwargs):
            raise ModuleNotFoundError("No module named 'openai'", name="openai")

        with patch.object(adapters, "_OPENAI_RESOURCES_ATTEMPTED", False):
            with patch("builtins.__import__", side_effect=missing):
                self.assertFalse(adapters.ensure_openai_resources_loaded())


if __name__ == "__main__":
    unittest.main()
