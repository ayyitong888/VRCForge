"""Offline replay of a four-view audit through the compatible Chat Completions SDK port."""

import base64
import json
import threading
from types import SimpleNamespace as Obj

import pytest

from agent_visual_capture_evidence import ManagedVisualCaptureAuthority, ManagedVisualCaptureError
from backend.unity import vision_audit
from dashboard_api_models import ManagedVisionAuditMultiRequest
from provider_vision_service import ProviderVisionSdkPorts, ProviderVisionSdkRunner, VisionModelConfig, VisionProfileConfig
from unity_mcp_core_client import bind_runtime_core_dispatch
from test_agent_visual_capture_evidence import TASK_BINDING
from test_provider_vision_service import _policy, _service


def _capture(tmp_path, monkeypatch, angles):
    tmp_path = tmp_path / "latest"
    tmp_path.mkdir()
    authority = ManagedVisualCaptureAuthority(tmp_path)
    captures = []
    for angle in angles:
        path = tmp_path / f"{angle}.png"
        path.write_bytes(angle.encode())
        captures.append({"imagePath": str(path), "angle": angle})
    issued = authority.issue(captures, binding=TASK_BINDING)
    monkeypatch.setattr(vision_audit, "MANAGED_VISUAL_CAPTURE_AUTHORITY", authority, raising=False)
    monkeypatch.setattr(vision_audit, "emit_log", lambda *args: None, raising=False)
    return authority, ManagedVisionAuditMultiRequest(
        captureReceipt=issued["captureReceipt"], verificationQuestion="Is the collar visible?",
    )


@pytest.mark.parametrize("finish_reason", ["length", None])
def test_compatible_four_view_usage_failures_and_review_files(tmp_path, monkeypatch, finish_reason):
    angles = ["front", "side_left", "side_right", "back"]
    authority, request = _capture(tmp_path, monkeypatch, angles)
    calls = {}
    arrived = threading.Barrier(4, timeout=4)

    def create(**kwargs):
        content = kwargs["messages"][0]["content"]
        angle = base64.b64decode(content[0]["image_url"]["url"].split(",")[1]).decode()
        calls.setdefault(angle, []).append(kwargs.get("max_tokens"))
        arrived.wait()
        reasoning = {"side_left": 911, "back": 1024}.get(angle, 0)
        text = json.dumps({"status": "inconclusive", "targetAssessable": False,
                           "summary": "Target too small", "issues": [], "annotations": []})
        if reasoning:
            text = '{"status":"pass","summary":"' if angle == "side_left" else ""
        usage = Obj(prompt_tokens=250, completion_tokens=1024 if reasoning else 50,
                    completion_tokens_details=Obj(reasoning_tokens=reasoning))
        if angle == "side_left":
            usage.prompt_tokens_details = Obj(cached_tokens=0)
        return Obj(choices=[Obj(message=Obj(content=text), finish_reason=finish_reason if reasoning else "stop")],
                   usage=usage)

    sdk = ProviderVisionSdkPorts(
        google_client=None, google_part_from_bytes=None, anthropic_client=None,
        openai_client=lambda *args, **kwargs: Obj(chat=Obj(completions=Obj(create=create))),
    )
    main = VisionModelConfig("custom", "fixture", "https://provider.example/v1", "gemini-vision",
                             api_type="chat_completions")
    service = _service(main, VisionProfileConfig("", "", "", "", False), ProviderVisionSdkRunner(_policy(), sdk))
    monkeypatch.setattr(vision_audit, "PROVIDER_VISION", service, raising=False)
    result = vision_audit.audit_managed_avatar_multi_screenshot_sync(request, task_binding=TASK_BINDING)
    rows = result["results"]
    assert [row["angle"] for row in rows] == angles
    assert [row["status"] for row in rows] == ["inconclusive", "failed", "inconclusive", "failed"]
    assert calls == {angle: [4096] for angle in angles}
    assert not result["visualVerified"] and not result["retryable"] and "captureReceipt" not in result
    left, back = rows[1]["providerError"], rows[3]["providerError"]
    assert left["errorType"] == ("output_truncated" if finish_reason else "invalid_json")
    assert back["errorType"] == ("empty_response" if finish_reason else "provider_failure")
    assert result["error"]["model"] == "gemini-vision" and result["error"]["provider"] == "custom"
    assert left["usage"]["cacheReadTokens"] == 0 and "cacheReadTokens" not in back["usage"]
    for error, reasoning in ((left, 911), (back, 1024)):
        assert error["usage"]["reasoningTokens"] == reasoning
        assert error["usage"]["outputTokens"] == 1024
        assert error["usage"].get("finishReason") == finish_reason
    for angle in angles:
        (tmp_path / "latest" / f"{angle}.png").write_bytes(b"replacement")
    for entry, angle in zip(result["reviewImages"], angles, strict=True):
        assert entry["angle"] == angle
        path = tmp_path / entry["artifact"]
        assert path.read_bytes() == angle.encode()
        with pytest.raises(ManagedVisualCaptureError):
            authority.read_managed_image(path)


def test_malformed_json_keeps_selected_route(monkeypatch):
    analysis = {"status": "analyzed", "text": "{", "provider": "custom", "model": "gemini-vision"}
    monkeypatch.setattr(vision_audit, "PROVIDER_VISION", Obj(analyze_prompt=lambda *_: analysis), raising=False)
    with pytest.raises(vision_audit.VisionProviderRequestError) as exc:
        vision_audit.run_provider_vision_audit_bytes(b"image")
    assert exc.value.details["errorType"] == "invalid_json"
    assert exc.value.details["model"] == "gemini-vision"
    assert exc.value.details["provider"] == "custom"


def test_stopped_turn_does_not_start_queued_fifth_request(tmp_path, monkeypatch):
    angles = ["front", "side_left", "side_right", "back", "bottom"]
    _, request = _capture(tmp_path, monkeypatch, angles)
    started = []
    stopped = threading.Event()
    first_wave = threading.Barrier(4, action=stopped.set, timeout=3)

    def analyze(image, **kwargs):
        started.append(image.decode())
        if image != b"bottom":
            first_wave.wait()
        return vision_audit.normalize_vision_audit_payload({
            "status": "pass", "targetAssessable": True, "summary": "Visible", "issues": [], "annotations": [],
        }, targeted=True)

    def admit(*, write, settlement_read):
        assert not write and not settlement_read
        return not stopped.is_set()

    monkeypatch.setattr(vision_audit, "run_provider_vision_audit_bytes", analyze)
    with bind_runtime_core_dispatch(admit):
        result = vision_audit.audit_managed_avatar_multi_screenshot_sync(request, task_binding=TASK_BINDING)
    assert sorted(started) == sorted(angles[:4])
    assert [row["status"] for row in result["results"]] == ["pass"] * 4 + ["failed"]
    assert "stopped" in result["results"][-1]["error"]
    assert result["visualVerified"] is False and result["retryable"] is False
    assert not any(t.name.startswith("vision-audit") for t in threading.enumerate())
