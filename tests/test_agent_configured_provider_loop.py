"""Configured Provider -> real protocol -> bounded Agent loop integration proof."""

from backend.host.settings import configure_paths
import json
from contextlib import contextmanager
from dataclasses import replace

import pytest
from backend.providers.gateway import Gateway
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import RLock, Thread
from typing import Iterator
from unittest.mock import patch

from backend.host import composition
from agent_task_loop import canonical_action_id
from backend.providers.configuration_service import ProviderConfigurationPersistencePorts, ProviderConfigurationService


def _configured_service(path, base_url: str, api_type: str = "chat_completions") -> ProviderConfigurationService:
    path.write_text(
        json.dumps({
            "api": {
                "provider": "custom",
                "api_key": "fixture-loop-key",
                "base_url": base_url,
                "model": "loop-model",
                "api_type": api_type,
            }
        }),
        encoding="utf-8",
    )
    settings = type("FixtureSettings", (), {
        "llm_provider": "custom",
        "llm_api_key": "fallback-unused",
        "llm_model": "fallback-unused-model",
        "gemini_thinking_level": "",
    })()
    persistence = ProviderConfigurationPersistencePorts(
        config_path=path,
        load_runtime_settings=lambda: settings,
        atomic_write_json=lambda target, payload: target.write_text(json.dumps(payload), encoding="utf-8"),
        path_is_reparse_or_link=lambda _path: False,
    )
    return ProviderConfigurationService(
        persistence,
        composition.PROVIDER_CONFIGURATION._policy,
        RLock(),
    )


@contextmanager
def _isolated_gateway(tmp_path) -> Iterator[object]:
    gateway = composition.AGENT_GATEWAY
    old_paths = (gateway.external_config.path, gateway.audit_dir)
    was_accepting = bool(getattr(composition._RUNTIME_PLANNER_MODEL.workers, "_accepting", False))
    continuations_running = gateway.turns._runtime_continuation_accepting
    configure_paths(gateway, tmp_path / "gateway-config.json", tmp_path / "gateway-audit")
    if not continuations_running:
        gateway.continuations.start_runtime_continuations()
    if not was_accepting:
        composition._RUNTIME_PLANNER_MODEL.workers.start()
    try:
        yield gateway
    finally:
        if not continuations_running:
            gateway.continuations.shutdown_runtime_continuations()
        if not was_accepting:
            composition._RUNTIME_PLANNER_MODEL.workers.shutdown(timeout_seconds=1.0)
        configure_paths(gateway, *old_paths)


