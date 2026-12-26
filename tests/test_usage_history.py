import gzip
import json
from datetime import datetime

import pytest

from backend.sessions.usage import UsageHistory
from ledger_archive import archive_dir_for_ledger
from provider_request_ledger import ledger_scope
from provider_request_metrics import RequestMetrics
from test_agent_runtime_run_ledger import make_ledger


def test_physical_requests_and_completed_turns(tmp_path, monkeypatch):
    runs, _ = make_ledger(tmp_path)
    usage = UsageHistory(lambda: runs.log_path)
    empty = usage.snapshot()
    assert empty["buckets"] == [] and empty["longestMs"] is None and not runs.log_path.exists()
    ledger = runs.provider_request_ledger()
    before = datetime(2024, 2, 29, 23, 59, 59).timestamp()
    with ledger_scope(ledger, {"sessionId": "private-session", "model": "sample"}):
        with monkeypatch.context() as clock:
            clock.setattr("time.time", lambda: before)
            request = RequestMetrics(lambda _: None, None)
            assert usage.snapshot()["partial"]
            clock.setattr("time.time", lambda: before + 2)
            request.finish({"input_tokens": 100, "output_tokens": 20, "reasoning_tokens": 4,
                            "input_tokens_details": {"cached_tokens": 64, "cache_write_tokens": 7}},
                           success=True, provider_request_id="same")
            assert usage.snapshot()["buckets"] == [
                dict(date="2024-03-01", model="sample", requests=1, inputTokens=100, outputTokens=20,
                     totalTokens=120, reasoningTokens=4, cacheReadTokens=64, cacheWriteTokens=7,
                     missing=[], cacheComplete=True)]
            RequestMetrics(lambda _: None, None).finish(None, success=False, provider_request_id="same")
            RequestMetrics(lambda _: None, None).finish({"total_tokens": 0}, success=True)
    identity = dict(sessionId="private-session", turnId="turn", clientTurnId="client")
    runs.append(dict(identity, event="runtime_turn_started", status="running", createdAt="2024-02-29T23:59:10+00:00"))
    runs.append(dict(identity, event="runtime_turn_completed", status="completed", createdAt="2024-03-01T00:00:01+00:00"))
    runs.append(dict(identity, event="runtime_turn_completed", status="failed", createdAt="2024-03-05T00:00:01+00:00"))
    snap = usage.snapshot()
    assert "private-session" not in json.dumps(snap)
    assert snap["longestMs"] == 51000 and not snap["timingPartial"]
    bucket, = snap["buckets"]
    assert bucket["requests"] == 3 and bucket["totalTokens"] == 120 and "totalTokens" in bucket["missing"]
    assert not bucket["cacheComplete"]
    archive = archive_dir_for_ledger(runs.log_path)
    archive.mkdir(parents=True)
    (archive / "runtime-runs.20240301.jsonl.gz").write_bytes(gzip.compress(runs.log_path.read_bytes()))
    runs.log_path.write_bytes(b"")
    assert usage.snapshot()["longestMs"] == 51000


def test_incremental_tail_duplicate_rotation_and_replacement(tmp_path, monkeypatch):
    path = tmp_path / "provider-requests.jsonl"
    view = UsageHistory(lambda: tmp_path / "runtime-runs.jsonl")

    def line(key, **values):
        return (json.dumps(dict(requestPhase="terminal", rowId=key, eventId=key + ":terminal",
                                createdAt=1710000000, usage=values)) + "\n").encode()

    zero, one = line("zero", total_tokens=0), line("one", total_tokens=1)
    path.write_bytes(zero + one[:15])
    assert view.snapshot()["buckets"][0]["totalTokens"] == 0
    with monkeypatch.context() as patch:
        loads = json.loads
        seen = []
        patch.setattr(json, "loads", lambda s: seen.append(s) or loads(s))
        view.snapshot()
        assert seen == []
        with path.open("ab") as out:
            out.write(one[15:])
        assert view.snapshot()["buckets"][0]["totalTokens"] == 1
        assert seen == [one]
    path.rename(path.with_suffix(".jsonl.1"))
    path.write_bytes(one + line("two", total_tokens=2))
    bucket, = view.snapshot()["buckets"]
    assert bucket["requests"] == 3 and bucket["totalTokens"] == 3
    replacement = tmp_path / "new"
    replacement.write_bytes(line("new", total_tokens=7))
    replacement.replace(path)
    assert view.snapshot()["buckets"][0]["totalTokens"] == 8
    path.write_bytes(line("lost") + b"broken\n")
    assert view.snapshot()["partial"]
    assert view.snapshot()["buckets"][0]["totalTokens"] == 1


@pytest.mark.parametrize("model", ["https://private.invalid/path", "../private"])
def test_unknown_fields_do_not_become_zero(tmp_path, model):
    runs, _ = make_ledger(tmp_path)
    ledger = runs.provider_request_ledger()
    with ledger_scope(ledger, {"model": model}):
        RequestMetrics(lambda _: None, None).finish({"input_tokens": 11}, success=True)
    runs.append({"event": "runtime_turn_completed", "status": "completed"})
    result = UsageHistory(lambda: runs.log_path).snapshot()
    bucket, = result["buckets"]
    assert bucket["model"] is None and bucket["inputTokens"] == 11
    assert "totalTokens" not in bucket and "outputTokens" in bucket["missing"]
    assert result["timingPartial"] and result["longestMs"] is None


def test_damaged_archive_does_not_hide_other_sources(tmp_path):
    runs, _ = make_ledger(tmp_path)
    ledger = runs.provider_request_ledger()
    with ledger_scope(ledger):
        RequestMetrics(lambda _: None, None).finish({"total_tokens": 135}, success=True)
    runs.append(dict(event="runtime_turn_completed", status="completed",
                     startedAt="2024-02-29T23:59:59Z", createdAt="2024-03-01T00:00:00Z"))
    for path in (ledger.path, runs.log_path):
        archive = archive_dir_for_ledger(path)
        archive.mkdir(parents=True)
        snapshot = gzip.compress(path.read_bytes())
        (archive / f"{path.stem}.1.jsonl.gz").write_bytes(snapshot[:8])
        (archive / f"{path.stem}.2.jsonl.gz").write_bytes(snapshot)
    runs.log_path.write_bytes(b"")
    view = UsageHistory(lambda: runs.log_path)
    for _ in range(2):
        data = view.snapshot()
        assert data["partial"] and data["timingPartial"]
        assert data["longestMs"] == 1000 and data["buckets"][0]["totalTokens"] == 135
