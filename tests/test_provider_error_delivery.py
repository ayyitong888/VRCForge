"""Keep the upstream diagnosis visible without replaying tools or leaking SDK internals."""
from unittest.mock import Mock
from types import SimpleNamespace

import httpx
import pytest
from openai import InternalServerError

from agent_runtime_event_projection import project_runtime_turn_event
from backend.agent import failures
from backend.application.turn_completion import TurnCompletion
from backend.diagnostics.logs import DashboardLogs
from backend.sessions.timeline import _desktop_turn
from diagnostic_logging import DiagnosticLogManager
from diagnostic_privacy import DiagnosticPrivacy
from provider_runtime_adapters import OpenAIResponsesAdapter
from tests.test_runtime_planner_service import PlannerModelResult, RetrySequenceModel, service


def failure(body, status=503, headers=None):
    response = httpx.Response(status, request=httpx.Request("POST", "https://example.invalid/v1/responses"), headers=headers)
    exc = InternalServerError("Service unavailable: SDK diagnostic only", response=response, body=body)
    exc.stream_started = False
    return exc


def execute(exc):
    waits = []
    model = RetrySequenceModel([exc] * 6, PlannerModelResult("unused"))
    plan = service(model=model).plan_agent_turn(
        "check", {}, {}, context_usage={"requestCount": 1}, provider_retry_wait=lambda delay: waits.append(delay) or True,
    )
    return plan, model.calls, waits


@pytest.mark.parametrize("body, code, message", [
    ({"code": "service_stopped", "type": "server_error", "param": None,
      "message": 'Service unavailable: generation service stopped: click "Start service" in the console'},
     "service_stopped", 'Service unavailable: generation service stopped: click "Start service" in the console'),
    ({"error": {"code": "worker-pool-disabled", "message": "该实例已停用，须管理员恢复。"}},
     "worker-pool-disabled", "该实例已停用，须管理员恢复。"),
])
def test_non_transient_upstream_survives_terminal_channels_and_one_log(tmp_path, body, code, message):
    plan, calls, waits = execute(failure(body))
    assert calls == 1 and waits == []
    assert plan["reply"] == "" and plan["plannerFailure"]["phase"] == "post_tool"
    assert not plan["plannerFailure"]["retryable"]
    assert plan["plannerFailure"]["retryDecision"] == "NO_MORE_RETRY"
    assert plan["plannerFailure"]["providerError"]["body"] == body
    turn = {"sessionId": "fixture", "turnId": "one-turn", "continuationSource": "foreground_completed", "plan": plan}
    event = project_runtime_turn_event(turn)
    for surface in (turn, event, _desktop_turn(event), _desktop_turn(turn)):
        projected = surface["plan"]
        assert projected["hardError"]["code"] == "provider_server_error"
        detail = projected["hardError"]["detail"]
        assert (detail["statusCode"], detail["providerCode"], detail["providerMessage"]) == (503, code, message)
        assert projected["plannerFailure"]["providerError"]["code"] == code
    assert "body" not in event["plan"]["plannerFailure"]["providerError"]
    manager = DiagnosticLogManager(tmp_path / "logs", tmp_path / "config.json", DiagnosticPrivacy(tmp_path))
    logs = DashboardLogs(manager, dict, Mock(), Mock())
    TurnCompletion(Mock(), None, None, logs, Mock()).attach(turn)
    rows = manager.tail_entries()
    assert len(rows) == 1
    row = rows[0]
    assert row["level"] in {"warn", "error"} and row["data"]["turnId"] == "one-turn"
    assert row["data"]["providerMessage"] == message and row["data"]["providerCode"] == code
    assert row["data"]["statusCode"] == 503 and row["data"]["retryAttempts"] == 0
    assert "SDK diagnostic" not in str(rows)


def test_legacy_responses_tool_output_reaches_watchdog_before_completion():
    activity = []
    adapter = OpenAIResponsesAdapter(api_key="offline", base_url="https://example.invalid")
    with pytest.raises(RuntimeError):
        adapter._consume_stream(iter([
            {"type": "response.output_item.added", "item": {"type": "function_call"}, "output_index": 0},
            {"type": "error", "message": "disconnected"},
        ]), lambda _: None, planner_mode=True, activity_callback=activity.append)
    assert activity == [{"kind": "tool_call_activity"}]


