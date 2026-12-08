from __future__ import annotations

from backend.common import atomic_io
from backend.notifications.events import build_event_message


import ast
import json
import os
from collections import Counter
from pathlib import Path

import pytest

from contract_assertions import assert_contract_fields

from backend.sessions import transcripts
import dashboard_server
from dashboard_api_models import ShaderMaterialScanRequest
from scripts.release_gate import route_manifest


CONTRACT_PATH = Path(__file__).parent / "fixtures" / "dashboard_composition_contract_v1.json"
ROOT_SOURCE_PATH = Path(__file__).parents[1] / "backend/host/composition.py"
EVENT_SOURCE_PATHS = (
    Path(__file__).parents[1] / "backend" / "application" / "workspace.py",
    Path(__file__).parents[1] / "backend" / "workspace" / "readiness.py",
    Path(__file__).parents[1] / "backend" / "transport" / "http" / "settings.py",
    Path(__file__).parents[1] / "backend" / "application" / "settings.py",
    ROOT_SOURCE_PATH,
    Path(__file__).parents[1] / "backend" / "diagnostics" / "logs.py",
    Path(__file__).parents[1] / "backend" / "notifications" / "events.py",
    Path(__file__).parents[1] / "backend" / "providers" / "accounts.py",
    Path(__file__).parents[1] / "backend" / "transport" / "http" / "desktop.py",
    Path(__file__).parents[1] / "backend" / "transport" / "http" / "providers.py",
    Path(__file__).parents[1] / "backend" / "transport" / "http" / "projects.py",
    Path(__file__).parents[1] / "backend" / "transport" / "http" / "runs.py",
    Path(__file__).parents[1] / "backend" / "application" / "chats.py",
    Path(__file__).parents[1] / "backend" / "transport" / "http" / "memory.py",
    Path(__file__).parents[1] / "backend" / "application" / "goals.py",
    Path(__file__).parents[1] / "backend" / "transport" / "http" / "goals.py",
    Path(__file__).parents[1] / "backend" / "transport" / "http" / "progress.py",
    Path(__file__).parents[1] / "backend" / "transport" / "http" / "questions.py",
    Path(__file__).parents[1] / "backend" / "application" / "approvals.py",
    Path(__file__).parents[1] / "backend" / "application" / "turns.py",
    Path(__file__).parents[1] / "backend" / "application" / "turn_completion.py",
    Path(__file__).parents[1] / "backend" / "application" / "questions.py",
    Path(__file__).parents[1] / "backend" / "application" / "telegram.py",
    Path(__file__).parents[1] / "backend" / "transport" / "http" / "subagents.py",
    Path(__file__).parents[1] / "backend" / "application" / "external_agent.py",
    Path(__file__).parents[1] / "backend" / "transport" / "mcp.py",
    Path(__file__).parents[1] / "memory_review_composition.py",
)

