from __future__ import annotations

from backend.common import atomic_io
from backend.notifications.events import build_event_message


import ast
import copy
import hashlib
import json
import os
from collections import Counter
from pathlib import Path

import pytest

from backend.sessions import transcripts
import dashboard_server
from dashboard_api_models import ShaderMaterialScanRequest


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

REVIEWED_ROUTES = (
    ("/api/app/settings/data-root", "GET", "read_agentic_app_data_root"),
    ("/api/app/settings/data-root", "POST", "update_agentic_app_data_root"),
    ("/api/app/agent/chats/{chat_id}", "DELETE", "app_delete_agent_chat"),
    ("/api/app/recoveries/{recovery_id}/recheck", "POST", "app_recheck_interrupted_apply_recovery"),
    ("/api/app/session-handoff/fork", "POST", "app_session_fork"),
    ("/api/app/support-feedback/preview", "POST", "preview_app_support_feedback"),
    ("/api/app/support-feedback/bundle-preview", "GET", "preview_app_support_bundle"),
    ("/api/telegram/status", "GET", "status"),
    ("/api/telegram/config", "PUT", "configure"),
    ("/api/telegram/start", "POST", "start"),
    ("/api/telegram/test-connection", "POST", "test_connection"),
    ("/api/telegram/stop", "POST", "stop"),
    ("/api/chatgpt/status", "GET", "status"),
    ("/api/chatgpt/login", "POST", "login"),
    ("/api/chatgpt/cancel", "POST", "cancel"),
    ("/api/chatgpt/logout", "POST", "logout"),
    ("/api/chatgpt/models", "POST", "models"),
    ("/api/chatgpt/activate", "POST", "select"),
)
REVIEWED_PATHS = {path for path, _, _ in REVIEWED_ROUTES}
REVIEWED_PRIVATE_ROUTES = (
    ("/api/app/chat/input-prediction/validate", "POST", "validate_prediction_model"),
)