def test_body_is_not_a_public_error_and_logged_credentials_are_not_repeated():
    exc = failure({"error": {"code": "wrong_param", "message": "Malformed input. Bearer private_fixture_value",
                             "input": "request trace", "headers": {"authorization": "secret-header"}}}, 400)
    plan, calls, _ = execute(exc)
    assert calls == 1
    payload = {"sessionId": "fixture", "turnId": "bad-input", "continuationSource": "foreground_completed", "plan": plan}
    saved = _desktop_turn(project_runtime_turn_event(payload))
    detail = saved["plan"]["businessStatus"]["detail"]
    assert detail["providerCode"] == "wrong_param" and "Malformed input." in detail["providerMessage"]
    logs = Mock()
    TurnCompletion(Mock(), None, None, logs, Mock()).attach(payload)
    assert logs.emit_log.call_count == 1
    for secret in ("secret-header", "private_fixture_value", "request trace", "SDK diagnostic"):
        assert secret not in str(saved) and secret not in str(logs.emit_log.call_args)


@pytest.mark.parametrize("status", [502, 503, 504])
def test_unavailable_is_not_overload(status):
    error = failure({"message": "Service unavailable"}, status)
    assert failures.planner_failure_code(error) == "provider_server_error"
    overloaded = failure({"error": {"code": "server_is_overloaded"}}, status)
    assert failures.planner_failure_code(overloaded) == "provider_capacity"


@pytest.mark.parametrize("headers", [{"x-should-retry": "false"}, {"x-no-more-retry": "true"},
                                     {"x-retry-metadata": "NO_MORE_RETRY"}, {"Retry-After": "30"}])
def test_retry_cannot_override_explicit_stop_or_retry_too_early(headers):
    plan, calls, waits = execute(failure({"message": "Not ready"}, headers=headers))
    assert calls == 1 and not waits
    assert plan["plannerFailure"]["retryDecision"] == "NO_MORE_RETRY"
    if "Retry-After" in headers:
        assert plan["hardError"]["detail"]["retryAfter"] == "30"


def test_temporary_unavailable_keeps_one_outer_budget_and_retry_after():
    plan, calls, waits = execute(failure({"code": "temporarily_unavailable", "message": "Service unavailable"},
                                          headers={"Retry-After": "1.25"}))
    assert calls == 6 and waits == [1.25] * 5
    assert plan["plannerFailure"]["retryAttempts"] == 5


@pytest.mark.parametrize("field,code", [
    ("code", "insufficient_quota"), ("type", "insufficient_quota"),
    ("code", "billing_limit_reached"), ("code", "project_spend_limit_exceeded"),
    ("code", "credit_balance_exhausted"),
])
def test_credit_failure_is_not_a_short_term_rate_limit(field, code):
    plan, calls, waits = execute(failure({"error": {field: code, "message": "Credits unavailable."}}, 429))
    assert calls == 1 and not waits
    assert plan["hardError"]["code"] == "provider_credit"
    assert plan["hardError"]["detail"]["providerMessage"] == "Credits unavailable."
    assert not plan["plannerFailure"]["retryable"]


def test_short_limit_still_retries_without_inference_from_message():
    _, calls, waits = execute(failure({"code": "rate_limit_exceeded", "message": "quota for this minute"}, 429))
    assert calls == 6 and len(waits) == 5


@pytest.mark.parametrize("location", ["error", "response", "event"])
def test_failed_stream_preserves_nested_case_insensitive_retry_directive(location):
    from responses_native_protocol import stream_failure

    error = {"code": "rate_limited", "message": "Wait for more traffic capacity"}
    response = {"status": "failed", "error": error}
    event = {"type": "response.failed", "response": response}
    {"event": event, "response": response, "error": error}[location]["headers"] = {"Retry-After": "14"}
    exc = stream_failure(event, "Custom")
    exc.stream_started = False
    plan, calls, waits = execute(exc)
    assert calls == 1 and not waits
    assert plan["hardError"]["detail"]["retryAfter"] == "14"


@pytest.mark.parametrize("code", ["UNAVAILABLE", "UNAUTHENTICATED"])
def test_structured_api_error_details_survive_an_http_success(code):
    exc = RuntimeError("SDK exception wrapper")
    exc.response = httpx.Response(200, json={})
    exc.details = {"error": {"code": 503, "status": code, "message": "Backend refused the request."}}
    detail = failures.planner_provider_error_details(exc)
    from backend.providers.errors import upstream_detail
    assert upstream_detail(detail) == {"statusCode": 200, "providerCode": code,
                                      "providerMessage": "Backend refused the request."}


