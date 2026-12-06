from types import SimpleNamespace

import unity_status_service
from tests.test_unity_status_service import make_service
from unity_mcp_core_client import UnityMcpCoreError


def test_unrelated_connection_error_does_not_become_a_version_mismatch(monkeypatch, tmp_path):
    class OfflineCore:
        def __init__(self, *_args, **_kwargs):
            raise UnityMcpCoreError("offline")

    monkeypatch.setattr(unity_status_service, "UnityMcpCoreClient", OfflineCore)
    status = make_service().build_unity_status_snapshot(
        SimpleNamespace(unity_mcp_timeout_seconds=5), tmp_path,
    )
    assert "versionMismatch" not in status["readiness"]
    assert status["readiness"]["ready"] is False
