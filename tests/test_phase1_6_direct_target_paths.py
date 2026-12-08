from __future__ import annotations
from unity_execution_plans_scene import build_scene_execution_plan

import base64
import copy
import hashlib
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend.unity import editor as unity_editor
from backend.unity import scene as unity_scene
from backend.host import composition
from backend.host.gateway import AgentGateway
from external_mcp_approval import create_agent_mcp_app
from agent_mcp_2026 import PROTOCOL_VERSION
from tests.test_phase1_5_core_client import _PersistentFakeCore
from tests.test_unity_mcp_core_client import (
    CORE_IDENTITY,
    HANDSHAKE_PROTOCOL,
    MODERN_PROTOCOL_VERSION,
    TOOL_CONTRACT_VERSION,
    _discovery_result,
    _tool_entry,
    _write_descriptor,
)
from unity_mcp_core_client import (
    EXPECTED_TOOL_NAMES,
    PRODUCT_VERSION,
    TRANSPORT_SCHEMA,
    clear_cached_session_token,
    close_cached_core_connections,
)
from unity_mcp_tool_contract import EXPECTED_TOOL_COUNT


def _rpc(method: str, params: dict[str, Any] | None = None, req_id: int = 1) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "method": method,
        "params": {
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION,
                "io.modelcontextprotocol/clientCapabilities": {},
            },
            **(params or {}),
        },
    }


def _mcp_headers(token: str, method: str, name: str | None = None) -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "Mcp-Method": method,
        "MCP-Protocol-Version": PROTOCOL_VERSION,
    }
    if name is not None:
        headers["Mcp-Name"] = name
    return headers


def _make_fake_core_project(
    tmp_path: Path,
    name: str,
    handler_fn: Any,
    *,
    token_box: dict[str, str] | None = None,
) -> tuple[Path, _PersistentFakeCore, Path, dict[str, Any]]:
    project_root = tmp_path / name
    descriptor_dir = project_root / "Library" / "VRCForge"
    descriptor_dir.mkdir(parents=True, exist_ok=True)
    descriptor_path = descriptor_dir / "mcp-core.json"
    token_state = token_box if token_box is not None else {"token": f"tok-{name}", "instance": f"inst-{name}"}
    core = _PersistentFakeCore(handler_fn)
    raw_project_path = str(project_root.resolve())

    descriptor = {
        "schema": TRANSPORT_SCHEMA,
        "transport": "tcp-newline-jsonrpc",
        "protocolVersion": MODERN_PROTOCOL_VERSION,
        "supportedProtocolVersions": [MODERN_PROTOCOL_VERSION],
        "minimumProtocolVersion": MODERN_PROTOCOL_VERSION,
        "maximumProtocolVersion": MODERN_PROTOCOL_VERSION,
        "coreIdentity": CORE_IDENTITY,
        "handshakeProtocol": HANDSHAKE_PROTOCOL,
        "productVersion": PRODUCT_VERSION,
        "toolContractVersion": TOOL_CONTRACT_VERSION,
        "authMode": "bearer-per-request",
        "executionPolicy": "read-direct-app-process-approved-writes",
        "host": "127.0.0.1",
        "port": core.port,
        "authToken": base64.b64encode(b"d" * 32).decode("ascii"),
        "instanceId": token_state["instance"],
        "processId": 123,
        "projectPath": raw_project_path,
        "projectId": hashlib.sha256(raw_project_path.encode("utf-8")).hexdigest(),
        "projectIdSource": "normalized_project_path_sha256",
        "toolCount": EXPECTED_TOOL_COUNT,
    }

    def handle_with_token(method: str, params: dict[str, Any], _core: Any, _conn: Any) -> dict[str, Any]:
        if method == "server/discover":
            disc = _discovery_result({"message": {"params": params}})
            disc["instanceId"] = token_state["instance"]
            disc["sessionToken"] = token_state["token"]
            return disc
        if method == "tools/list":
            tools = [_tool_entry(tool_name) for tool_name in sorted(EXPECTED_TOOL_NAMES)]
            return {"resultType": "complete", "tools": tools, "toolContractVersion": TOOL_CONTRACT_VERSION}
        if method == "tools/call":
            _, payload = handler_fn(params)
            return {
                "resultType": "complete",
                "content": [{"type": "text", "text": "ok"}],
                "isError": False,
                **payload,
            }
        raise AssertionError(f"Unexpected method: {method}")

    core._handler_fn = handle_with_token
    _write_descriptor(descriptor_path, descriptor, core.port)
    return project_root, core, descriptor_path, descriptor