def _observed_literal_event_types() -> list[str]:
    event_types: set[str] = set()
    for source_path in EVENT_SOURCE_PATHS:
        tree = ast.parse(source_path.read_text(encoding="utf-8-sig"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            function = node.func
            if isinstance(function, ast.Attribute):
                name = function.attr
            elif isinstance(function, ast.Name):
                name = function.id
            else:
                name = ""
            if name not in {"broadcast", "broadcast_from_sync", "build_event_message"}:
                continue
            first_argument = node.args[0]
            if isinstance(first_argument, ast.Constant) and isinstance(first_argument.value, str):
                event_types.add(first_argument.value)
    return sorted(event_types)


def _top_level_composition_calls() -> list[str]:
    tree = ast.parse(ROOT_SOURCE_PATH.read_text(encoding="utf-8-sig"))
    return [
        ast.unparse(statement.value)
        for statement in tree.body
        if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call)
    ]


def test_route_table_contract_matches_the_entry_baseline() -> None:
    contract = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
    assert contract["schema"] == "vrcforge.dashboard_composition_contract.v1"
    assert route_manifest(dashboard_server.app.routes) == contract["routes"]["items"]


def test_openapi_contract_matches_the_entry_baseline() -> None:
    contract = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
    openapi = dashboard_server.app.openapi()
    # The release version changes independently of the HTTP contract.
    observed = {**openapi, "info": {**openapi["info"], "version": "<runtime-version>"}}
    assert_contract_fields(observed, contract["openApi"], "OpenAPI")


def test_shader_material_scan_paging_defaults() -> None:
    request = ShaderMaterialScanRequest()
    assert (request.offset, request.limit, request.index_only) == (0, None, False)


def test_catch_all_agent_mcp_mount_is_registered_last() -> None:
    routes = dashboard_server.app.routes
    catch_all = [
        (index, route)
        for index, route in enumerate(routes)
        if type(route).__name__ == "Mount"
        and str(getattr(route, "name", "")) == "agent_mcp"
    ]

    assert len(catch_all) == 1
    index, route = catch_all[0]
    assert index == len(routes) - 1
    assert str(getattr(route, "path", "")) == ""
    assert "app.mount('/', AGENT_MCP_MOUNT, name='agent_mcp')" in _top_level_composition_calls()


def test_composition_root_calls_are_exactly_once() -> None:
    top_level_calls = _top_level_composition_calls()
    calls = Counter(top_level_calls)
    expected_order = [
        "register_agent_gateway_tools()",
        "AGENT_GATEWAY.bind_runtime_planner(RUNTIME_PLANNER)",
        "app.mount('/', AGENT_MCP_MOUNT, name='agent_mcp')",
    ]

    assert calls["register_agent_gateway_tools()"] == 1
    assert calls["AGENT_GATEWAY.bind_runtime_planner(RUNTIME_PLANNER)"] == 1
    assert [top_level_calls.index(call) for call in expected_order] == sorted(
        top_level_calls.index(call) for call in expected_order
    )


def test_event_envelope_contract_keeps_exact_public_keys() -> None:
    contract = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
    message = build_event_message("contractProbe", {"value": 1})

    assert sorted(message) == contract["events"]["envelopeKeys"]
    assert message["type"] == "contractProbe"
    assert message["payload"] == {"value": 1}
    assert isinstance(message["timestamp"], str)
    assert _observed_literal_event_types() == contract["events"]["observedTypes"]


@pytest.mark.skipif(os.name != "nt", reason="Windows readers can hold an open file without sharing deletion")
def test_atomic_chat_write_recovers_when_a_live_reader_releases_the_file(tmp_path, monkeypatch):
    store = tmp_path / "app-chats.json"
    store.write_bytes(b'{"chats":[]}')
    replace_file = os.replace
    failures = []

    with store.open("rb") as reader:
        assert reader.read() == b'{"chats":[]}'
        def release_after_replace_attempt(source, target, *args, **kwargs):
            try:
                return replace_file(source, target, *args, **kwargs)
            except PermissionError as error:
                if Path(target) == store:
                    failures.append(error.winerror)
                    reader.close()
                raise

        monkeypatch.setattr(os, "replace", release_after_replace_attempt)
        atomic_io.atomic_write_bytes(store, b'{"chats":[{"id":"fixture"}]}')

    assert len(failures) == 1
    assert failures[0] in {5, 32, 33}
    assert store.read_bytes() == b'{"chats":[{"id":"fixture"}]}'
    assert list(tmp_path.iterdir()) == [store]


def test_atomic_disk_and_chat_rollback_contract_preserves_exact_bytes(tmp_path: Path) -> None:
    existing = tmp_path / "existing.json"
    created = tmp_path / "created.json"
    original = b"{\"exact\":true}\r\n"
    existing.write_bytes(original)
    snapshots, parent_existence = transcripts.snapshot_chat_storage_files([existing, created])

    atomic_io.atomic_write_bytes(existing, b"changed")
    atomic_io.atomic_write_bytes(created, b"created")
    assert transcripts.restore_chat_storage_files(snapshots, parent_existence)

    assert existing.read_bytes() == original
    assert not created.exists()
    assert not list(tmp_path.glob(".*.tmp"))