def _without_reviewed_openapi_additions(openapi: dict) -> dict:
    # Check additive routes directly, then compare the remaining original contract.
    assert all(path not in openapi["paths"] for path, _, _ in REVIEWED_PRIVATE_ROUTES)
    for path, method, endpoint in REVIEWED_ROUTES:
        operation = openapi["paths"][path].pop(method.lower())
        assert operation["operationId"].startswith(endpoint + "_")
        assert "200" in operation["responses"]
    assert all(not openapi["paths"].pop(path) for path in sorted(REVIEWED_PATHS))

    schemas = openapi["components"]["schemas"]
    for name, properties, required in (
        ("ChatGPTAccountRequest", {"account_id"}, set()),
        ("ChatGPTActivationRequest", {"account_id", "model", "thinking_level", "fast_mode"}, {"model"}),
        ("DataRootUpdateRequest", {"path", "adoptExisting"}, set()),
        ("SessionForkRequest", {"sourceChatId", "messageId", "title"}, {"sourceChatId"}),
        ("SupportFeedbackPreviewRequest", {"summary", "steps", "expected", "actual", "supportBundleAvailable"}, set()),
        ("TelegramConfigurationRequest", {"token", "ownerId", "projects", "proxyMode", "proxyUrl"}, {"ownerId"}),
        ("ChatSnapshotPatch", {"baseDigest", "metadataPatch", "itemOrder", "itemPatches", "newItems"},
         {"baseDigest", "metadataPatch", "itemOrder", "itemPatches", "newItems"}),
    ):
        schema = schemas.pop(name)
        assert set(schema["properties"]) == properties
        assert set(schema.get("required", [])) == required
        if name == "ChatGPTActivationRequest":
            assert schema["properties"]["fast_mode"]["anyOf"] == [{"type": "boolean"}, {"type": "null"}]
        if name == "DataRootUpdateRequest":
            assert schema["properties"]["adoptExisting"] == {
                "type": "boolean", "title": "Adoptexisting", "default": False,
            }
    for name in ("AgentRuntimeMessageRequest", "AgentRuntimeQueueRequest"):
        assert "planMode" not in schemas[name].get("required", [])
        assert schemas[name]["properties"].pop("planMode") == {
            "type": "boolean", "title": "Planmode", "default": False,
        }
    for name, field, definition in (
        ("AgentRuntimeMessageRequest", "compactionRecovery", {
            "items": {"additionalProperties": True, "type": "object"},
            "type": "array", "title": "Compactionrecovery",
        }),
        ("ChatTranscriptsRequest", "chatPatches", {
            "anyOf": [
                {"additionalProperties": {"$ref": "#/components/schemas/ChatSnapshotPatch"}, "type": "object"},
                {"type": "null"},
            ],
            "title": "Chatpatches",
        }),
    ):
        assert field not in schemas[name].get("required", [])
        assert schemas[name]["properties"].pop(field) == definition
    # The child may inherit the parent budget or request an explicit positive step count.
    child = schemas["SubAgentCreateRequest"]
    assert "maxSteps" not in child.get("required", [])
    assert child["properties"]["maxSteps"] == {
        "anyOf": [{"minimum": 1.0, "type": "integer"}, {"type": "null"}], "title": "Maxsteps",
    }
    child["properties"]["maxSteps"] = {
        "default": 4, "maximum": 12.0, "minimum": 1.0, "title": "Maxsteps", "type": "integer",
    }
    handoff = schemas["SessionHandoffSendRequest"]
    assert handoff["required"] == ["sourceChatId"]
    for field, title, limits in (
        ("targetChatId", "Targetchatid", {"minLength": 1, "maxLength": 180}),
        ("projectPath", "Projectpath", {"maxLength": 600}),
        ("title", "Title", {"maxLength": 120}),
    ):
        assert handoff["properties"].pop(field) == {
            "anyOf": [{"type": "string", **limits}, {"type": "null"}], "title": title,
        }
    handoff["properties"]["targetChatId"] = {"type": "string", "title": "Targetchatid", "minLength": 1, "maxLength": 180}
    handoff["required"].insert(1, "targetChatId")
    return openapi


def _canonical_sha256(payload: object) -> str:
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _route_manifest() -> list[dict[str, object]]:
    return [
        {
            "kind": type(route).__name__,
            "name": str(getattr(route, "name", "") or ""),
            "path": str(getattr(route, "path", "") or ""),
            "methods": sorted(str(method) for method in (getattr(route, "methods", None) or [])),
        }
        for route in dashboard_server.app.routes
    ]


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
    manifest = _route_manifest()
    reviewed_routes = (*REVIEWED_PRIVATE_ROUTES, *REVIEWED_ROUTES)
    reviewed_paths = {path for path, _, _ in reviewed_routes}
    assert [item for item in manifest if item["path"] in reviewed_paths] == [
        {"kind": "APIRoute", "name": name, "path": path, "methods": [method]}
        for path, method, name in reviewed_routes
    ]
    manifest = [item for item in manifest if item["path"] not in reviewed_paths]
    route_kinds = Counter(str(item["kind"]) for item in manifest)
    method_counts = Counter(
        method
        for item in manifest
        for method in item["methods"]
    )

    assert manifest == contract["routes"]["items"]
    assert len(manifest) == contract["routes"]["count"]
    assert dict(sorted(route_kinds.items())) == contract["routes"]["kinds"]
    assert dict(sorted(method_counts.items())) == contract["routes"]["methods"]
    assert _canonical_sha256(manifest) == contract["routes"]["tableSha256"]


def test_openapi_contract_matches_the_entry_baseline() -> None:
    contract = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
    openapi = copy.deepcopy(dashboard_server.app.openapi())
    openapi.setdefault("info", {})["version"] = "<runtime-version>"
    openapi = _without_reviewed_openapi_additions(openapi)
    schemas = openapi.get("components", {}).get("schemas", {})
    assert len(openapi.get("paths", {})) == contract["openApi"]["pathCount"]
    assert len(schemas) == contract["openApi"]["schemaCount"]
    assert sorted(schemas) == contract["openApi"]["schemaNames"]
    assert _canonical_sha256(schemas) == contract["openApi"]["schemasSha256"]
    assert _canonical_sha256(openapi) == contract["openApi"]["sha256WithoutRuntimeVersion"]


