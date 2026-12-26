import pytest

from scripts.runtime_timing import measure


def test_concurrent_turns_and_overlapping_exclusions_are_clipped_once():
    def stamp(second):
        return f"2026-01-01T00:00:{second:02d}Z"

    result = measure({
        "start": stamp(2), "end": stamp(22),
        "active": [[stamp(0), stamp(10)], [stamp(6), stamp(14)]],
        "humanWait": [[stamp(8), stamp(16)]],
        "instrumentation": [[stamp(7), stamp(12)], [stamp(20), stamp(30)]],
    })
    assert result == {
        "wallSeconds": 20, "activeSeconds": 12, "humanWaitSeconds": 8,
        "instrumentationSeconds": 7, "excludedSeconds": 11, "activeNetSeconds": 5,
        "wallWithoutHumanWaitSeconds": 12, "wallNetSeconds": 9,
    }


def test_gaps_are_not_assumed_to_be_approval_waits():
    record = {"start": "2026-01-01T09:00:00+09:00", "end": "2026-01-01T00:00:01.5Z"}
    assert measure(record)["wallWithoutHumanWaitSeconds"] == 1.5
    with pytest.raises(ValueError, match="Reversed"):
        measure({**record, "active": [[record["end"], record["start"]]]})
