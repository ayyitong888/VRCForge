from types import SimpleNamespace

import pytest

from backend.unity import build


JOB_ID = "24bad33d3e2245f8a07abaa586112ecd"


@pytest.mark.parametrize("signal_status", ["completed", "timed_out", "unavailable"])
def test_build_test_waits_for_the_original_completion_signal(monkeypatch, signal_status):
    terminal = {"jobId": JOB_ID, "status": "completed", "localTestRegistered": True}
    requests = []

    class Client:
        def __init__(self, project_path, *, timeout_seconds):
            assert project_path == "G"
            assert timeout_seconds > 180

        def _request(self, method, params, *, execution_context):
            assert method == "server/wait-build-test" and execution_context == {"lane": "app_build_test_poll"}
            requests.append(("wait", params["jobId"]))
            return {"status": signal_status, "result": terminal}

    def read(settings, job_id, tool):
        assert tool == "vrc_build_test_avatar"
        requests.append(("read", job_id))
        return {"jobId": job_id, "status": "running"}

    monkeypatch.setattr(build, "UnityMcpCoreClient", Client)
    monkeypatch.setattr(build, "load_dashboard_settings", lambda _: SimpleNamespace(unity_project_path="G"), raising=False)
    monkeypatch.setattr(build, "_read_build_test_status", read)

    result = build.wait_build_test_status_sync({"projectPath": "G", "jobId": JOB_ID})
    if signal_status == "completed":
        assert result == terminal
        assert requests == [("wait", JOB_ID)]
    else:
        assert result == {"jobId": JOB_ID, "status": "running"}
        assert requests == [("wait", JOB_ID), ("read", JOB_ID)]
