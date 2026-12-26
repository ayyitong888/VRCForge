from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from backend.approval.transactions import _reconcile_failure_outcome, _unify_write_payload
from backend.unity import diagnostics


SCENE = "Assets/Room.unity"
JOB = "a" * 32
VIEWS = [{"position": [x, 2, -4], "target": [0, 1, 0]} for x in (0, 2)]


def core_reply(monkeypatch, data):
    monkeypatch.setattr(diagnostics.observation, "load_dashboard_settings", lambda _: {}, raising=False)
    monkeypatch.setattr(diagnostics, "invoke_unity_mcp", lambda *a, **kw: SimpleNamespace(exit_code=0))
    monkeypatch.setattr(diagnostics, "extract_tool_result_payload", lambda _: data)


@pytest.mark.parametrize("cameras", [VIEWS[:1], VIEWS[::-1]])
def test_requested_camera_sequence_is_not_inferred_from_received_frames(monkeypatch, cameras):
    core_reply(monkeypatch, {
        "jobId": JOB, "scenePath": SCENE, "truncated": False,
        "frames": [{"camera": v, "sampleIndex": 0, "viewIndex": i} for i, v in enumerate(cameras)],
    })
    with pytest.raises(ValueError, match="requested cameras"):
        diagnostics.invoke("capture_views", {"scenePath": SCENE, "views": VIEWS})


@pytest.mark.parametrize("state", ["pending", "partial", "cancelled"])
def test_incomplete_jobs_only_expose_frame_progress(monkeypatch, state):
    args = {"jobId": JOB, "scenePath": SCENE}
    core_reply(monkeypatch, {
        **args, "status": state, "verified": False,
        "frames": [{"sampleIndex": 1, "viewIndex": 0, "imagePath": "local.png", "resourceUri": "unpublished"}],
    })
    result = diagnostics.invoke("get_world_observation", args)
    assert result["frames"] == [{"sampleIndex": 1, "viewIndex": 0}]
    assert result["capturedCount"] == 1 and result["ok"] is (state == "pending")


def test_cancelled_job_retains_observed_exit_in_shared_write_contract(monkeypatch):
    args = {"jobId": JOB, "scenePath": SCENE}
    monkeypatch.setattr(diagnostics, "fresh_play_mode_readback_arguments", lambda *a: args)
    monkeypatch.setattr(diagnostics, "bound_editor_readback", lambda target: nullcontext())
    core_reply(monkeypatch, {
        **args, "status": "cancelled", "error": "cancelled_by_user", "verified": False,
        "finalPlayMode": False, "finalSceneDirty": True, "finalScenePath": SCENE, "frames": [],
    })
    result = diagnostics.finalize(args, {}, {**args, "status": "pending"})
    outcome = _reconcile_failure_outcome(result, {"status": "unknown"}, fallback_summary="interrupted")
    envelope = _unify_write_payload({"outcome": outcome}, outcome)
    assert envelope["status"] == outcome["status"] == "partial"
    assert outcome["jobStatus"] == "cancelled" and "cancelled" in envelope["what"]
    assert envelope["readback"]["finalPlayMode"] is False
    assert envelope["readback"]["finalSceneDirty"] is True
    assert envelope["persistenceState"] == "unknown"


def test_stop_before_poll_does_not_imply_exit(monkeypatch):
    monkeypatch.setattr(diagnostics, "runtime_stop_requested", lambda: True)
    monkeypatch.setattr(diagnostics, "fresh_play_mode_readback_arguments", lambda *a: pytest.fail("polled after stop"))
    result = diagnostics.finalize({"jobId": JOB}, {}, {"jobId": JOB, "status": "pending"})
    assert result["status"] == "cancelled" and "finalPlayMode" not in result