@pytest.mark.parametrize("wrap", [True, False])
def test_failed_response_without_type_cannot_be_overwritten_by_later_success(wrap):
    error = {"code": "queue_stopped", "message": "Unavailable until restarted."}
    event = {"response": {"status": "failed", "error": error}} if wrap else {"error": error}
    adapter = OpenAIResponsesAdapter(api_key="offline", base_url="https://example.invalid")
    with pytest.raises(RuntimeError) as failure_info:
        adapter._consume_stream(iter([
            {"type": "response.output_text.delta", "delta": "partial"}, event,
            {"type": "response.completed", "response": {"status": "completed", "output": []}},
        ]), lambda _: None, planner_mode=True)
    assert failure_info.value.stream_error_message == error["message"]
    assert failure_info.value.stream_started


@pytest.mark.parametrize("event", [
    {"type": "error", "code": "search_failed", "message": "No worker accepted the request"},
    {"type": "response.failed", "response": {"status_code": 502,
      "error": {"code": "index_failed", "message": "No worker accepted the request"}}},
])
def test_response_stream_errors_keep_provider_fields_and_never_invent_http(event):
    adapter = OpenAIResponsesAdapter(api_key="offline", base_url="https://example.invalid")
    with pytest.raises(RuntimeError) as caught:
        adapter._consume_stream(iter([{"type": "response.reasoning.delta", "delta": "partial"}, event]),
                                lambda _: None, planner_mode=True)
    plan, calls, _ = execute(caught.value)
    assert calls == 1 and caught.value.stream_started
    detail = plan["businessStatus"]["detail"]
    assert detail["providerCode"] == (event.get("code") or "index_failed")
    assert detail["providerMessage"] == "No worker accepted the request"
    assert "statusCode" not in detail
    if "response" in event:
        assert detail["streamStatusCode"] == 502


@pytest.mark.parametrize("output", [
    {"type": "response.function_call_arguments.delta", "output_index": 0, "delta": '{"key":'},
    {"type": "response.output_item.added", "output_index": 0, "item": {"type": "function_call"}},
    {"type": "response.output_text.delta", "delta": "Partial response"},
])
def test_native_partial_output_without_listener_cannot_trigger_replay(output):
    events = [output, {"type": "error", "code": "capacity", "message": "Upstream queue is full"}]
    adapter = OpenAIResponsesAdapter(api_key="offline", base_url="https://example.invalid",
        client_factory=lambda **_: SimpleNamespace(responses=SimpleNamespace(create=lambda **_: iter(events)), close=lambda: None))
    with pytest.raises(RuntimeError) as caught:
        adapter.send_native_request(model="fixture", messages=[], tools=[])
    plan, calls, waits = execute(caught.value)
    assert calls == 1 and waits == []
    assert plan["hardError"]["detail"]["providerMessage"] == "Upstream queue is full"
    assert "statusCode" not in plan["hardError"]["detail"]


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
def test_success_http_with_application_error_retains_upstream_message(protocol, monkeypatch):
    from tests.test_deepseek_native_runtime import _settings
    from vrchat_blendshape_agent import request_llm_plan_with_metadata

    def reply(_transport, _request):
        return httpx.Response(200, json={"error": {"code": "feature_unavailable", "message": "Indexer offline"}})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", reply)
    with pytest.raises(RuntimeError) as caught:
        request_llm_plan_with_metadata(_settings(provider="custom", api_type=protocol), "check")
    plan, calls, waits = execute(caught.value)
    assert calls == 1 and not waits
    assert plan["businessStatus"]["detail"]["providerMessage"] == "Indexer offline"
    assert plan["businessStatus"]["detail"]["providerCode"] == "feature_unavailable"
    assert "statusCode" not in plan["businessStatus"]["detail"]


def test_old_private_history_projects_body_without_modifying_stored_record():
    error = {"type": "ApiError", "statusCode": 503, "message": "private SDK string",
             "body": {"code": "task_paused", "message": "Start the worker.", "headers": {"authorization": "private"}}}
    response = {"plan": {"hardError": {"code": "provider_capacity", "message": "old diagnosis"},
                         "plannerFailure": {"code": "provider_capacity", "providerError": error}}}
    shown = _desktop_turn(response)
    assert shown["plan"]["hardError"]["detail"]["providerMessage"] == "Start the worker."
    assert "private" not in str(shown)
    assert response["plan"]["plannerFailure"]["providerError"]["body"]["headers"]["authorization"] == "private"
    assert "detail" not in response["plan"]["hardError"]