def _register_direct_property_tools(
    gateway: AgentGateway,
    *,
    monkeypatch: pytest.MonkeyPatch,
    fake_cores: dict[str, _PersistentFakeCore],
    checkpoints_created: list[dict[str, Any]],
) -> None:
    def _get_property(params: dict[str, Any]) -> dict[str, Any]:
        return unity_editor.read_component_property_sync(params)

    def _set_property(params: dict[str, Any]) -> dict[str, Any]:
        return unity_scene.set_component_property_sync(params)

    def _prepare_checkpoint(project_root: Path, arguments: dict[str, Any]) -> dict[str, Any]:
        from unity_component_checkpoint import prepare_component_property_checkpoint

        def fake_prepare(root: Path, *, checkpoint_files: list[str] | None = None) -> dict[str, Any]:
            entry = {
                "ok": True,
                "id": f"ckpt_{len(checkpoints_created) + 1}",
                "projectRoot": str(root),
                "archiveAssetPaths": list(checkpoint_files or []),
            }
            checkpoints_created.append(entry)
            return copy.deepcopy(entry)

        return prepare_component_property_checkpoint(
            project_root,
            arguments,
            build_plan=build_scene_execution_plan,
            inspect_owner=_get_property,
            prepare=fake_prepare,
        )

    monkeypatch.setattr(composition, "AGENT_GATEWAY", gateway)
    gateway.register_tool(
        "vrcforge_get_property",
        "When to use: Read a component property by path or GlobalObjectId. When NOT to use: Modifying a property.",
        "read/unity",
        _get_property,
        write=False,
    )
    gateway.approval_transactions.register_write_handler(
        "vrcforge_set_property",
        "When to use: Set a component property by direct path or GlobalObjectId. When NOT to use: Reading properties.",
        "medium",
        _set_property,
        checkpoint_prepare_handler=_prepare_checkpoint,
        approved_execution_plan_builder=lambda args: build_scene_execution_plan("vrcforge_set_property", args),
        requires_approved_execution_context=True,
    )
    monkeypatch.setattr(
        "backend.approval.transactions.is_unity_project_root",
        lambda root: str(root) in fake_cores or Path(root).is_dir(),
    )


def _new_mcp_client(gateway: AgentGateway) -> TestClient:
    return TestClient(create_agent_mcp_app(gateway))


