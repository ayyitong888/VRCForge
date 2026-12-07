"""Regression checks for lazy heavy SDK and HTTP client initialization at startup."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import runtime_planner_service as planner


ROOT = Path(__file__).resolve().parents[1]


def test_importing_dashboard_server_defers_heavy_provider_and_http_modules():
    code = """
import sys
import dashboard_server  # noqa: F401
forbidden = [
    name for name in (
        "google.genai",
        "openai",
        "anthropic",
        "mcp",
        "aiohttp",
    )
    if name in sys.modules
]
assert not forbidden, f"Heavy modules loaded eagerly at import: {forbidden}"
svc_mod = sys.modules.get("chatgpt_integration.service")
assert svc_mod is None or getattr(svc_mod, "_singleton", None) is None, "ChatGPTAuthService initialized eagerly"
"""
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", code],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_planner_exception_classification_works_when_sdks_are_loaded():
    import google.genai.errors as genai_errors
    import httpx
    from anthropic import APIConnectionError as AnthropicConnectionError, APITimeoutError as AnthropicTimeoutError
    from openai import APIConnectionError as OpenAIConnectionError, APITimeoutError as OpenAITimeoutError

    timeout_req = httpx.Request("GET", "https://example.invalid")
    assert planner.RuntimePlannerService._planner_failure_code(httpx.ReadTimeout("slow", request=timeout_req)) == "provider_timeout"
    assert planner.RuntimePlannerService._planner_failure_code(httpx.ConnectError("down", request=timeout_req)) == "provider_connection_failed"
    assert planner.RuntimePlannerService._planner_failure_code(OpenAITimeoutError(request=timeout_req)) == "provider_timeout"
    assert planner.RuntimePlannerService._planner_failure_code(OpenAIConnectionError(request=timeout_req)) == "provider_connection_failed"
    assert planner.RuntimePlannerService._planner_failure_code(AnthropicTimeoutError(request=timeout_req)) == "provider_timeout"
    assert planner.RuntimePlannerService._planner_failure_code(AnthropicConnectionError(request=timeout_req)) == "provider_connection_failed"

    fake_gemini_err = genai_errors.APIError(429, {"error": {"message": "rate limited"}}, None)
    assert planner.RuntimePlannerService._provider_http_status(fake_gemini_err) == 429
