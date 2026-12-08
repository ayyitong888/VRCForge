from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import dashboard_server
from backend.host import updates


class FakeAppUpdateService:
    def __init__(self) -> None:
        self.calls = 0

    def check(self, *, refresh: bool = False) -> dict[str, object]:
        self.calls += 1
        self.refresh = refresh
        return {
            "ok": False,
            "schema": "vrcforge.app_update.v1",
            "status": "unavailable",
            "currentVersion": "1.6.0",
            "latestVersion": "",
            "releaseUrl": "",
            "shouldNotify": False,
        }


def test_app_update_route_is_app_only_and_has_no_mode(monkeypatch) -> None:
    fake = FakeAppUpdateService()
    monkeypatch.setattr(updates, "APP_UPDATE_SERVICE", fake)

    result = TestClient(dashboard_server.app).get("/api/app/update").json()

    assert result["schema"] == "vrcforge.app_update.v1"
    assert result["shouldNotify"] is False
    assert fake.calls == 1
    routes = {
        (route.path, tuple(getattr(route, "methods", None) or ()))
        for route in dashboard_server.app.routes
    }
    assert ("/api/app/update", ("GET",)) in routes
    tool_names = {tool["name"] for tool in dashboard_server.AGENT_GATEWAY.registry_projection.build_tool_registry()["tools"]}
    assert "app_update" not in tool_names
    assert "check_app_update" not in tool_names
    assert "vrcforge_check_app_update" not in tool_names


def test_app_update_route_forwards_explicit_refresh(monkeypatch) -> None:
    fake = FakeAppUpdateService()
    monkeypatch.setattr(updates, "APP_UPDATE_SERVICE", fake)

    TestClient(dashboard_server.app).get("/api/app/update", params={"refresh": "true"}).raise_for_status()

    assert fake.calls == 1
    assert fake.refresh is True


@pytest.mark.parametrize("version", ["1.11.2-rc", "1.11.2-beta.1+build.7"])
def test_prerelease_update_returns_200_without_blocking_on_stable_feed(monkeypatch, version):
    def unexpected_fetch(*args):
        pytest.fail("prerelease should stay on its release channel")

    monkeypatch.setattr(dashboard_server.app, "version", version)
    monkeypatch.setattr(updates, "APP_UPDATE_SERVICE", None)
    monkeypatch.setattr("app_update_service.GitHubReleaseClient.fetch", unexpected_fetch)
    client = TestClient(dashboard_server.app, raise_server_exceptions=False)

    response = client.get("/api/app/update?refresh=true")

    assert response.status_code == 200
    assert response.json() == {
        "ok": True, "schema": "vrcforge.app_update.v1", "status": "up_to_date",
        "currentVersion": version, "currentPrerelease": True, "latestVersion": "",
        "releaseUrl": "", "shouldNotify": False,
    }


def test_nightly_update_reports_next_1_as_newer_than_next(monkeypatch):
    monkeypatch.setattr(dashboard_server.app, "version", "1.12.0-next")
    monkeypatch.setattr(updates, "APP_UPDATE_SERVICE", None)
    monkeypatch.setattr(
        "app_update_service.GitHubReleaseClient.fetch",
        lambda *_args: b'[{"tag_name":"v1.12.0-next.1","draft":false,"prerelease":true}]',
    )

    response = TestClient(dashboard_server.app).get("/api/app/update?refresh=true")

    assert response.status_code == 200
    assert response.json() == {
        "ok": True, "schema": "vrcforge.app_update.v1", "status": "update_available",
        "currentVersion": "1.12.0-next", "currentPrerelease": True, "latestVersion": "1.12.0-next.1",
        "releaseUrl": "https://github.com/ayyitong888/VRCForge/releases/tag/v1.12.0-next.1", "shouldNotify": True,
    }
