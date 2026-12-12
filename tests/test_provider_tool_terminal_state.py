"""A closed argument block alone does not authorize dispatching a model call."""
from types import SimpleNamespace

import pytest

from vrchat_blendshape_agent import _native_anthropic_response, _native_gemini_response


@pytest.mark.parametrize("tool,field", [("inspect_fixture", "path"), ("read_document", "resource")])
@pytest.mark.parametrize("protocol,finish", [
    ("messages", None), ("messages", "refusal"), ("messages", "tool_use"),
    ("gemini", None), ("gemini", "SAFETY"), ("gemini", "STOP"),
])
def test_native_calls_require_an_eligible_terminal_state(tool, field, protocol, finish):
    provider = "anthropic" if protocol == "messages" else "gemini"
    settings = SimpleNamespace(llm_provider=provider, llm_model="fixture", llm_max_output_tokens=64)
    args = {field: "example"}
    def parse():
        if protocol == "messages":
            return _native_anthropic_response(settings, {
                "stop_reason": finish,
                "content": [{"type": "tool_use", "name": tool, "input": args, "id": "example"}],
            }, source=provider, completed_indices={0})
        return _native_gemini_response(settings, {"candidates": [{
            "finishReason": finish, "content": {"parts": [{"functionCall": {"name": tool, "args": args}}]},
        }]})
    if finish in ("tool_use", "STOP"):
        response = parse()
        assert response.finish_reason == "tool_calls"
        assert response.assistant_message["tool_calls"][0]["function"]["name"] == tool
    else:
        with pytest.raises(RuntimeError if finish else ConnectionError, match=finish or "missing"):
            parse()
