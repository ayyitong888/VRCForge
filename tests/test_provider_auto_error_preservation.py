from __future__ import annotations

import pytest

from provider_protocol_runtime import execute_provider_protocol_negotiation


@pytest.mark.parametrize("body", [
    {"error": {"code": "model_not_found", "type": "invalid_request_error"}},
    {"type": "deployment_not_found"},
    {"error": {"code": "DeploymentNotFound"}},
    {"error": {"type": "not_found_error", "param": "model"}},
    {"code": "resource_not_found"},
])
def test_auto_preserves_explicit_resource_404_instead_of_trying_another_protocol(body):
    error = RuntimeError("Requested object is unavailable.")
    error.status_code = 404
    error.body = body
    attempts = []

    def dispatch(candidate, _stream):
        attempts.append(candidate.api_type)
        if candidate.api_type == "responses":
            raise error
        return "unrelated success"

    with pytest.raises(RuntimeError) as caught:
        execute_provider_protocol_negotiation(
            provider="custom", model="selected-model", requested_api_type="auto", dispatch=dispatch,
        )
    assert caught.value is error
    assert attempts == ["responses"]


def test_auto_can_switch_for_a_missing_route_then_stops_at_the_missing_model():
    route = RuntimeError("No model endpoint at this path.")
    route.status_code = 404
    route.body = {"error": {"code": "route_not_found", "message": "No model endpoint at this path."}}
    missing = RuntimeError("Requested object is unavailable.")
    missing.status_code = 404
    missing.body = {"code": "model_not_found"}
    attempts = []

    def dispatch(candidate, _stream):
        attempts.append(candidate.api_type)
        if candidate.api_type == "responses":
            raise route
        raise missing

    with pytest.raises(RuntimeError) as caught:
        execute_provider_protocol_negotiation(
            provider="custom", model="selected-model", requested_api_type="auto", dispatch=dispatch,
        )
    assert caught.value is missing
    assert attempts == ["responses", "chat_completions"]