def test_direct_read_write_reload_100_objects_and_connected_project_selection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    close_cached_core_connections()
    clear_cached_session_token()

    recorded_calls: list[tuple[str, dict[str, Any]]] = []
    values = {"Assets/Scenes/A.unity::Avatar/Head": 1.0}
    checkpoints_created: list[dict[str, Any]] = []

    def make_handler(project_label: str) -> Any:
        def _handler(params: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
            tool_name = str(params.get("name") or "")
            args = dict(params.get("arguments") or {})
            recorded_calls.append((project_label, {"name": tool_name, "arguments": args}))
            if tool_name == "vrc_get_property":
                go_path = str(args.get("gameObjectPath") or "")
                scene_path = str(args.get("scenePath") or "Assets/Scenes/A.unity")
                result: dict[str, Any] = {
                    "success": True,
                    "ok": True,
                    "status": "ok",
                    "project": project_label,
                    "scenePath": scene_path,
                    "gameObjectPath": go_path,
                    "componentType": args.get("componentType"),
                    "propertyPath": args.get("propertyPath"),
                    "propertyValue": values.get(f"{scene_path}::{go_path}", go_path),
                }
                if args.get("includeCheckpointScope") is True:
                    result["checkpointScope"] = {
                        "schema": "vrcforge.component_property_checkpoint.v1",
                        "ownerKind": "scene",
                        "scenePath": scene_path,
                        "sceneGuid": "1234567890abcdef1234567890abcdef",
                        "objectGlobalObjectId": f"gid:{go_path}",
                        "componentGlobalObjectId": f"cid:{go_path}",
                        "componentType": str(args.get("componentType") or ""),
                        "componentIndex": int(args.get("componentIndex") or 0),
                        "propertyPath": str(args.get("propertyPath") or ""),
                        "archiveAssetPaths": [scene_path],
                        "archiveScope": "scene",
                    }
                return True, {"structuredContent": result}
            if tool_name == "vrc_set_property":
                go_path = str(args.get("gameObjectPath") or "")
                scene_path = str(args.get("scenePath") or "Assets/Scenes/A.unity")
                values[f"{scene_path}::{go_path}"] = args.get("value")
                return True, {
                    "structuredContent": {
                        "success": True,
                        "ok": True,
                        "status": "done",
                        "mutationStarted": True,
                        "mutationApplied": True,
                        "committed": True,
                        "persistenceState": "in_memory_only",
                        "sceneSaved": False,
                        "inMemoryReadback": True,
                        "readbackVerified": True,
                        "changed": True,
                        "gameObjectPath": go_path,
                        "scenePath": scene_path,
                        "after": args.get("value"),
                        "readback": {"propertyValue": args.get("value")},
                    }
                }
            raise AssertionError(f"Unexpected Core tool call: {tool_name}")

        return _handler

    token_a = {"token": "tok-A-1", "instance": "inst-A-1"}
    proj_a, core_a, desc_path_a, desc_a = _make_fake_core_project(tmp_path, "ProjA", make_handler("A"), token_box=token_a)
    proj_b, core_b, _desc_path_b, _desc_b = _make_fake_core_project(tmp_path, "ProjB", make_handler("B"))
    fake_cores = {str(proj_a): core_a, str(proj_b): core_b}

    try:
        gateway = AgentGateway(tmp_path / "gw1" / "gateway.json", tmp_path / "gw1" / "audit")
        cfg = gateway.external_config.ensure_config()
        cfg.enabled = True
        cfg.permission_mode = "approve_every_write"
        gateway.external_config.save_config(cfg)
        _register_direct_property_tools(gateway, monkeypatch=monkeypatch, fake_cores=fake_cores, checkpoints_created=checkpoints_created)

        with _new_mcp_client(gateway) as client:
            # Verify removed bind/refresh tools are not exposed
            listed = client.post("/mcp", headers=_mcp_headers(cfg.token, "tools/list"), json=_rpc("tools/list", {"exposureLayer": "execution", "toolBlocks": ["*"]}))
            assert listed.status_code == 200, listed.text
            exposed_names = {item["name"] for item in listed.json()["result"]["tools"]}
            assert "vrcforge_bind_execution_target" not in exposed_names
            assert "vrcforge_refresh_execution_target" not in exposed_names

            # Acceptance 1: Direct external read with scenePath + gameObjectPath (no bind, no list, no executionTarget)
            read_resp = client.post(
                "/mcp",
                headers=_mcp_headers(cfg.token, "tools/call", "vrcforge_get_property"),
                json=_rpc("tools/call", {
                    "name": "vrcforge_get_property",
                    "arguments": {
                        "projectPath": str(proj_a),
                        "scenePath": "Assets/Scenes/A.unity",
                        "gameObjectPath": "Avatar/Head",
                        "componentType": "UnityEngine.Transform",
                        "propertyPath": "localScale",
                    },
                }),
            )
            assert read_resp.status_code == 200, read_resp.text
            read_sc = read_resp.json()["result"]["structuredContent"]
            assert read_sc["status"] == "ok", read_sc
            assert read_sc["result"]["propertyValue"] == 1.0
            assert recorded_calls[-1][1]["arguments"]["scenePath"] == "Assets/Scenes/A.unity"
            assert "executionTarget" not in recorded_calls[-1][1]["arguments"]

            # Acceptance 2: Direct external write through approval -> checkpoint -> apply -> readback without executionTarget
            write_args = {
                "projectPath": str(proj_a),
                "scenePath": "Assets/Scenes/A.unity",
                "gameObjectPath": "Avatar/Head",
                "componentType": "UnityEngine.Transform",
                "propertyPath": "localScale",
                "value": 2.5,
            }
            proposal_resp = client.post(
                "/mcp",
                headers=_mcp_headers(cfg.token, "tools/call", "vrcforge_set_property"),
                json=_rpc("tools/call", {"name": "vrcforge_set_property", "arguments": write_args}),
            )
            assert proposal_resp.status_code == 200, proposal_resp.text
            proposal_sc = proposal_resp.json()["result"]["structuredContent"]
            assert proposal_sc["status"] == "awaiting_approval", proposal_sc
            confirmation = proposal_sc["confirmation"]
            gateway.decide_external_mcp_confirmation(
                confirmation["operationId"],
                "approve",
                expected_project_root=str(proj_a),
                global_only=False,
            )

            apply_resp = client.post(
                "/mcp",
                headers=_mcp_headers(cfg.token, "tools/call", "vrcforge_set_property"),
                json=_rpc("tools/call", {
                    "name": "vrcforge_set_property",
                    "arguments": {**write_args, "confirmation": confirmation},
                }),
            )
            assert apply_resp.status_code == 200, apply_resp.text
            apply_sc = apply_resp.json()["result"]["structuredContent"]
            assert apply_sc["status"] == "done", f"error={apply_sc.get('error')} outcome={apply_sc.get('outcome')} errDetails={apply_sc.get('errorDetails')}"
            assert apply_sc["result"]["readback"]["value"] == 2.5
            assert len(checkpoints_created) == 1
            assert checkpoints_created[0]["archiveAssetPaths"] == ["Assets/Scenes/A.unity"]
            assert recorded_calls[-1][1]["name"] == "vrc_set_property"
            assert recorded_calls[-1][1]["arguments"]["scenePath"] == "Assets/Scenes/A.unity"

            # Acceptance 4: 100 distinct objects in a single session (no 64-handle limit, no 409)
            for idx in range(100):
                batch_resp = client.post(
                    "/mcp",
                    headers=_mcp_headers(cfg.token, "tools/call", "vrcforge_get_property"),
                    json=_rpc("tools/call", {
                        "name": "vrcforge_get_property",
                        "arguments": {
                            "projectPath": str(proj_a),
                            "scenePath": "Assets/Scenes/A.unity",
                            "gameObjectPath": f"Avatar/Item_{idx:02d}",
                            "componentType": "UnityEngine.Transform",
                            "propertyPath": "localPosition",
                        },
                    }),
                )
                assert batch_resp.status_code == 200, batch_resp.text
                assert batch_resp.json()["result"]["structuredContent"]["result"]["propertyValue"] == f"Avatar/Item_{idx:02d}"

        # Acceptance 3: Domain reload + Gateway restart with same path (no 409)
        close_cached_core_connections(proj_a)
        clear_cached_session_token(proj_a)
        token_a["token"] = "tok-A-reloaded"
        token_a["instance"] = "inst-A-reloaded"
        desc_a["instanceId"] = token_a["instance"]
        _write_descriptor(desc_path_a, desc_a, core_a.port)
        restarted_gw = AgentGateway(tmp_path / "gw2" / "gateway.json", tmp_path / "gw2" / "audit")
        cfg2 = restarted_gw.external_config.ensure_config()
        cfg2.enabled = True
        restarted_gw.external_config.save_config(cfg2)
        _register_direct_property_tools(restarted_gw, monkeypatch=monkeypatch, fake_cores=fake_cores, checkpoints_created=checkpoints_created)

        with _new_mcp_client(restarted_gw) as client2:
            after_reload = client2.post(
                "/mcp",
                headers=_mcp_headers(cfg2.token, "tools/call", "vrcforge_get_property"),
                json=_rpc("tools/call", {
                    "name": "vrcforge_get_property",
                    "arguments": {
                        "projectPath": str(proj_a),
                        "scenePath": "Assets/Scenes/A.unity",
                        "gameObjectPath": "Avatar/Head",
                        "componentType": "UnityEngine.Transform",
                        "propertyPath": "localScale",
                    },
                }),
            )
            assert after_reload.status_code == 200, after_reload.text
            assert after_reload.json()["result"]["structuredContent"]["result"]["propertyValue"] == 2.5

            # Acceptance 5: Connect Project B as well -> omitting projectPath fails with not_executed & lists both projects
            init_b = client2.post(
                "/mcp",
                headers=_mcp_headers(cfg2.token, "tools/call", "vrcforge_get_property"),
                json=_rpc("tools/call", {
                    "name": "vrcforge_get_property",
                    "arguments": {
                        "projectPath": str(proj_b),
                        "scenePath": "Assets/Scenes/B.unity",
                        "gameObjectPath": "Avatar/Head",
                        "componentType": "UnityEngine.Transform",
                        "propertyPath": "localScale",
                    },
                }),
            )
            assert init_b.status_code == 200, init_b.text

            ambig_write = client2.post(
                "/mcp",
                headers=_mcp_headers(cfg2.token, "tools/call", "vrcforge_set_property"),
                json=_rpc("tools/call", {
                    "name": "vrcforge_set_property",
                    "arguments": {
                        "gameObjectPath": "Avatar/Head",
                        "componentType": "UnityEngine.Transform",
                        "propertyPath": "localScale",
                        "value": 3.0,
                    },
                }),
            )
            assert ambig_write.status_code == 409, ambig_write.text
            ambig_data = ambig_write.json()["error"]["data"]
            assert ambig_data["status"] == "not_executed"
            assert ambig_data["errorCode"] == "multiple_projects_connected"
            assert set(ambig_data["details"]["connectedProjects"]) == {str(proj_a), str(proj_b)}

            # Explicitly passing projectPath succeeds while both are connected
            explicit_read = client2.post(
                "/mcp",
                headers=_mcp_headers(cfg2.token, "tools/call", "vrcforge_get_property"),
                json=_rpc("tools/call", {
                    "name": "vrcforge_get_property",
                    "arguments": {
                        "projectPath": str(proj_b),
                        "gameObjectPath": "Avatar/Head",
                        "componentType": "UnityEngine.Transform",
                        "propertyPath": "localScale",
                    },
                }),
            )
            assert explicit_read.status_code == 200, explicit_read.text
            assert explicit_read.json()["result"]["structuredContent"]["result"]["project"] == "B"

            # Disconnect ProjB -> only ProjA connected -> omitting projectPath auto-selects ProjA!
            close_cached_core_connections(proj_b)
            clear_cached_session_token(proj_b)
            auto_read = client2.post(
                "/mcp",
                headers=_mcp_headers(cfg2.token, "tools/call", "vrcforge_get_property"),
                json=_rpc("tools/call", {
                    "name": "vrcforge_get_property",
                    "arguments": {
                        "gameObjectPath": "Avatar/Head",
                        "componentType": "UnityEngine.Transform",
                        "propertyPath": "localScale",
                    },
                }),
            )
            assert auto_read.status_code == 200, auto_read.text
            assert auto_read.json()["result"]["structuredContent"]["result"]["project"] == "A"
    finally:
        close_cached_core_connections()
        clear_cached_session_token()
        core_a.close()
        core_b.close()
