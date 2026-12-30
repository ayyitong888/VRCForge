"""Exercise the production startup prefix without launching background services."""
import ast
import asyncio
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize("owned", [True, False])
def test_only_backend_owner_recovers_before_shell_start(owned):
    source = Path(__file__).resolve().parents[1] / "backend/host/lifecycle.py"
    module = ast.parse(source.read_text(encoding="utf-8-sig"))
    startup = next(node for node in module.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "on_startup")
    # Stop at the first actual worker launch; retain the preceding production
    # branch/order rather than duplicating its implementation in the fixture.
    for index, statement in enumerate(startup.body):
        if isinstance(statement, ast.Expr) and ast.unparse(statement.value) == "runtime.shell.start()":
            startup.body = startup.body[:index + 1]
            break
    else:
        pytest.fail("startup shell boundary not found")
    startup.decorator_list = []
    calls = []
    async def start_mcp_clients():
        calls.append("mcp_clients")

    namespace = {
        "_MAINTENANCE_CANCEL_EVENT": Event(),
        "asyncio": asyncio,
        "BACKEND_OWNER_LEASE": SimpleNamespace(owned=owned),
        "runtime": SimpleNamespace(
            event_bus=SimpleNamespace(set_loop=lambda loop: None),
            provider_clients=SimpleNamespace(start=lambda: calls.append("providers")),
            start_planner=lambda: calls.append("planner"),
            start_continuations=lambda: calls.append("admission"),
            start_cross_session=lambda: calls.append("relay"),
            mcp_clients=SimpleNamespace(start=start_mcp_clients),
            runtime_runs=SimpleNamespace(recover_interrupted_runs=lambda: calls.append("recover")),
            checkpoint_recovery=SimpleNamespace(start_archive_maintenance=lambda: calls.append("archive")),
            shell=SimpleNamespace(start=lambda: calls.append("shell")),
        ),
    }
    exec(compile(ast.Module(body=[startup], type_ignores=[]), str(source), "exec"), namespace)
    asyncio.run(namespace["on_startup"]())
    assert calls == (["providers", "planner", "admission", "relay", "mcp_clients", "recover", "archive", "shell"]
                     if owned else ["providers", "planner", "admission", "mcp_clients", "shell"])
