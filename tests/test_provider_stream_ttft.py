import json
from types import SimpleNamespace

import pytest

import provider_request_metrics
from backend.diagnostics.request_details import RequestDetails
from context_compaction import _build_prompt
from provider_request_ledger import ProviderRequestLedger, ledger_scope
from provider_request_metrics import payload_metrics


class _Clock:
    def __init__(self):
        self.value = 50.0

    def __call__(self):
        return self.value

    def advance_ms(self, value):
        self.value += value / 1000


def _record_metric(details, callbacks):
    def record(event):
        callbacks.append(event)
        details.metric(event)
    return record


def _terminal_row(ledger, event):
    row = next(row for row in ledger.read_rows() if row["requestPhase"] == "terminal")
    assert {key: row.get(key) for key in ("status", "latencyMs", "sendOffsetMs", "ttftMs")} == {
        key: event.get(key) for key in ("status", "latencyMs", "sendOffsetMs", "ttftMs")
    }
    return row


def _deliver(details, protocol, kind):
    if protocol == "responses":
        event_types = {
            "empty": ("response.output_text.delta", ""),
            "reasoning": ("response.reasoning_text.delta", "analysis"),
            "tool_name": ("response.output_item.added", None),
            "tool": ("response.function_call_arguments.delta", '{"x":1}'),
            "text": ("response.output_text.delta", "answer"),
        }
        event_type, delta = event_types[kind]
        item = {"type": "function_call", "name": "fixture_tool", "arguments": ""} if kind == "tool_name" else None
        details.event({"type": event_type, "delta": delta, "item": item, "output_index": 0})
    elif protocol == "chat_completions":
        fields = {
            "empty": {"content": ""},
            "reasoning": {"reasoning_content": "analysis"},
            "tool_name": {"tool_calls": [{"index": 0, "function": {"name": "fixture_tool", "arguments": ""}}]},
            "tool": {"tool_calls": [{"index": 0, "function": {"arguments": '{"x":1}'}}]},
            "text": {"content": "answer"},
        }
        details.chat_parts({"choices": [{"index": 0, "delta": fields[kind]}]})
    elif protocol == "messages":
        deltas = {
            "empty": {"type": "text_delta", "text": ""},
            "reasoning": {"type": "thinking_delta", "thinking": "analysis"},
            "tool_name": None,
            "tool": {"type": "input_json_delta", "partial_json": '{"x":1}'},
            "text": {"type": "text_delta", "text": "answer"},
        }
        if kind == "tool_name":
            details.thinking_block(0, {"type": "tool_use", "name": "fixture_tool", "input": {}})
        else:
            details.thinking_delta(0, deltas[kind])
    else:
        parts = {
            "empty": {"text": "", "thought": False},
            "reasoning": {"text": "analysis", "thought": True},
            "tool_name": {"function_call": {"name": "fixture_tool", "args": {}}},
            "tool": {"function_call": {"name": "fixture_tool", "args": {"x": 1}}},
            "text": {"text": "answer", "thought": False},
        }
        details.google(SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(parts=[parts[kind]]))]), True)


def _replay(tmp_path, monkeypatch, protocol, first_signal, *, failure=False):
    clock = _Clock()
    callbacks = []
    ledger = ProviderRequestLedger(tmp_path / f"{protocol}-{first_signal}.jsonl")
    details = RequestDetails({}, ledger)

    with monkeypatch.context() as patch:
        patch.setattr(provider_request_metrics.time, "monotonic", clock)
        with ledger_scope(ledger, {"runtimePhase": "native"}):
            with details.bind(_record_metric(details, callbacks)):
                details.start(protocol, {"model": "fixture", "input": []})
                clock.advance_ms(10)
                details.http_send()
                for kind, delay in (("empty", 40), ("reasoning", 50), ("tool_name", 25)):
                    clock.advance_ms(delay)
                    _deliver(details, protocol, kind)
                clock.advance_ms(150)
                _deliver(details, protocol, first_signal)
                clock.advance_ms(200)
                _deliver(details, protocol, "text" if first_signal == "tool" else "tool")
                details.finish(None, "stream failed" if failure else "")
    terminal = [event for event in callbacks if event.get("requestPhase") == "terminal"][-1]
    return terminal, _terminal_row(ledger, terminal)


