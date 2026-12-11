"""Readiness of a queued write in its Unity project's lane."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from threading import Event
from typing import Any


@dataclass
class ProjectWriteReservation:
    key: str = ""
    acquired: bool = False
    cancelled: dict[str, Any] | None = None
    transferred: bool = False


def project_write_blockers(
    ticket: dict[str, Any], waiting: Sequence[dict[str, Any]],
    read_leases: set[str], scan_yields: Mapping[str, Event], in_flight: Mapping[str, dict[str, Any]],
    joined_parent_id: str,
) -> list[str]:
    key = ticket["key"]
    blockers = []
    if not joined_parent_id:
        for other in waiting:
            if other is ticket:
                break
            if other["key"] == key:
                blockers.append(other["id"])
    for lease in read_leases:
        owner, _, reader = lease.partition("\x00")
        if owner == key:
            blockers.append(reader)
            if signal := scan_yields.get(lease):
                signal.set()
    blockers.extend(
        entry_id for entry_id, entry in in_flight.items()
        if entry.get("projectLockKey") == key and entry_id != joined_parent_id
    )
    return blockers
