import io
import json
import pytest
import unity_mcp_core_client as core

class ReplayConnection:
    def __init__(self, incoming=b""):
        self.incoming = io.BytesIO(incoming)
        self.sent = []
    def recv(self, size):
        return self.incoming.read(size)
    def sendall(self, value):
        self.sent.append(value)

def test_large_read_inventory_survives_transport_without_dropping_items():
    rows = [{"object_path": "Avatar/" + str(i) + "/" + "x" * 700} for i in range(2000)]
    message = {"schema": core.TRANSPORT_SCHEMA, "message": {"jsonrpc": "2.0", "id": 2, "result": {"items": rows}}}
    wire = json.dumps(message, separators=(",", ":")).encode() + b"\n"
    assert len(wire) > 1024 * 1024
    actual = core.UnityMcpCoreClient._read_line(core._CoreStream(ReplayConnection(wire)))
    assert actual == message
    assert len(actual["message"]["result"]["items"]) == 2000

def test_large_response_budget_does_not_expand_write_request_budget():
    connection = ReplayConnection()
    with pytest.raises(core.UnityMcpCoreError, match="too large"):
        core.UnityMcpCoreClient._write_line(connection, {"value": "x" * (1024 * 1024)})
    assert connection.sent == []

def test_response_budget_still_fails_closed(monkeypatch):
    monkeypatch.setattr(core, "MAX_RESPONSE_FRAME_BYTES", 1024)
    with pytest.raises(core.UnityMcpCoreError, match="invalid|too large"):
        core.UnityMcpCoreClient._read_line(core._CoreStream(ReplayConnection(b"x" * 1026)))

def test_bad_response_preserves_deserialization_failure():
    with pytest.raises(core.UnityMcpCoreError) as caught:
        core.UnityMcpCoreClient._read_line(core._CoreStream(ReplayConnection(b'{"x":"\xff"}\n')))
    assert caught.value.cause_code == "unity_core_deserialization_failed"
    assert isinstance(caught.value.__cause__, UnicodeDecodeError)


def test_prefetched_response_is_retained_and_limited_per_frame(monkeypatch):
    first = b'{"id":1}'
    monkeypatch.setattr(core, "MAX_RESPONSE_FRAME_BYTES", len(first))
    wire = first + b'\n{"id":2}\n'
    connection = ReplayConnection(wire)
    stream = core._CoreStream(connection)
    read = core.UnityMcpCoreClient._read_line
    assert read(stream) == {"id": 1}
    assert connection.incoming.tell() == len(wire)
    assert read(stream) == {"id": 2}


@pytest.mark.parametrize("fragment", [1, 7])
def test_fragmented_utf8_resumes_after_idle(fragment):
    wire = '{"x":"測"}\n'.encode()
    incoming = io.BytesIO(wire)

    class Fragmented:
        idle = False

        def recv(self, size):
            if incoming.tell() == 7 and not self.idle:
                self.idle = True
                raise TimeoutError
            return incoming.read(min(size, fragment))

    observed = []
    stream = core._CoreStream(Fragmented())
    assert core.UnityMcpCoreClient._read_line(
        stream, after_idle=lambda: observed.append(incoming.tell()),
    ) == {"x": "測"}
    assert observed == [7]


def test_diagnostics_share_read_ahead_and_report_incomplete_or_oversized_frames(monkeypatch):
    wire = b'{"id":1}\n{"id":2}\n'
    monkeypatch.setattr(core, "MAX_RESPONSE_FRAME_BYTES", len(b'{"id":1}'))
    sock = ReplayConnection(wire)
    stream = core._CoreStream(sock)

    def probe(stream, request_id):
        return core._probe_core_request(stream, "test", request_id, "server/core-info", {})

    assert probe(stream, 1) == {"id": 1}
    assert sock.incoming.tell() == len(wire)
    assert probe(stream, 2) == {"id": 2}
    with pytest.raises(core.UnityMcpCoreConnectionError, match="diagnostics connection closed"):
        probe(core._CoreStream(ReplayConnection(b'{"id":')), 3)
    with pytest.raises(core.UnityMcpCoreError, match="diagnostics response is too large"):
        probe(core._CoreStream(ReplayConnection(b'{"id":10}\n')), 4)
    with pytest.raises(core.UnityMcpCoreConnectionError, match="connection closed"):
        core.UnityMcpCoreClient._read_line(core._CoreStream(ReplayConnection(b'{"id":')))