@pytest.mark.parametrize("protocol", ["responses", "chat_completions", "messages", "generate_content"])
@pytest.mark.parametrize("first_signal", ["text", "tool"])
def test_stream_ttft_starts_at_http_send_and_ignores_empty_reasoning_and_tool_names(
    tmp_path, monkeypatch, protocol, first_signal,
):
    terminal, stored = _replay(tmp_path, monkeypatch, protocol, first_signal)

    assert terminal["sendOffsetMs"] == 10
    assert terminal["ttftMs"] == 265
    assert terminal["latencyMs"] == 475
    assert stored["ttftMs"] == 265


def test_stream_ttft_is_kept_when_the_stream_fails_after_first_output(tmp_path, monkeypatch):
    terminal, stored = _replay(tmp_path, monkeypatch, "responses", "text", failure=True)

    assert terminal["status"] == "failed"
    assert terminal["ttftMs"] == 265
    assert stored["ttftMs"] == 265


def test_stream_ttft_is_none_without_substantive_delta_and_for_non_stream_terminal(tmp_path, monkeypatch):
    clock = _Clock()
    callbacks = []
    ledger = ProviderRequestLedger(tmp_path / "no-output.jsonl")
    details = RequestDetails({}, ledger)

    with monkeypatch.context() as patch:
        patch.setattr(provider_request_metrics.time, "monotonic", clock)
        with ledger_scope(ledger, {"runtimePhase": "native"}):
            with details.bind(_record_metric(details, callbacks)):
                details.start("responses", {"model": "fixture", "input": []})
                clock.advance_ms(10)
                details.http_send()
                _deliver(details, "responses", "empty")
                _deliver(details, "responses", "reasoning")
                _deliver(details, "responses", "tool_name")
                details.finish(None)
    terminal = [event for event in callbacks if event.get("requestPhase") == "terminal"][-1]
    assert terminal["ttftMs"] is None
    assert _terminal_row(ledger, terminal)["ttftMs"] is None

    callbacks.clear()
    ledger = ProviderRequestLedger(tmp_path / "non-stream.jsonl")
    details = RequestDetails({}, ledger)

    with monkeypatch.context() as patch:
        patch.setattr(provider_request_metrics.time, "monotonic", clock)
        with ledger_scope(ledger, {"runtimePhase": "native"}):
            with details.bind(_record_metric(details, callbacks)):
                details.start("chat_completions", {"model": "fixture", "input": []})
                clock.advance_ms(10)
                details.http_send()
                details.chat_response({"choices": [{"index": 0, "message": {"content": "completed response"}}]})
                details.finish(None)
    terminal = [event for event in callbacks if event.get("requestPhase") == "terminal"][-1]
    assert terminal["ttftMs"] is None
    assert terminal["sendOffsetMs"] == 10
    assert _terminal_row(ledger, terminal)["ttftMs"] is None


def test_current_native_narrative_prompt_sections_are_measured_without_text(tmp_path):
    secret = "private-user-source-marker"
    prompt = _build_prompt(
        [{"role": "user", "text": secret, "messageId": "message-fixture", "source": "chat", "recordIndex": 4}],
        language="zh", trigger="auto", phase="mid_turn", target_tokens=1000, native_narrative=True,
        task_inputs=[{"messageId": "message-fixture", "text": secret}],
        prior_handoff="fixture prior handoff", turn_state={"turnStatus": "active"},
        todo_source=[{"id": "todo-fixture", "status": "open"}], todo_total=1,
        pending_writes=[{"receiptId": "receipt-fixture", "status": "pending"}],
        memory_evidence=[{"kind": "fixture"}],
    )
    metrics = payload_metrics({"model": "fixture", "input": [{"role": "user", "content": prompt}]})
    sections = metrics["compactionInputSections"]
    ordered = sorted(sections.items(), key=lambda row: row[1]["offset"])

    assert [name for name, _ in ordered] == [
        "header", "userSources", "taskInputs", "priorHandoff", "pendingWrites", "turnState", "todo", "entries", "memoryEvidence",
    ]
    assert sum(section["chars"] for _, section in ordered) == len(prompt)
    assert sum(section["bytes"] for _, section in ordered) == len(prompt.encode("utf-8"))
    assert secret not in json.dumps(metrics, ensure_ascii=False)