@contextmanager
def _planner_loopback(
    responses: list[dict[str, object]],
    records: list[dict[str, object]],
    *,
    native: bool = False,
) -> Iterator[str]:
    def native_call(response: dict[str, object]) -> tuple[str, dict[str, object]]:
        action = str(response.get("action") or "reply")
        if action == "reply":
            return "vrcforge_runtime_action", response
        if action == "enter_execution":
            return "vrcforge_runtime_action", response
        if action == "write":
            name = str(response.get("write_tool") or "")
            arguments = response.get("write_params") or {}
        else:
            name = str(response.get("skill_tool") or "")
            arguments = response.get("skill_params") or {}
        arguments = arguments if isinstance(arguments, dict) else {}
        if name in {"load_internal_tool_block", "unload_internal_tool_block"}:
            return name, arguments
        return "call_tool", {"tool": name, "arguments": arguments}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, _format: str, *_args: object) -> None:
            return

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            records.append(
                {
                    "path": self.path,
                    "authorization": self.headers.get("Authorization", ""),
                    "gateway_team": self.headers.get("X-Team", ""),
                    "body": json.loads(raw.decode("utf-8")),
                }
            )
            if self.path != "/v1/chat/completions" or len(records) > len(responses):
                self.send_response(404)
                self.end_headers()
                return
            payload = responses[len(records) - 1]
            if native and isinstance(payload.get("assistant_text"), str):
                events = [{"choices": [{"index": 0, "delta": {"content": payload["assistant_text"]}, "finish_reason": "stop"}]}]
            elif native:
                function_name, arguments = native_call(payload)
                if function_name == "vrcforge_runtime_action":
                    arguments = {key: payload[key] for key in (
                        "action", "reply", "summary", "shell_command", "shell_params",
                        "completion_claim", "correction_for_action_id",
                    ) if key in payload}
                encoded = json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))
                midpoint = max(1, len(encoded) // 2)
                events = [
                    {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": f"call-{len(records)}", "type": "function", "function": {"name": function_name, "arguments": encoded[:midpoint]}}]}, "finish_reason": None}]},
                    {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": encoded[midpoint:]}}]}, "finish_reason": "tool_calls"}]},
                    {"choices": [], "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}},
                ]
            else:
                encoded = json.dumps(payload, ensure_ascii=False)
                midpoint = max(1, len(encoded) // 2)
                events = [
                    {"choices": [{"index": 0, "delta": {"content": encoded[:midpoint]}, "finish_reason": None}]},
                    {"choices": [{"index": 0, "delta": {"content": encoded[midpoint:]}, "finish_reason": "stop"}]},
                    {"choices": [], "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}},
                ]
            if payload.get("visible_parts"):
                events[:0] = [{"choices": [{"index": 0, "delta": part}]} for part in payload["visible_parts"]]
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            for event in events:
                self.wfile.write(("data: " + json.dumps(event) + "\n\n").encode("utf-8"))
                self.wfile.flush()
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, name="configured-planner-loopback", daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1"
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


@contextmanager
def _provider_protocol_loopback(api_type: str, responses: list[dict[str, object]], records: list[dict[str, object]]) -> Iterator[str]:
    """Serve the native wire format consumed by one real provider SDK."""
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, _format: str, *_args: object) -> None:
            return

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            records.append({
                "path": self.path,
                "authorization": self.headers.get("Authorization", ""),
                "gateway_team": self.headers.get("X-Team", ""),
                "x_api_key": self.headers.get("x-api-key", ""),
                "anthropic_version": self.headers.get("anthropic-version", ""),
                "x_goog_api_key": self.headers.get("x-goog-api-key", ""),
                "body": json.loads(raw.decode("utf-8")),
            })
            if len(records) > len(responses):
                self.send_response(404)
                self.end_headers()
                return
            planner_result = responses[len(records) - 1]
            value = json.dumps(planner_result, ensure_ascii=False)
            action = str(planner_result.get("action") or "reply")
            if action == "reply":
                function_name = "vrcforge_runtime_action"
                arguments = {key: planner_result[key] for key in (
                    "action", "reply", "summary", "completion_claim",
                ) if key in planner_result}
            elif action == "load":
                function_name = "load_internal_tool_block"
                arguments = planner_result["arguments"]
            else:
                function_name = "call_tool"
                arguments = {"tool": planner_result.get("skill_tool"), "arguments": planner_result.get("skill_params") or {}}
            arguments_json = json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))
            midpoint = max(1, len(arguments_json) // 2)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            if api_type == "responses":
                events = [
                    {"type": "response.output_item.added", "output_index": 0, "item": {"type": "function_call", "call_id": f"call-{len(records)}", "name": function_name, "arguments": ""}},
                    {"type": "response.function_call_arguments.delta", "output_index": 0, "delta": arguments_json[:midpoint]},
                    {"type": "response.function_call_arguments.delta", "output_index": 0, "delta": arguments_json[midpoint:]},
                    {"type": "response.output_item.done", "output_index": 0, "item": {"type": "function_call", "call_id": f"call-{len(records)}", "name": function_name, "arguments": arguments_json}},
                    {"type": "response.completed", "response": {"status": "completed", "output": [{"type": "function_call", "call_id": f"call-{len(records)}", "name": function_name, "arguments": arguments_json}], "usage": {"input_tokens": 11, "output_tokens": 7, "total_tokens": 18}}},
                ]
                for event in events:
                    self.wfile.write(("event: " + event["type"] + "\ndata: " + json.dumps(event) + "\n\n").encode())
            elif api_type == "messages":
                events = [
                    ("message_start", {"type": "message_start", "message": {"id": "msg_fixture", "type": "message", "role": "assistant", "content": [], "model": "loop-model", "usage": {"input_tokens": 11, "output_tokens": 0}}}),
                    ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": f"call-{len(records)}", "name": function_name, "input": {}}}),
                    ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": arguments_json[:midpoint]}}),
                    ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": arguments_json[midpoint:]}}),
                    ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                    ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 7}}),
                    ("message_stop", {"type": "message_stop"}),
                ]
                for event, data in events:
                    self.wfile.write(("event: " + event + "\ndata: " + json.dumps(data) + "\n\n").encode())
            else:
                # google-genai's streaming REST endpoint emits one SSE candidate per chunk.
                data = {"candidates": [{"content": {"parts": [{"functionCall": {"name": function_name, "args": arguments}}], "role": "model"}, "finishReason": "STOP"}], "usageMetadata": {"promptTokenCount": 11, "candidatesTokenCount": 7, "totalTokenCount": 18}}
                self.wfile.write(("data: " + json.dumps(data) + "\n\n").encode())
            self.wfile.flush()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, name=f"configured-{api_type}-loopback", daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1"
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def test_persisted_provider_shape_drives_real_multiturn_loop_to_finish(tmp_path) -> None:
    usage_snapshots = []
    records: list[dict[str, object]] = []
    responses = [
        {"action": "skill", "skill_tool": "read_text_file", "skill_params": {"path": "ProjectSettings/ProjectVersion.txt"}, "continueLoop": True},
        {"action": "skill", "skill_tool": "read_text_file", "skill_params": {"path": "Packages/manifest.json"}, "continueLoop": True},
        {
            "action": "reply",
            "reply": "The configured planner completed both inspections.",
            "continueLoop": False,
            "completion_claim": {
                "satisfied": True,
                "evidence_action_ids": [
                    canonical_action_id("skill", "vrcforge_read_text_file", {"path": "ProjectSettings/ProjectVersion.txt"}),
                    canonical_action_id("skill", "vrcforge_read_text_file", {"path": "Packages/manifest.json"}),
                ],
            },
        },
    ]
    responses[0]["visible_parts"] = [
        {"reasoning": "checking"}, {"reasoning": " "}, {"reasoning": "files"},
        {"reasoning_details": [{"type":"reasoning.encrypted", "index":0, "data":"private-cipher"}]},
    ]
    with _planner_loopback(responses, records, native=True) as base_url:
        config_path = tmp_path / "provider-config.json"
        configured_service = _configured_service(config_path, base_url + "/chat/completions")

        def execute_skill(_owner, tool, _params, agent_name=None, owner_id="", *, restored_absent_paths=(), read_scope=None):
            return {
                "ok": True,
                "tool": tool,
                "status": "executed",
                "result": {"ok": True, "marker": tool},
                "outcome": {
                    "status": "ok",
                    "summary": tool + " completed",
                    "verification": {"state": "not_required", "checks": []},
                },
            }

        with _isolated_gateway(tmp_path) as gateway:
            with patch.object(composition._RUNTIME_PLANNER_TURN, "configuration", configured_service), patch.object(
                gateway.turns, "_runtime_status_changed", side_effect=lambda event: usage_snapshots.append(event)
            ), patch.object(
                type(gateway.runtime_skills), "execute", autospec=True, side_effect=execute_skill
            ):
                with patch.object(composition.EVENT_BUS, "broadcast_from_sync") as bus:
                    result = gateway.turns.run_turn(
                        {
                            "message": "Inspect the configured runtime and finish when both checks are complete.",
                            "provider": "custom",
                            "model": "loop-model",
                            "chat_id": "loop-chat",
                            "session_id": "configured-provider-loop-session",
                            "client_turn_id": "configured-provider-loop-turn",
                            "maxAgenticTurns": 4,
                        }
                    )

    assert result["plan"]["nextStep"] == "done", {
        "plan": {key: result["plan"].get(key) for key in ("nextStep", "plannerFailure", "reply", "summary", "skillTool", "skillParams")},
        "records": records,
        "steps": result.get("steps"),
    }
    deltas = [call.args[1] for call in bus.call_args_list if call.args[0] == "agentRuntimeDelta"]
    parts = [d["reasoningDelta"] for d in deltas if "reasoningDelta" in d]
    assert "".join(p.get("delta", "") for p in parts) == "checking files"
    assert "private-cipher" not in json.dumps(deltas)
    persisted, = [e for e in result["timeline"] if e["kind"] == "reasoning"]
    assert persisted["payload"]["summary"] == "checking files"
    assistant = next(m for m in records[1]["body"]["messages"] if m["role"] == "assistant")
    assert assistant["reasoning"] == "checking files"
    assert assistant["reasoning_details"][0]["data"] == "private-cipher"
    assert result["plan"]["reply"] == "The configured planner completed both inspections."
    assert [step["tool"] for step in result["steps"]] == [
        "vrcforge_read_text_file",
        "vrcforge_read_text_file",
    ]
    assert all(step["status"] == "executed" for step in result["steps"])
    assert len(records) == 3
    assert all(record["path"] == "/v1/chat/completions" for record in records)
    assert all(record["authorization"] == "Bearer fixture-loop-key" for record in records)
    assert all(record["body"]["model"] == "loop-model" for record in records)
    tools = records[0]["body"]["tools"]
    assert {tool["function"]["name"] for tool in tools} == {
        "call_tool", "call_batch", "load_internal_tool_block", "unload_internal_tool_block",
        "vrcforge_runtime_action",
    }
    assert all(record["body"]["tools"] == tools for record in records)
    assert "vrcforge_read_text_file completed" in json.dumps(records[1]["body"]["messages"])
    assert "vrcforge_read_text_file completed" in json.dumps(records[2]["body"]["messages"])
    assert result["contextUsage"]["cumulativeInputTokens"] == 33
    assert result["contextUsage"]["cumulativeOutputTokens"] == 21
    assert result["contextUsage"]["cumulativeTotalTokens"] == 54
    snapshots = [event["contextUsage"] for event in usage_snapshots if "contextUsage" in event]
    assert [snapshot.get("lastInputTokens") for snapshot in snapshots] == [None, 11, 11, 11]
    assert [snapshot.get("cumulativeInputTokens") for snapshot in snapshots[1:]] == [11, 22, 33]
    assert [snapshot["snapshotSequence"] for snapshot in snapshots] == [1, 2, 3, 4]
    assert snapshots[0]["workBudgetTokens"] > 0 and "contextLimit" not in snapshots[0]
    assert "fixture-loop-key" not in json.dumps(usage_snapshots)
    assert "fixture-loop-key" not in json.dumps(result)


@pytest.mark.parametrize("anonymous", [False, True])
def test_custom_auto_chat_negotiates_on_saved_endpoint_without_catalog(tmp_path, monkeypatch, anonymous):
    records = []
    # This gateway serves only Chat Completions. The first POST gets a 404.
    with _planner_loopback([{}, {"assistant_text": "Connected."}], records, native=True) as url:
        owner = _configured_service(tmp_path / "provider-config.json", url + "/chat/completions", "auto")
        config = owner.current_api_config()
        if anonymous:
            config = replace(config, api_key="", gateway=Gateway("none", (("x-team", "fixture-team"),)))
        owner.save_api_config(config)
        owner.reload_from_disk()
        with _isolated_gateway(tmp_path) as gateway:
            monkeypatch.setattr(composition._RUNTIME_PLANNER_TURN, "configuration", owner)
            result = gateway.turns.run_turn({
                "message": "Confirm the connection.", "session_id": "custom-auto",
                "client_turn_id": "custom-auto-turn", "maxAgenticTurns": 2,
            })
    assert [record["path"] for record in records] == ["/v1/responses", "/v1/chat/completions"]
    assert all(record["body"]["model"] == "loop-model" for record in records)
    assert all(record["authorization"] == ("" if anonymous else "Bearer fixture-loop-key") for record in records)
    assert all(record["gateway_team"] == ("fixture-team" if anonymous else "") for record in records)
    assert "fixture-team" not in json.dumps(result)
    assert result["plan"]["nextStep"] == "done"
    assert result["plan"]["reply"] == "Connected."


def test_real_provider_protocol_failure_cannot_finish_as_success(tmp_path) -> None:
    records: list[dict[str, object]] = []
    with _planner_loopback([], records) as base_url:
        configured_service = _configured_service(tmp_path / "provider-config.json", base_url)

        with _isolated_gateway(tmp_path) as gateway:
            with patch.object(composition._RUNTIME_PLANNER_TURN, "configuration", configured_service):
                result = gateway.turns.run_turn(
                    {
                        "message": "Use the configured provider.",
                        "provider": "custom",
                        "model": "loop-model",
                        "session_id": "configured-provider-failure-session",
                        "client_turn_id": "configured-provider-failure-turn",
                        "maxAgenticTurns": 1,
                    }
                )

    assert result["plan"]["nextStep"] != "done"
    assert result["plan"]["nextStep"] in {"provider_failed", "tool_failed", "planner_failed"}


def _run_non_chat_protocol_loop(tmp_path, api_type: str, protocol_name: str, *, anonymous=False) -> tuple[dict[str, object], list[dict[str, object]]]:
    records: list[dict[str, object]] = []
    # Native callers must select a tool in the initial resident file block.
    responses = [
        {"action": "skill", "skill_tool": "read_text_file", "skill_params": {"path": "ProjectSettings/ProjectVersion.txt"}, "continueLoop": True},
        {"action": "reply", "reply": f"{protocol_name} loop finished.", "continueLoop": False, "completion_claim": {"satisfied": True, "evidence_action_ids": [canonical_action_id("skill", "vrcforge_read_text_file", {"path": "ProjectSettings/ProjectVersion.txt"})]}},
    ]
    with _provider_protocol_loopback(api_type, responses, records) as base_url:
        operation = {"responses": "/responses", "messages": "/messages",
                     "generate_content": "/models/pasted:generateContent"}[api_type]
        configured_service = _configured_service(tmp_path / f"{api_type}-provider-config.json", base_url + operation, api_type)
        if anonymous:
            configured_service.save_api_config(replace(configured_service.current_api_config(), api_key="",
                                                       gateway=Gateway("none", (("x-team", "fixture-team"),))))
            configured_service.reload_from_disk()

        def execute_skill(_owner, tool, _params, agent_name=None, owner_id="", *, restored_absent_paths=(), read_scope=None):
            return {"ok": True, "tool": tool, "status": "executed", "result": {"ok": True, "marker": tool}, "outcome": {"status": "ok", "summary": tool + " completed", "verification": {"state": "not_required", "checks": []}}}

        with _isolated_gateway(tmp_path) as gateway:
            with patch.object(composition._RUNTIME_PLANNER_TURN, "configuration", configured_service), patch.object(type(gateway.runtime_skills), "execute", autospec=True, side_effect=execute_skill):
                result = gateway.turns.run_turn({"message": f"Run the {protocol_name} configured provider loop.", "provider": "custom", "model": "loop-model", "session_id": f"{api_type}-session", "client_turn_id": f"{api_type}-turn", "maxAgenticTurns": 3})
    return result, records


def test_responses_protocol_loopback_supports_multiturn_finish(tmp_path) -> None:
    result, records = _run_non_chat_protocol_loop(tmp_path, "responses", "Responses")
    assert result["plan"]["nextStep"] == "done"
    assert result["plan"]["reply"] == "Responses loop finished."
    assert len(result["steps"]) == 1
    assert all(step["status"] == "executed" for step in result["steps"])
    assert len(records) == 2
    assert all(record["path"] == "/v1/responses" for record in records)
    assert all(record["authorization"] == "Bearer fixture-loop-key" for record in records)
    assert all(record["body"]["model"] == "loop-model" for record in records)
    assert "vrcforge_read_text_file completed" in json.dumps(records[1]["body"])
    assert result["contextUsage"]["cumulativeInputTokens"] == 22
    assert result["contextUsage"]["cumulativeOutputTokens"] == 14
    assert result["contextUsage"]["cumulativeTotalTokens"] == 36
    assert "fixture-loop-key" not in json.dumps(result)


def test_anthropic_messages_protocol_loopback_supports_multiturn_finish(tmp_path) -> None:
    result, records = _run_non_chat_protocol_loop(tmp_path, "messages", "Anthropic")
    assert result["plan"]["nextStep"] == "done"
    assert result["plan"]["reply"] == "Anthropic loop finished."
    assert len(result["steps"]) == 1
    assert all(step["status"] == "executed" for step in result["steps"])
    assert len(records) == 2
    assert all(record["path"].split("?", 1)[0] == "/v1/messages" for record in records), records
    assert all(record["authorization"] == "" for record in records)
    assert all(record["x_api_key"] == "fixture-loop-key" for record in records)
    assert all(record["anthropic_version"] for record in records)
    assert all(record["body"]["model"] == "loop-model" for record in records)
    assert "vrcforge_read_text_file completed" in json.dumps(records[1]["body"])
    assert result["contextUsage"]["cumulativeInputTokens"] == 22
    assert result["contextUsage"]["cumulativeOutputTokens"] == 14
    assert result["contextUsage"]["cumulativeTotalTokens"] == 36
    assert "fixture-loop-key" not in json.dumps(result)


def test_gemini_generate_content_protocol_loopback_supports_multiturn_finish(tmp_path) -> None:
    result, records = _run_non_chat_protocol_loop(tmp_path, "generate_content", "Gemini")
    assert result["plan"]["nextStep"] == "done"
    assert result["plan"]["reply"] == "Gemini loop finished."
    assert len(result["steps"]) == 1
    assert all(step["status"] == "executed" for step in result["steps"])
    assert len(records) == 2
    assert all(record["path"].split("?", 1)[0] == "/v1/models/loop-model:streamGenerateContent" for record in records)
    assert all(record["x_goog_api_key"] == "fixture-loop-key" or "key=fixture-loop-key" in record["path"] for record in records)
    assert all(record["body"]["contents"] for record in records)
    assert "vrcforge_read_text_file completed" in json.dumps(records[1]["body"])
    assert result["contextUsage"]["cumulativeInputTokens"] == 22
    assert result["contextUsage"]["cumulativeOutputTokens"] == 14
    assert result["contextUsage"]["cumulativeTotalTokens"] == 36
    assert "fixture-loop-key" not in json.dumps(result)


@pytest.mark.parametrize("protocol", ["responses", "messages", "generate_content"])
def test_custom_anonymous_native_loop_keeps_only_explicit_headers(tmp_path, protocol):
    result, records = _run_non_chat_protocol_loop(tmp_path, protocol, "Gateway", anonymous=True)
    assert result["plan"]["reply"] == "Gateway loop finished."
    assert len(records) == 2
    for record in records:
        assert record["gateway_team"] == "fixture-team"
        assert not (record["authorization"] or record["x_api_key"] or record["x_goog_api_key"])
        assert "key=" not in record["path"]
    assert "fixture-team" not in json.dumps(result)
