"""Policy rejections slow the presence worker without slowing backend restarts."""

from contextlib import nullcontext
import json
from types import SimpleNamespace

import pytest
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosedError, InvalidStatus
from websockets.frames import Close
from websockets.http11 import Response

from tools import vrcforge_agent_mcp_stdio as bridge_module


class ScriptedStop:
    def __init__(self, *, stop_after, on_wait=None):
        self.waited = []
        self.stopped = False
        self.stop_after = stop_after
        self.on_wait = on_wait

    def wait(self, seconds):
        self.waited.append(seconds)
        if self.on_wait:
            self.on_wait()
        if len(self.waited) >= self.stop_after:
            self.stopped = True
        return self.stopped

    def set(self):
        self.stopped = True

    def is_set(self):
        return self.stopped


class InlineWorker:
    def __init__(self, *, target, **_):
        self.target = target

    def start(self):
        self.target()

    def join(self, *, timeout):
        pass


def run_presence(monkeypatch, config, stop, connect):
    dials = []

    def dial(*args, **kwargs):
        dials.append(args)
        return nullcontext(SimpleNamespace(settimeout=lambda _: None))

    monkeypatch.delenv("VRCFORGE_AGENT_TOKEN", raising=False)
    monkeypatch.setattr(bridge_module, "threading", SimpleNamespace(Event=lambda: stop, Thread=InlineWorker))
    monkeypatch.setattr(bridge_module, "socket", SimpleNamespace(create_connection=dial))
    monkeypatch.setattr(bridge_module, "connect_websocket", connect)
    bridge = bridge_module.VRCForgeBridge(base_url="http://127.0.0.1:8757", config_path=config,
                                         timeout_seconds=2, start_runtime=False)
    with bridge.connected_host():
        pass
    return dials


@pytest.mark.parametrize("refusal", [403, 1008])
def test_mcp_presence_rejections_back_off_and_log_once(tmp_path, monkeypatch, caplog, refusal):
    config = tmp_path / "gateway.json"
    config.write_text('{"enabled":true,"token":"fixture-token"}', encoding="utf-8")
    stop = ScriptedStop(stop_after=5)
    monkeypatch.setattr(bridge_module, "_PRESENCE_SETTINGS_CHECK_SECONDS", 60, raising=False)

    class PolicyClosedConnection:
        def __iter__(self):
            raise ConnectionClosedError(Close(1008, "policy"), None)

    def reject(*args, **kwargs):
        if refusal == 403:
            raise InvalidStatus(Response(403, "Forbidden", Headers()))
        return nullcontext(PolicyClosedConnection())

    assert len(run_presence(monkeypatch, config, stop, reject)) == 5
    assert stop.waited == [5, 15, 30, 60, 60]
    assert caplog.text.count("rejected authorization") == 1
    assert "fixture-token" not in caplog.text


def test_disabled_presence_skips_dial_and_retries_on_config_change(tmp_path, monkeypatch, caplog):
    config = tmp_path / "gateway.json"
    config.write_text('{"enabled":false,"token":"disabled-token"}', encoding="utf-8")
    received = []

    def enable():
        config.write_text(json.dumps({"enabled": True, "token": "replacement-token"}), encoding="utf-8")

    def connect(*args, additional_headers, **kwargs):
        received.append(additional_headers["Authorization"])
        return nullcontext([])

    stop = ScriptedStop(stop_after=2, on_wait=enable)
    assert len(run_presence(monkeypatch, config, stop, connect)) == 1
    assert received == ["Bearer replacement-token"]
    assert stop.waited == [1, 0.5]
    assert caplog.text.count("Gateway is disabled") == 1
    assert "disabled-token" not in caplog.text and "replacement-token" not in caplog.text
