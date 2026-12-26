"""Measure recorded time ranges without counting concurrent work twice.

Read a JSON object with ISO-8601 start/end timestamps and lists of timestamp
pairs in active, humanWait and instrumentation. Supply only observed waits.
Idle gaps are not evidence of human intervention. Subtracting instrumentation
describes recorded time coverage, not the speed of a hypothetical rerun.
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path


def _time(value: str) -> datetime:
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("Timing evidence must include a UTC offset")
    return stamp


def measure(record: dict) -> dict[str, float]:
    start, end = _time(record["start"]), _time(record["end"])
    if end < start:
        raise ValueError("End precedes start")
    events = []
    counts = dict.fromkeys(("active", "humanWait", "instrumentation"), 0)
    for kind in counts:
        for left, right in record.get(kind, []):
            a, b = _time(left), _time(right)
            if b < a:
                raise ValueError(f"Reversed {kind} interval")
            if a < end and b > start:
                events.extend(((max(start, a), kind, 1), (min(end, b), kind, -1)))

    totals = dict.fromkeys(counts, 0.0)
    totals.update(activeNet=0.0, excluded=0.0)
    previous = start
    for stamp, kind, delta in sorted(events):
        elapsed = (stamp - previous).total_seconds()
        for label, count in counts.items():
            if count:
                totals[label] += elapsed
        if counts["humanWait"] or counts["instrumentation"]:
            totals["excluded"] += elapsed
        elif counts["active"]:
            totals["activeNet"] += elapsed
        counts[kind] += delta
        previous = stamp
    wall = (end - start).total_seconds()
    totals.update(wall=wall, wallWithoutHumanWait=wall - totals["humanWait"],
                  wallNet=wall - totals["excluded"])
    return {key + "Seconds": round(value, 6) for key, value in totals.items()}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("record", type=Path)
    print(json.dumps(measure(json.loads(parser.parse_args().record.read_text("utf-8-sig"))), indent=2))
