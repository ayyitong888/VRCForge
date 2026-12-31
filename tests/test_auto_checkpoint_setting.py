import json
from threading import RLock
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.application.external_agent import ExternalAgentConnections
from backend.external.config import AgentGatewayConfig, ExternalConfigStore
from backend.transport.auth import DashboardAuth
from backend.transport.http.connectors import build_app_connectors_router, build_connectors_router


def _settings_app(config: ExternalConfigStore) -> FastAPI:
    connections = object.__new__(ExternalAgentConnections)
    connections.connectors = SimpleNamespace(config=config)
    connections.checkpoint_recovery = SimpleNamespace()
    connections.external_agent_status_sync = lambda *_args, **_kwargs: {
        "gateway": {"autoCheckpointsEnabled": config.ensure_config().auto_checkpoints_enabled}
    }
    app = FastAPI()
    app.include_router(build_app_connectors_router(connections, DashboardAuth("", False)))
    return app


def test_auto_checkpoints_setting_reads_writes_restarts_and_rejects_invalid(tmp_path):
    profile = tmp_path / "isolated-profile"
    profile.mkdir()
    config_path = profile / "agent_gateway.json"
    store = ExternalConfigStore(config_path, RLock())

    assert store.ensure_config().auto_checkpoints_enabled is True
    client = TestClient(_settings_app(store))

    disabled = client.post(
        "/api/app/external-agent/gateway", json={"autoCheckpointsEnabled": False},
    )
    assert disabled.status_code == 200
    assert disabled.json()["gateway"]["autoCheckpointsEnabled"] is False
    assert json.loads(config_path.read_text(encoding="utf-8"))["auto_checkpoints_enabled"] is False
    assert ExternalConfigStore(config_path, RLock()).ensure_config().auto_checkpoints_enabled is False

    enabled = client.post(
        "/api/app/external-agent/gateway", json={"autoCheckpointsEnabled": True},
    )
    assert enabled.status_code == 200
    assert enabled.json()["gateway"]["autoCheckpointsEnabled"] is True
    assert ExternalConfigStore(config_path, RLock()).ensure_config().auto_checkpoints_enabled is True

    invalid = client.post(
        "/api/app/external-agent/gateway", json={"autoCheckpointsEnabled": "false"},
    )
    assert invalid.status_code == 422
    assert ExternalConfigStore(config_path, RLock()).ensure_config().auto_checkpoints_enabled is True

    stored = json.loads(config_path.read_text(encoding="utf-8"))
    stored["auto_checkpoints_enabled"] = "false"
    config_path.write_text(json.dumps(stored), encoding="utf-8")
    repaired = ExternalConfigStore(config_path, RLock()).ensure_config()
    assert repaired.auto_checkpoints_enabled is True
    assert json.loads(config_path.read_text(encoding="utf-8"))["auto_checkpoints_enabled"] is True


def test_gateway_config_setting_defaults_on_and_save_normalizes_invalid_values(tmp_path):
    path = tmp_path / "agent_gateway.json"
    store = ExternalConfigStore(path, RLock())
    config = AgentGatewayConfig(auto_checkpoints_enabled="false")
    store.save_config(config)
    assert json.loads(path.read_text(encoding="utf-8"))["auto_checkpoints_enabled"] is True


def test_gateway_settings_api_is_not_registered_on_agent_mcp_router(tmp_path):
    config = ExternalConfigStore(tmp_path / "agent_gateway.json", RLock())
    router = build_connectors_router(config, SimpleNamespace())
    paths = {route.path for route in router.routes}
    assert "/api/app/external-agent/gateway" not in paths
    assert all(path.startswith("/api/agent/") for path in paths)