def test_doctor_and_unity_readiness_openapi_accept_optional_project_scope() -> None:
    openapi = dashboard_server.app.openapi()
    schemas = openapi["components"]["schemas"]
    doctor_fix = schemas["DoctorFixRequest"]
    project_path = {
        "anyOf": [{"type": "string"}, {"type": "null"}],
        "title": "Projectpath",
    }
    assert "projectPath" not in doctor_fix.get("required", [])
    assert doctor_fix["properties"]["projectPath"] == project_path

    doctor = openapi["paths"]["/api/app/doctor"]["get"]
    assert doctor["parameters"] == [
        {"name": "projectPath", "in": "query", "required": False, "schema": project_path},
    ]
    readiness = openapi["paths"]["/api/app/unity/readiness/refresh"]["post"]
    request_body = readiness["requestBody"]
    assert not request_body.get("required", False)
    assert request_body["content"]["application/json"]["schema"] == {
        "anyOf": [{"$ref": "#/components/schemas/ProjectActionRequest"}, {"type": "null"}],
        "title": "Request",
    }
    for operation in (doctor, readiness):
        assert operation["responses"]["422"]["content"]["application/json"]["schema"] == {
            "$ref": "#/components/schemas/HTTPValidationError",
        }


def test_shader_material_scan_paging_is_optional_and_preserves_prior_openapi() -> None:
    openapi = copy.deepcopy(dashboard_server.app.openapi())
    openapi["info"]["version"] = "<runtime-version>"
    openapi = _without_reviewed_openapi_additions(openapi)
    schema = openapi["components"]["schemas"]["ShaderMaterialScanRequest"]
    assert schema.get("required", []) == []
    properties = schema["properties"]
    assert properties["offset"] == {
        "type": "integer", "minimum": 0, "title": "Offset", "default": 0,
        "description": "Zero-based result offset; follow paging.nextOffset while keeping the avatar and filters unchanged.",
    }
    assert properties["limit"] == {
        "anyOf": [{"type": "integer", "maximum": 100, "minimum": 1}, {"type": "null"}],
        "title": "Limit",
        "description": "Optional page size. Omit with offset 0 and indexOnly false for the existing full result; explicit paging otherwise defaults to 25 rows.",
    }
    assert properties["indexOnly"] == {
        "type": "boolean", "title": "Indexonly", "default": False,
        "description": "Discover exact material IDs, names, renderer paths and shaders in bounded index pages, then read selected details using materialIds. Follow paging.nextOffset until null.",
    }
    request = ShaderMaterialScanRequest()
    assert (request.offset, request.limit, request.index_only) == (0, None, False)
    assert properties["materialIds"]["description"] == "Exact IDs discovered through indexOnly pages; omit to scan all materials."
    # Reversing only the reviewed additive paging fields restores the prior
    # whole contract, guarding every unrelated route and schema field.
    for name in ("offset", "limit", "indexOnly"):
        properties.pop(name)
    properties["materialIds"].pop("description")
    # Reviewed user-tool installation and exact-turn recovery are additive.
    openapi["paths"].pop("/api/app/skill-packages/{skill_package_id}/unity-tools/install")
    session = openapi["paths"]["/api/app/agent/session/{session_id}"]["get"]
    session["parameters"] = [item for item in session["parameters"] if item["name"] != "clientTurnId"]
    assert _canonical_sha256(openapi["components"]["schemas"]) == "7f4ef628eb4fc217b1a3f4815a62b662a25100cff232aa51f916bb3627bee909"
    assert _canonical_sha256(openapi) == "78c4ce0d54a6d008ed0c322b65e9f99838b5a316a18b7168522c3544327c9dd2"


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
