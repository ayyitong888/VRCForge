from __future__ import annotations

import json
import os
import secrets
import copy
import tempfile
from collections import deque
from concurrent.futures import Future
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime, timezone
from heapq import merge
from operator import attrgetter
from pathlib import Path
from typing import Any, BinaryIO, Callable, NamedTuple

from backend.common.values import public_runtime_payload
from backend.context.removed_checks import REMOVAL_RECEIPT_PREFIX, historical_removed_check_text
from backend.sessions.run_overview import RuntimeRunOverview
from backend.sessions.turn_history import cancelled, without_dialogue
from backend.tools.contracts import AgentGatewayError
from background_goal_runtime import classify_runtime_plan_outcome, classify_runtime_step_failure
from agent_task_loop import settled_action_keys, settled_failure
from agent_runtime_event_projection import (
    capture_timeline_from_steps, is_stopped_runtime_interruption, is_sub_agent_wait, project_runtime_turn_event,
)
from provider_request_ledger import ProviderRequestLedger
from ledger_archive import (
    LEDGER_ARCHIVE_RETENTION_DAYS,
    archive_jsonl_ledger,
    iter_archived_jsonl_records,
)


_COMPLETED_RUN_STATUSES = frozenset({"completed", "failed", "denied", "cancelled", "interrupted"})
_RUN_BOUNDARIES = frozenset({"runtime_turn_completed", "runtime_turn_parked", "runtime_turn_waiting_user"})
_RUN_NOTIFICATION_FIELDS = (
    "sessionId", "clientTurnId", "turnId", "status", "startedAt", "createdAt", "updatedAt",
    "agent", "projectRoot", "completedAt", "nextStep", "reason", "cancellationReason", "messageSummary", "shellStatus",
)
_RUN_NOTIFICATION_FLAGS = ("dispatchStopped", "unityWriteMayHaveExecuted")


def _awaits_tool_callback(plan: dict[str, Any], shell_status: Any) -> bool:
    return plan.get("nextStep") == "waiting_for_tool" and (
        plan.get("reason") == "sub_agent_pending"
        or (shell_status == "running" and plan.get("reason") in (None, "", "action_not_terminal"))
    )


def _terminal_continuation(event: dict[str, Any]) -> dict[str, Any] | None:
    continuation = event.get("continuationEvent")
    if not isinstance(continuation, dict):
        return None
    projected = dict(continuation)
    # The terminal ledger owns the full result; restore only public capture
    # metadata for old chat projections that omitted it. Never write history.
    exact_owner = all(event.get(key) and event.get(key) == continuation.get(key)
                      for key in ("sessionId", "clientTurnId", "turnId"))
    same_project = not continuation.get("projectRoot") or (
        str(continuation["projectRoot"]).replace("\\", "/").rstrip("/").casefold()
        == str(event.get("projectRoot") or "").replace("\\", "/").rstrip("/").casefold())
    if (event.get("event") in _RUN_BOUNDARIES and exact_owner and same_project
            and event.get("projectRoot") and isinstance(event.get("steps"), list)
            and isinstance(continuation.get("timeline"), list)):
        projected["timeline"] = capture_timeline_from_steps(continuation["timeline"], event["steps"])
    if event.get("startedAt"):
        projected["startedAt"] = event["startedAt"]
    if event.get("event") in _RUN_BOUNDARIES:
        # A runtime invocation can end at a question/approval boundary while
        # the user's task is still waiting. Only terminal runs own this time.
        projected.pop("completedAt", None)
        if event.get("status") in _COMPLETED_RUN_STATUSES and event.get("createdAt"):
            projected["completedAt"] = event["createdAt"]
    return projected



def _ensure_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _ensure_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if value is None:
        return []
    return [value]


def _event_approval_ids(event: dict[str, Any]) -> set[str]:
    ids = {str(event.get("approvalId") or "").strip()}
    ids.update(str(item).strip() for item in _ensure_list(event.get("approvalIds")))
    return ids - {""}


def _turn_key(event: dict[str, Any]) -> tuple[str, str, str] | None:
    session = str(event.get("sessionId") or "").strip()
    client = str(event.get("clientTurnId") or "").strip()
    turn = str(event.get("turnId") or "").strip()
    # Server identity owns the lifecycle even when the host reuses a client ID.
    if session and turn:
        return session, "turn", turn
    return (session, "client", client) if session and client else None


class _RunRow(NamedTuple):
    offset: int
    length: int
    client_turn_id: Any
    project_root: str


class _RunIndexEntry(NamedTuple):
    row: _RunRow
    session: str | None
    approvals: tuple[str, ...]
    turn_key: tuple[str, str, str] | None
    name: str
    started_at: str
    owned_start: bool
    continuation: bool
    shell_session: str
    stopped: bool


class _RunScopeIndex:
    """Byte locations and recovery metadata derived from the authoritative JSONL."""

    _VERSION = 2
    _CHECKPOINT_INTERVAL = 8 * 1024 * 1024

    def __init__(self, stat: os.stat_result) -> None:
        self.identity = (stat.st_dev, stat.st_ino)
        self.size = stat.st_size
        self.mtime_ns = stat.st_mtime_ns
        self.offset = 0
        self.boundary = b""
        self.checkpoint_offset = 0
        self.entries: list[_RunIndexEntry] = []
        self.project_roots: set[str] = set()
        self.sessions: dict[str, list[_RunRow]] = {}
        self.approvals: dict[str, list[_RunRow]] = {}
        self.project_rows: dict[str, list[_RunRow]] = {}
        self.session_project_rows: dict[str, dict[str, list[_RunRow]]] = {}
        self.approval_project_rows: dict[str, dict[str, list[_RunRow]]] = {}
        self.session_approvals: dict[str, set[str]] = {}
        self.start_times: dict[tuple[str, str], str] = {}
        self.owned_starts: dict[tuple[str, str, str], _RunRow] = {}
        self.active_clients: dict[tuple[str, str], tuple[str, str, str]] = {}
        self.ended_turns: set[tuple[str, str, str]] = set()
        self.cancelled_turns: dict[str, dict[str, str]] = {}
        self.turn_stops: dict[tuple[str, str, str], list[_RunRow]] = {}
        self.timelines: dict[tuple[str, str, str], list[_RunRow]] = {}
        self.continuations: list[_RunRow] = []
        self.continuation_entries: list[tuple[_RunRow, str | None, tuple[str, str, str] | None, str]] = []
        self.shells: dict[str, _RunRow] = {}

    @staticmethod
    def _checkpoint_path(path: Path) -> Path:
        return path.with_name(f"{path.name}.index.json")

    @staticmethod
    def _read_boundary(source: BinaryIO, offset: int) -> bytes:
        length = min(offset, 64)
        source.seek(offset - length)
        return source.read(length)

    def matches(self, source: BinaryIO, stat: os.stat_result, *, verify_boundary: bool = False) -> bool:
        if self.identity != (stat.st_dev, stat.st_ino) or stat.st_size < self.size:
            return False
        if stat.st_size == self.size:
            if stat.st_mtime_ns != self.mtime_ns:
                return False
            if not verify_boundary:
                return True
        return self._read_boundary(source, self.offset) == self.boundary

    @classmethod
    def load(cls, path: Path, source: BinaryIO, stat: os.stat_result) -> _RunScopeIndex | None:
        try:
            with cls._checkpoint_path(path).open("r", encoding="utf-8") as checkpoint:
                version, identity, size, mtime_ns, offset, boundary, entries = json.load(checkpoint)
            if version != cls._VERSION or not 0 <= offset <= size:
                return None
            index = cls(stat)
            index.identity = tuple(identity)
            index.size, index.mtime_ns, index.offset = size, mtime_ns, offset
            index.boundary = bytes.fromhex(boundary)
            if not index.matches(source, stat, verify_boundary=True):
                return None
            for row, session, approvals, key, *fields in entries:
                reference = _RunRow(*row)
                if not 0 <= reference.offset < reference.offset + reference.length <= offset:
                    return None
                index._add(_RunIndexEntry(reference, session, tuple(approvals), tuple(key) if key else None, *fields))
            index.checkpoint_offset = offset
            return index
        except (OSError, ValueError, TypeError, IndexError, KeyError, RecursionError):
            # The index can always be rebuilt from the ledger.
            return None

    def save(self, path: Path) -> None:
        checkpoint = self._checkpoint_path(path)
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent,
                                             prefix=f"{checkpoint.name}.", delete=False) as temp:
                temp_path = Path(temp.name)
                json.dump((self._VERSION, self.identity, self.size, self.mtime_ns,
                           self.offset, self.boundary.hex(), self.entries), temp,
                          separators=(",", ":"))
            os.replace(temp_path, checkpoint)
            self.checkpoint_offset = self.offset
        except OSError:
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    @staticmethod
    def shell_session(event: dict[str, Any]) -> str:
        state = str(event.get("shellContinuationState") or "").strip()
        return str(event.get("shellSessionId") or "").strip() if state in {"pending", "dispatching", "delivered", "interrupted"} else ""

    def shell_rows(self, source: BinaryIO) -> dict[str, _RunRow]:
        if self.offset == self.size:
            return self.shells
        # Older ledgers may end with a complete JSON object without its newline.
        # Keep that provisional row out of the shared append/checkpoint index.
        source.seek(self.offset)
        raw = source.read(self.size - self.offset)
        try:
            event = json.loads(raw)
        except (ValueError, UnicodeError, RecursionError):
            return self.shells
        if isinstance(event, dict) and (session := self.shell_session(event)):
            return {**self.shells, session: _RunRow(self.offset, len(raw), event.get("clientTurnId"), str(event.get("projectRoot") or ""))}
        return self.shells

    def record(self, event: dict[str, Any], offset: int, length: int) -> None:
        session = event.get("sessionId")
        name = event.get("event")
        if not isinstance(name, str):
            name = ""
        shell_session = self.shell_session(event)
        client = event.get("clientTurnId")
        self._add(_RunIndexEntry(
            _RunRow(offset, length, client if isinstance(client, str) else None, str(event.get("projectRoot") or "")),
            session if isinstance(session, str) and session else None,
            tuple(sorted(_event_approval_ids(event))), _turn_key(event), name,
            str(event.get("createdAt") or "") if name == "runtime_turn_started" else "",
            name == "runtime_turn_started" and bool(event.get("runtimeOwnerNonce")),
            isinstance(event.get("continuationEvent"), dict), shell_session,
            name in {"runtime_turn_completed", "runtime_turn_interrupted"} and cancelled(event),
        ))

    def _add(self, entry: _RunIndexEntry) -> None:
        self.entries.append(entry)
        row, session, approvals, key, name, started_at, owned_start, continuation, shell_session, stopped = entry
        root = row.project_root.strip()
        self.project_rows.setdefault(root, []).append(row)
        if root:
            self.project_roots.add(root)
        if session:
            self.sessions.setdefault(session, []).append(row)
            self.session_project_rows.setdefault(session, {}).setdefault(root, []).append(row)
            if approvals:
                self.session_approvals.setdefault(session, set()).update(approvals)
        for approval in approvals:
            self.approvals.setdefault(approval, []).append(row)
            self.approval_project_rows.setdefault(approval, {}).setdefault(root, []).append(row)
        if key:
            if session and row.client_turn_id and key[1] == "turn":
                client = (session, row.client_turn_id)
                if name == "runtime_turn_started":
                    self.active_clients[client] = key
                elif name in _RUN_BOUNDARIES or name == "runtime_turn_interrupted":
                    # A late recovery for an older invocation is exact history only.
                    if name == "runtime_turn_interrupted" and self.active_clients.get(client) != key:
                        continuation = False
                    else:
                        self.active_clients.pop(client, None)
                if stopped:
                    self.cancelled_turns.setdefault(session, {})[row.client_turn_id] = key[2]
                elif started_at and (old := self.cancelled_turns.get(session, {})).get(row.client_turn_id) != key[2]:
                    old.pop(row.client_turn_id, None)
            if name in {"runtime_turn_cancel_requested", "runtime_turn_completed", "runtime_turn_interrupted"}:
                self.turn_stops.setdefault(key, []).append(row)
            if started_at and key[1] == "turn":
                self.start_times[(key[0], key[2])] = started_at
            if name in _RUN_BOUNDARIES or name == "runtime_turn_interrupted":
                self.ended_turns.add(key)
                self.owned_starts.pop(key, None)
                self.timelines.pop(key, None)
            elif key not in self.ended_turns:
                if owned_start:
                    self.owned_starts[key] = row
                elif name == "runtime_turn_timeline_event":
                    self.timelines.setdefault(key, []).append(row)
        if continuation:
            self.continuations.append(row)
            self.continuation_entries.append((row, session, key, name))
        if shell_session:
            self.shells[shell_session] = row

    def advance(self, source: BinaryIO, stat: os.stat_result) -> None:
        source.seek(self.offset)
        while self.offset < stat.st_size:
            line = source.readline(stat.st_size - self.offset)
            if not line.endswith(b"\n"):
                break
            try:
                event = json.loads(line.decode("utf-8", errors="replace"))
            except (ValueError, RecursionError):
                event = None
            if isinstance(event, dict):
                self.record(event, self.offset, len(line))
            self.offset += len(line)
        self.size, self.mtime_ns = stat.st_size, stat.st_mtime_ns
        self.boundary = self._read_boundary(source, self.offset)

    def exact_rows(self, session_id: str, client_turn_id: str) -> list[_RunRow]:
        return [row for row in self.sessions.get(session_id, ())
                if not client_turn_id or row.client_turn_id == client_turn_id]

    @staticmethod
    def event_at(source: BinaryIO, row: _RunRow) -> dict[str, Any]:
        source.seek(row.offset)
        event = json.loads(source.read(row.length).decode("utf-8", errors="replace"))
        if not isinstance(event, dict):
            raise ValueError("Runtime ledger index does not point to an event")
        return event

    def select(self, source: BinaryIO, *, session_id: str, client_turn_id: str,
               project_roots: set[str] | None, limit: int,
               include_approvals: bool) -> tuple[list[dict[str, Any]], set[str]]:
        approvals = set(self.session_approvals.get(session_id, ())) if include_approvals else set()
        if project_roots is not None:
            groups = ([self.session_project_rows.get(session_id, {})] if session_id else [self.project_rows])
            groups.extend(self.approval_project_rows[approval] for approval in approvals)
            rows = merge(*(reversed(group[root]) for group in groups for root in (group.keys() & project_roots)),
                         key=attrgetter("offset"), reverse=True)
        elif approvals:
            # A row can belong to the session and several of its approval IDs.
            rows = merge(reversed(self.sessions.get(session_id, ())),
                         *(reversed(self.approvals[approval]) for approval in approvals),
                         key=attrgetter("offset"), reverse=True)
        elif session_id:
            rows = reversed(self.sessions.get(session_id, ()))
        else:
            rows = (entry.row for entry in reversed(self.entries))
        selected = []
        previous_offset = -1
        for row in rows:
            if row.offset == previous_offset:
                continue
            previous_offset = row.offset
            if not client_turn_id or row.client_turn_id == client_turn_id:
                selected.append(row)
                if limit and len(selected) == limit:
                    break
        events = [self.event_at(source, row) for row in reversed(selected)]
        if session_id and not include_approvals:
            # Timeline access is scoped by the authoritative record even if an
            # external edit left our cached byte location pointing elsewhere.
            events = [event for event in events if event.get("sessionId") == session_id
                      and (not client_turn_id or event.get("clientTurnId") == client_turn_id)]
        return events, approvals


def _public_event(value: dict[str, Any]) -> dict[str, Any]:
    projected = dict(value)
    projected.pop("chatTurnFields", None)
    projected.pop("chatToolResult", None)
    projected.pop("chatToolInput", None)
    projected.pop("chatToolStep", None)
    projected.pop("runtimeOwnerNonce", None)
    projected.pop("usageReconciliation", None)
    projected.pop("continuationTaskSeed", None)
    projected.pop("continuationTerminalEvent", None)
    if projected.get("shellContinuationState"):
        projected.pop("taskSeed", None)
        projected.pop("result", None)
        projected.pop("stdout", None)
        projected.pop("stderr", None)
    return projected


def _restore_private_shell_seed_fields(
    projected: dict[str, Any],
    source: dict[str, Any],
) -> dict[str, Any]:
    """Keep native conversation state and read-only action semantics on private resume."""

    if source.get("shellContinuationState") not in {
        "pending",
        "dispatching",
        "delivered",
        "interrupted",
    }:
        return projected
    seed = source.get("continuationTaskSeed")
    if not isinstance(seed, dict):
        return projected
    stored_seed = projected.get("continuationTaskSeed")
    if not isinstance(stored_seed, dict):
        stored_seed = {}
        projected["continuationTaskSeed"] = stored_seed
    snapshot = seed.get("_nativeConversation")
    if isinstance(snapshot, dict):
        stored_seed["_nativeConversation"] = copy.deepcopy(snapshot)
    return projected


@dataclass(frozen=True)
class AgentRuntimeRunLedgerPorts:
    """Fixed capabilities for the app-owned runtime-run JSONL ledger.

    Filesystem authority is limited to the dynamic ``log_path`` supplied by
    the containing AgentGateway. The owner has no Provider, tool execution,
    approval, checkpoint, session, or network capability. Its lifetime and
    ledger lock are owned by that Gateway.
    """

    log_path: Callable[[], Path]
    ledger_lock: AbstractContextManager[Any]
    now: Callable[[], str]
    normalize_path: Callable[[str], str]
    normalize_visual_accent: Callable[[Any], str]
    summarize_text: Callable[[str, int], str]
    redact: Callable[[Any], Any]
    ensure_append_boundary: Callable[[Path], None]
    flush_and_fsync: Callable[[Any], None]
    error_factory: Callable[[str, int], Exception]


class AgentRuntimeRunLedger:
    """Persist and project runtime-run events without owning runtime execution."""

    __slots__ = ("_ports", "_instance_nonce", "_run_scope_index", "_project_paths", "_provider_requests")

    def __init__(self, ports: AgentRuntimeRunLedgerPorts) -> None:
        self._ports = ports
        # Process-local ownership marker. It is deliberately never exposed in
        # public projections; a fresh gateway instance cannot claim an old run.
        self._instance_nonce = secrets.token_hex(16)
        self._run_scope_index: _RunScopeIndex | None = None
        self._provider_requests: ProviderRequestLedger | None = None
        self._project_paths: dict[str, str | Future[str]] = {}

    @property
    def log_path(self) -> Path:
        return self._ports.log_path()

    def _normalized_project_path(self, path: str) -> str:
        # Publish one calculation per raw path. The filesystem is consulted before
        # the ledger lock is acquired and only callers resolving this path wait.
        cached = self._project_paths.get(path)
        if isinstance(cached, str):
            return cached
        pending: Future[str] = Future()
        if cached is None:
            cached = self._project_paths.setdefault(path, pending)
        if cached is not pending:
            return cached.result() if isinstance(cached, Future) else cached
        try:
            normalized = self._ports.normalize_path(path)
        except BaseException as exc:
            pending.set_exception(exc)
            self._project_paths.pop(path)
            raise
        self._project_paths[path] = normalized
        pending.set_result(normalized)
        return normalized

    def provider_request_ledger(self) -> ProviderRequestLedger:
        path = self.log_path.with_name("provider-requests.jsonl")
        with self._ports.ledger_lock:
            if self._provider_requests is None or self._provider_requests.path != path:
                self._provider_requests = ProviderRequestLedger(path, lock=self._ports.ledger_lock)
            return self._provider_requests

    def normalize_visual_accent(self, value: Any) -> str:
        return self._ports.normalize_visual_accent(value)

    def append(self, entry: dict[str, Any]) -> dict[str, Any]:
        source_entry = {
                "schema": "vrcforge.runtime_run.v1",
                "id": f"runevt_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}_{secrets.token_hex(3)}",
                "createdAt": self._ports.now(),
                "updatedAt": self._ports.now(),
                **entry,
            }
        if entry.get("event") == "runtime_turn_started":
            source_entry["runtimeOwnerNonce"] = self._instance_nonce
            source_entry["startedAt"] = source_entry["createdAt"]
        if entry.get("event") in _RUN_BOUNDARIES:
            started_at = self._start_times().get((str(entry.get("sessionId") or ""), str(entry.get("turnId") or "")))
            if started_at:
                source_entry["startedAt"] = started_at
            source_entry.pop("completedAt", None)
            if entry.get("status") in _COMPLETED_RUN_STATUSES:
                source_entry["completedAt"] = source_entry["createdAt"]
        continuation = _terminal_continuation(source_entry)
        if continuation is not None:
            source_entry["continuationEvent"] = continuation
        safe_entry = _restore_private_shell_seed_fields(
            self._ports.redact(source_entry), source_entry
        )
        path = self.log_path
        with self._ports.ledger_lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._ports.ensure_append_boundary(path)
            with path.open("a", encoding="utf-8") as log_file:
                log_file.write(json.dumps(safe_entry, ensure_ascii=False, sort_keys=True) + "\n")
                self._ports.flush_and_fsync(log_file)
        return safe_entry

    def append_timeline_event(
        self,
        *,
        session_id: str,
        turn_id: str,
        client_turn_id: str,
        event: dict[str, Any],
        provider: str = "",
        provider_label: str = "",
        model: str = "",
        project_root: str = "",
        timing: dict[str, Any] | None = None,
        chat_tool_input: dict[str, Any] | None = None,
        chat_tool_step: dict[str, Any] | None = None,
    ) -> None:
        """Persist one safe visible event before notifying the live projector."""

        self.append({
            "event": "runtime_turn_timeline_event",
            "status": "running",
            "sessionId": session_id,
            "turnId": turn_id,
            "clientTurnId": client_turn_id,
            "provider": str(provider or "")[:120],
            "providerLabel": str(provider_label or "")[:160],
            "model": str(model or "")[:160],
            "projectRoot": str(project_root or "")[:1000],
            "timelineEvent": copy.deepcopy(event),
            **({"chatToolInput": chat_tool_input} if chat_tool_input is not None else {}),
            **({"chatToolStep": chat_tool_step} if chat_tool_step is not None else {}),
            **({"timing": copy.deepcopy(timing)} if timing is not None else {}),
        })

    @staticmethod
    def _recovered_waiting_reason(timeline: list[dict[str, Any]]) -> str:
        """Classify durable wait boundaries that survive a process restart."""
        for item in reversed(timeline):
            if not isinstance(item, dict):
                continue
            tool = str(item.get("tool") or "")
            status = str(item.get("status") or "").strip().lower().replace("-", "_")
            outcome = _ensure_dict(item.get("outcome"))
            outcome_status = str(outcome.get("status") or "").strip().lower().replace("-", "_")
            if tool in {"vrcforge_ask_user", "vrcforge_call_user"} and (
                status in {"needs_user_action", "awaiting_approval"}
                or outcome_status in {"needs_user_action", "awaiting_approval"}
            ):
                return "question_pending"
            if status in {"approval_pending", "awaiting_approval"} or outcome_status in {"approval_pending", "awaiting_approval"}:
                return "approval_pending"
            if status in {"failed", "completed", "cancelled", "denied"} or outcome_status in {
                "failed", "ok", "done", "completed", "cancelled", "denied",
            }:
                break
        return ""

    def recover_interrupted_runs(self) -> int:
        """Materialize old, non-terminal runs as durable foreground continuations."""
        with self._ports.ledger_lock:
            try:
                source = self.log_path.open("rb")
            except FileNotFoundError:
                self._run_scope_index = None
                return 0

            with source:
                stat = os.fstat(source.fileno())
                index = _RunScopeIndex.load(self.log_path, source, stat)
                rebuild = index is None
                if index is None:
                    index = _RunScopeIndex(stat)

                if rebuild or index.size < stat.st_size:
                    index.advance(source, stat)
                    index.save(self.log_path)
                self._run_scope_index = index
                recovery = []
                for key, row in index.owned_starts.items():
                    started = index.event_at(source, row)
                    owner = started.get("runtimeOwnerNonce")
                    if (not owner or owner == self._instance_nonce or started.get("event") != "runtime_turn_started"
                            or _turn_key(started) != key):
                        continue
                    timeline = [
                        event["timelineEvent"] for reference in index.timelines.get(key, ())
                        if _turn_key(event := index.event_at(source, reference)) == key
                        and isinstance(event.get("timelineEvent"), dict)
                    ]
                    recovery.append((started, timeline))

            for started, timeline in recovery:
                # Preserve durable user-decision boundaries and the full visible
                # timeline. They are needed when the user later resumes.
                waiting_reason = self._recovered_waiting_reason(timeline)
                identity = {key: started[key] for key in (
                    "sessionId", "turnId", "clientTurnId", "parentTurnId", "parentClientTurnId",
                    "provider", "providerLabel", "model", "projectRoot",
                ) if key in started}
                status = "blocked" if waiting_reason else "interrupted"
                continuation = {
                    "schema": "vrcforge.runtime_turn_event.v1",
                    "continuationSource": "foreground_interrupted",
                    **identity,
                    "status": status,
                    "plan": {"nextStep": "needs_user_action", "reason": waiting_reason or "runtime_interrupted",
                             "taskCompletion": {"status": "waiting_user" if waiting_reason else "interrupted"}},
                }
                if timeline:
                    continuation["timeline"] = timeline
                self.append({
                    "event": "runtime_turn_interrupted",
                    **identity,
                    "status": status,
                    "continuationEvent": continuation,
                })
            return len(recovery)

    def _scope_index_for(self, source: BinaryIO) -> _RunScopeIndex | None:
        """Refresh an established index while the caller owns the ledger lock."""
        stat = os.fstat(source.fileno())
        index = self._run_scope_index
        if index is None:
            index = _RunScopeIndex.load(self.log_path, source, stat)
            if index is None:
                return None
        elif not index.matches(source, stat):
            index = _RunScopeIndex(stat)
            index.advance(source, stat)
            index.save(self.log_path)
        if index.size < stat.st_size:
            index.advance(source, stat)
            if index.offset - index.checkpoint_offset >= index._CHECKPOINT_INTERVAL:
                index.save(self.log_path)
        self._run_scope_index = index
        return index

    def _ensure_scope_index(self, source: BinaryIO) -> _RunScopeIndex:
        index = self._scope_index_for(source)
        if index is None:
            stat = os.fstat(source.fileno())
            index = _RunScopeIndex(stat)
            index.advance(source, stat)
            self._run_scope_index = index
        return index

    def cancelled_turns(self, session_id: str) -> dict[str, str]:
        with self._ports.ledger_lock:
            try:
                with self.log_path.open("rb") as source:
                    return dict(self._ensure_scope_index(source).cancelled_turns.get(session_id, {}))
            except FileNotFoundError:
                return {}

    def read_events(
        self, *, limit: int = 400, contains: str | tuple[str, ...] | None = None,
        start_times: dict[tuple[str, str], str] | None = None,
        predicate: Callable[[dict[str, Any]], bool] | None = None,
        session_id: str = "", client_turn_id: str = "",
    ) -> list[dict[str, Any]]:
        if session_id or client_turn_id:
            if start_times is not None:
                start_times.update(self._start_times())
            events = self._exact_run_events(session_id, client_turn_id, contains=contains or "", translate_io_error=False)
            try:
                return list(deque((event for event in events if predicate is None or predicate(event)),
                                  maxlen=None if int(limit) <= 0 else max(1, min(int(limit), 2000))))
            except OSError:
                return []
        path = self.log_path
        if not path.exists():
            return []
        try:
            with path.open("r", encoding="utf-8") as source:
                lines = deque(maxlen=None if int(limit) <= 0 else max(1, min(int(limit), 2000)))
                for line in source:
                    # Reuse this scan rather than rereading the whole ledger
                    # on each UI poll when starts precede the recent window.
                    if start_times is not None and '"runtime_turn_started"' in line:
                        try:
                            started = json.loads(line)
                        except json.JSONDecodeError:
                            started = None
                        if (isinstance(started, dict) and started.get("event") == "runtime_turn_started"
                                and started.get("sessionId") and started.get("turnId") and started.get("createdAt")):
                            key = (str(started["sessionId"]), str(started["turnId"]))
                            start_times[key] = str(started["createdAt"])
                    if contains and not any(key in line for key in ((contains,) if isinstance(contains, str) else contains)):
                        continue
                    if predicate is not None:
                        try:
                            candidate = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(candidate, dict) or not predicate(candidate):
                            continue
                    lines.append(line)
        except OSError:
            return []
        events: list[dict[str, Any]] = []
        for line in lines:
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict):
                events.append(payload)
        return events

    def _start_times(self) -> dict[tuple[str, str], str]:
        # Progress can push a start beyond the bounded recent-event window.
        # Read only start records and bind by the exact invocation identity.
        try:
            with self._ports.ledger_lock, self.log_path.open("rb") as source:
                index = self._scope_index_for(source)
                if index is not None:
                    return dict(index.start_times)
        except OSError:
            pass
        return {
            (str(row.get("sessionId") or ""), str(row.get("turnId") or "")): str(row["createdAt"])
            for row in self.read_events(limit=0, contains='"runtime_turn_started"')
            if row.get("event") == "runtime_turn_started" and row.get("createdAt")
            and row.get("sessionId") and row.get("turnId")
        }

    def _exact_run_events(self, session_id: str, client_turn_id: str, *, contains: str | tuple[str, ...] = "",
                          translate_io_error: bool = True):
        """Stream the owned ledger with exact identity filtering before paging.

        The request owns this read handle. Do not recover runs here: a read
        of a currently running turn must never change its lifecycle.
        """
        needles = tuple(needle.encode("utf-8", errors="replace")
                        for needle in ((contains,) if isinstance(contains, str) else contains) if needle)

        def parse(line: bytes) -> dict[str, Any] | None:
            if needles and not any(needle in line for needle in needles):
                return None
            try:
                event = json.loads(line.decode("utf-8", errors="replace"))
            except (ValueError, RecursionError):
                return None
            if (isinstance(event, dict) and (not session_id or event.get("sessionId") == session_id)
                    and (not client_turn_id or event.get("clientTurnId") == client_turn_id)):
                return event
            return None

        try:
            with self.log_path.open("rb") as source:
                with self._ports.ledger_lock:
                    index = self._scope_index_for(source) if session_id else None
                    if index is not None:
                        rows = index.exact_rows(session_id, client_turn_id)
                        tail_offset, tail_length = index.offset, index.size - index.offset
                if index is not None:
                    # The request owns this handle. Copy only the byte locations
                    # under the lock and parse the selected payloads outside it.
                    for row in rows:
                        source.seek(row.offset)
                        if (event := parse(source.read(row.length))) is not None:
                            yield event
                    if tail_length:
                        source.seek(tail_offset)
                        if (event := parse(source.read(tail_length))) is not None:
                            yield event
                    return
                source.seek(0)
                for line in source:
                    if (event := parse(line)) is not None:
                        yield event
        except FileNotFoundError:
            return
        except OSError as exc:
            if translate_io_error:
                raise self._ports.error_factory("Runtime timeline is temporarily unavailable.", 503) from exc
            raise

    def iter_history_receipts(self, *, session_id: str, project_root: str, receipt_id: str | None = None):
        """Read exact-scope historical receipts using already retained model evidence."""
        if not session_id or (not project_root and not receipt_id):
            return
        project = self._normalized_project_path(project_root) if project_root else ""
        removal = bool(receipt_id and receipt_id.startswith(REMOVAL_RECEIPT_PREFIX))
        requested_action = receipt_id
        if removal:
            requested_action, _, result_ref = receipt_id.removeprefix(REMOVAL_RECEIPT_PREFIX).rpartition(":")
            if not project or not requested_action or not result_ref:
                return
        seen = set()
        for event in self._exact_run_events(session_id, "", contains=requested_action or tuple(f'"{name}"' for name in _RUN_BOUNDARIES)):
            event_project = event.get("projectRoot")
            if (event.get("event") not in _RUN_BOUNDARIES or not isinstance(event_project, str)
                    or (self._normalized_project_path(event_project) if event_project else "") != project):
                continue
            for step in _ensure_list(event.get("steps")):
                if not isinstance(step, dict) or step.get("historical") is True:
                    continue
                activation_receipt = step.get("skillActivationReceiptId")
                if not project and activation_receipt != receipt_id:
                    continue
                identity = step.get("actionId") or activation_receipt
                if (not isinstance(identity, str) or not identity or identity in seen
                        or (requested_action and identity != requested_action)):
                    continue
                if removal:
                    if _ensure_dict(step.get("resultRead")).get("resultRef") != result_ref:
                        continue
                    if body := historical_removed_check_text(step):
                        yield {"receiptId": receipt_id, "role": "tool", "text": body}
                        return
                    continue
                model = _ensure_dict(step.get("modelInformation"))
                descriptor = _ensure_dict(step.get("modelInformationRead"))
                payload = model.get("payload") if (model.get("retainedBy") == "agent_tool_result_reader"
                                                  and descriptor.get("source") == "owner_model") else None
                body = payload.get("text") if isinstance(payload, dict) else payload
                if not isinstance(body, str) or not body:
                    # Keep the exact action addressable when only its public outcome was retained.
                    fields = {key: step[key] for key in ("tool", "kind", "status", "summary") if isinstance(step.get(key), str)}
                    fields["resultDetail"] = "Unavailable in retained history"
                    body = json.dumps(fields, ensure_ascii=False, separators=(",", ":"))
                seen.add(identity)
                yield {"receiptId": identity, "role": "tool", "text": body}
                if receipt_id:
                    return

    def read_timeline(
        self, *, session_id: str, client_turn_id: str,
        after_sequence: int = 0, limit: int = 200, turn_id: str = "",
    ) -> dict[str, Any]:
        """Read bounded public events from the next inclusive sequence cursor."""
        session_id, client_turn_id = session_id.strip(), client_turn_id.strip()
        if not session_id or not client_turn_id:
            raise self._ports.error_factory("sessionId and clientTurnId are required.", 400)
        cursor, page_size = max(0, int(after_sequence)), max(1, min(int(limit), 200))
        run: dict[str, Any] | None = None
        events: list[dict[str, Any]] = []
        has_more = False
        last_sequence = cursor - 1
        terminal_captures: dict[tuple[str, str], dict] = {}
        run_fields = ("sessionId", "turnId", "clientTurnId", "continuationSource", "parentTurnId", "parentClientTurnId",
                      "status", "provider", "providerLabel",
                      "model", "projectRoot", "createdAt", "updatedAt", "startedAt", "completedAt", *_RUN_NOTIFICATION_FLAGS)
        timeline_rows, _, _ = self._list_runs_events(
            session_id=session_id,
            client_turn_id=client_turn_id,
            limit=0,
            include_approvals=False,
        )
        if not timeline_rows:
            timeline_rows = [
                row
                for row in iter_archived_jsonl_records(self.log_path, newest_first=False)
                if row.get("sessionId") == session_id and row.get("clientTurnId") == client_turn_id
            ]
        started_turn_ids = [
            str(row.get("turnId") or "").strip()
            for row in timeline_rows
            if row.get("event") == "runtime_turn_started" and str(row.get("turnId") or "").strip()
        ]
        if turn_id or started_turn_ids:
            latest_turn_id = turn_id or started_turn_ids[-1]
            timeline_rows = [
                row for row in timeline_rows
                if str(row.get("turnId") or "").strip() == latest_turn_id
            ]
        for row in timeline_rows:
            name = row.get("event")
            if name in _RUN_BOUNDARIES:
                terminal = _terminal_continuation(row) or {}
                for item in terminal.get("timeline", []):
                    if not isinstance(item, dict):
                        continue
                    payload = item.get("payload", {})
                    if item.get("kind") == "tool_result" and payload.get("captures"):
                        terminal_captures[(str(row.get("turnId")), str(item.get("id")))] = item
            previous = run or {}
            # Requests made after completion cannot reopen an execution.
            if not cancelled(previous) and not (previous.get("status") in _COMPLETED_RUN_STATUSES
                    and name not in {"runtime_turn_started", "runtime_turn_completed"}):
                run = {**previous, **{key: row[key] for key in run_fields if key in row}}
                if name == "runtime_turn_started":
                    run["startedAt"] = row.get("startedAt") or row.get("createdAt") or ""
                    run.pop("completedAt", None)
            if name != "runtime_turn_timeline_event":
                continue
            item = row.get("timelineEvent")
            if not isinstance(item, dict) or type(item.get("sequence")) is not int:
                continue
            sequence = item["sequence"]
            if sequence < cursor or sequence <= last_sequence:
                continue
            if len(events) >= page_size:
                has_more = True
                continue
            # Reuse the public continuation projector's timeline allowlist;
            # its temporary envelope is never exposed as run/completion state.
            projected = project_runtime_turn_event({
                "continuationSource": "foreground_completed", "sessionId": session_id,
                "turnId": str(row.get("turnId") or "timeline"),
                "timeline": [_public_event(item)],
            })
            public_items = _ensure_list(_ensure_dict(projected).get("timeline"))
            if public_items:
                events.append(self._ports.redact(public_items[0]))
                last_sequence = sequence
        if cancelled(run):
            events = without_dialogue(events)
        for index, item in enumerate(events):
            captured = terminal_captures.get((str((run or {}).get("turnId")), str(item.get("id"))))
            if (captured and captured.get("payload", {}).get("actionId") == item.get("payload", {}).get("actionId")
                    and not item.get("payload", {}).get("captures")):
                projected = project_runtime_turn_event({
                    "continuationSource": "foreground_completed", "sessionId": session_id,
                    "turnId": str((run or {}).get("turnId")), "timeline": [captured],
                })
                events[index] = self._ports.redact(projected["timeline"][0])
        return {
            "ok": True, "run": self._ports.redact(_public_event(run)) if run else None,
            "events": events, "nextSequence": last_sequence + 1, "hasMore": has_more,
        }

    def retain_chat_fields(self, response):
        from chat_display_projection import retained_turn_fields
        from chat_transcript_archive import ARCHIVE_REF_KEY, blob_path, encode_chats
        from agent_native_history_store import NativeHistoryStore

        fields = retained_turn_fields(response)
        context = fields.pop("contextCompaction", None)
        if isinstance(context, dict) and context.get("recovery"):
            # Keep private replay in its native owner. The chat needs only the
            # live recovery that it would have saved under its normal cold blob.
            item = {"id": response["turnId"], "type": "compact", "compactionRecovery": context["recovery"]}
            try:
                packed, pending = encode_chats([{"id": response["sessionId"], "items": [item]}])
                ref = packed[0]["items"][0][ARCHIVE_REF_KEY]
                target = blob_path(self.log_path, ref["digest"])
                NativeHistoryStore._write_atomic(target, pending[ref["digest"]]["data"])
                fields["chatRecoveryRef"] = ref
            except (OSError, ValueError):
                # Execution has already finished. The exact final-response
                # receipt can supply this recovery to a subsequent chat save.
                fields["chatRecoveryUnavailable"] = True
        return fields

    def read_approval_step(self, approval_id: str) -> dict[str, Any]:
        try:
            with self.log_path.open("rb") as source:
                with self._ports.ledger_lock:
                    index = self._ensure_scope_index(source)
                    rows = tuple(index.approvals.get(approval_id, ()))
                for row in reversed(rows):
                    event = index.event_at(source, row)
                    if event.get("approvalId") == approval_id and "chatToolResult" in event:
                        return {"kind": "shell" if event.get("targetTool") == "vrcforge_shell_execute" else "write",
                                "tool": event.get("targetTool"), "result": event["chatToolResult"]}
        except FileNotFoundError:
            pass
        raise LookupError("Approval result was not found.")

    def read_chat_turn(self, session_id: str, client_turn_id: str, turn_id: str, *, live_event: str = "", live_step=None, include_recovery=True) -> dict[str, Any]:
        from chat_display_projection import unpack_turn_fields

        terminal = None
        timeline = []
        inputs, links = {}, {}
        for row in self._exact_run_events(session_id, client_turn_id):
            if row.get("turnId") != turn_id:
                continue
            if row.get("event") == "runtime_turn_timeline_event" and isinstance(row.get("timelineEvent"), dict):
                event = row["timelineEvent"]
                if "chatToolInput" in row:
                    inputs[event["id"]] = row["chatToolInput"]
                    if live_event:
                        # A rejected call may have no chatToolStep link. Keep its
                        # public input on the detail read only, never on replay.
                        event = {**event, "payload": {**(event.get("payload") or {}), "arguments": row["chatToolInput"]}}
                timeline.append(event)
                link = row.get("chatToolStep")
                if isinstance(link, dict):
                    links[event["id"]] = link
            if row.get("event") in _RUN_BOUNDARIES and ("steps" in row or "chatTurnFields" in row):
                terminal = row
        if terminal is None:
            if live_event:
                for result_id, link in links.items():
                    if live_event in (result_id, link["callEventId"]) and live_step:
                        if step := live_step(session_id, client_turn_id, turn_id, link["index"]):
                            return {"liveStep": {**step, "arguments": inputs.get(link["callEventId"], {})}}
                if live_event in inputs:
                    return {"liveStep": {"arguments": inputs[live_event], "status": "started"}}
            raise LookupError("Runtime tool invocation was not found.")
        if cancelled(terminal):
            include_recovery = False
            timeline = without_dialogue(timeline)
        original_steps = terminal.get("steps") or []
        raw = unpack_turn_fields(terminal.get("chatTurnFields"), original_steps)
        if raw.pop("chatRecoveryUnavailable", False) and include_recovery:
            raise LookupError("Runtime chat recovery is unavailable.")
        if (recovery_ref := raw.pop("chatRecoveryRef", None)) and include_recovery:
            from chat_transcript_archive import read_archived_item
            try:
                recovery = read_archived_item(recovery_ref, self.log_path)["compactionRecovery"]
            except (OSError, ValueError) as exc:
                raise LookupError("Runtime chat recovery is unavailable.") from exc
            raw["contextCompaction"] = {"recovery": recovery}
        steps = list(original_steps)
        for result_id, link in links.items():
            index = link["index"]
            if 0 <= index < len(steps):
                step = steps[index]
                steps[index] = {**step, "callEventId": link["callEventId"], "resultEventId": result_id,
                                **({"arguments": inputs[link["callEventId"]]} if link["callEventId"] in inputs else {})}
        return {**raw, "steps": steps, "timeline": timeline or terminal.get("timeline")
                or (terminal.get("continuationEvent") or {}).get("timeline") or [],
                "sessionId": session_id, "clientTurnId": client_turn_id, "turnId": turn_id,
                "projectRoot": terminal.get("projectRoot") or terminal.get("projectPath") or ""}

    def read_run_detail(
        self, *, session_id: str, client_turn_id: str, turn_id: str = "", run_id: str = "",
    ) -> dict[str, Any]:
        """Read exactly one grouped run; never return the list/event envelope."""
        session_id, client_turn_id = session_id.strip(), client_turn_id.strip()
        turn_id, run_id = turn_id.strip(), run_id.strip()
        if not session_id or not client_turn_id or not (turn_id or run_id):
            raise self._ports.error_factory("sessionId, clientTurnId and turnId or runId are required.", 400)
        events = list(self._exact_run_events(session_id, client_turn_id))
        if not turn_id and run_id:
            target = next((event for event in events if str(event.get("id") or "") == run_id), None)
            turn_id = str(target.get("turnId") or "") if target else ""
        selected = [event for event in events if str(event.get("turnId") or "") == turn_id]
        if not selected:
            raise self._ports.error_factory("Runtime run was not found.", 404)
        run: dict[str, Any] = {}
        event_count = 0
        for event in selected:
            event_count += 1
            previous = run
            merged = {**previous, **event}
            if cancelled(previous) and event.get("event") != "runtime_turn_cancel_requested":
                merged = dict(previous)
            elif event.get("event") == "runtime_turn_cancel_requested" and previous.get("event") in _RUN_BOUNDARIES:
                merged = dict(previous)
                if previous.get("status") == "cancelled":
                    reason = event.get("cancellationReason") or event.get("reason")
                    if reason:
                        merged["cancellationReason"] = reason
            merged["eventCount"] = event_count
            merged["lastEvent"] = event.get("event") or ""
            run = merged
        if run.get("status") == "blocked" and _awaits_tool_callback(run, run.get("shellStatus")):
            run["status"] = "parked"
        return {"ok": True, "schema": "vrcforge.runtime_run_detail.v1", "run": self._ports.redact(_public_event(run))}

    def read_terminal_continuation(
        self, *, session_id: str, client_turn_id: str, turn_id: str = "", include_parked: bool = False,
        chat_boundary: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Read the exact invocation receipt, optionally including an accepted parked response."""
        session_id = str(session_id or "").strip()
        client_turn_id = str(client_turn_id or "").strip()
        requested_turn_id = str(turn_id or "").strip()
        select_latest_turn = not requested_turn_id
        if not session_id or not client_turn_id:
            return None
        terminal = None
        current_turn_id = requested_turn_id
        timeline = []
        for row in self._exact_run_events(session_id, client_turn_id):
            row_turn_id = str(row.get("turnId") or "").strip()
            if current_turn_id == row_turn_id and cancelled(terminal):
                continue
            if select_latest_turn and row.get("event") == "runtime_turn_started":
                # A newer invocation with a reused client ID owns recovery. Do
                # not resurrect an earlier terminal if this turn is still live
                # or its durable public response was never recorded.
                terminal = None
                current_turn_id = row_turn_id
                continue
            event = row.get("event")
            if chat_boundary and row_turn_id == requested_turn_id and event == "runtime_turn_timeline_event":
                if isinstance(entry := row.get("timelineEvent"), dict):
                    timeline.append(entry)
            if event not in _RUN_BOUNDARIES and event != "runtime_turn_interrupted":
                continue
            # Recovery may append an interruption for an older dispatch after
            # a newer start or terminal already owns this client id.
            if event == "runtime_turn_interrupted" and (terminal is not None or current_turn_id != row_turn_id):
                continue
            if select_latest_turn:
                # This row is the newest exact terminal even if an early
                # failure persisted it before a runtime_turn_started record.
                terminal = None
                current_turn_id = row_turn_id
            elif row_turn_id != requested_turn_id:
                continue
            continuation = _terminal_continuation(row)
            if (
                continuation is not None
                and (include_parked or not is_sub_agent_wait(_ensure_dict(continuation.get("plan"))))
                and continuation.get("sessionId") == session_id
                and continuation.get("clientTurnId") == client_turn_id
                and continuation.get("turnId") == row_turn_id
            ):
                if chat_boundary is not None:
                    plan = _ensure_dict(continuation.get("plan"))
                    if cancelled(continuation):
                        terminal = project_runtime_turn_event(
                            self._ports.redact(_public_event(continuation)), bound_timeline=False,
                        )
                        continue
                    if terminal is not None:
                        continue
                    expected = _ensure_dict(chat_boundary.get("plan"))
                    # The parked projection labels the current child wait. The chat
                    # can still carry the trigger that started this exact turn.
                    same_child_wait = is_sub_agent_wait(plan) and is_sub_agent_wait(expected)
                    if ((not same_child_wait and continuation.get("continuationSource")
                         != chat_boundary.get("continuationSource"))
                            or (plan.get("nextStep") or "done") != (expected.get("nextStep") or "done")
                            or _ensure_dict(plan.get("taskCompletion")).get("status", "")
                            != _ensure_dict(expected.get("taskCompletion")).get("status", "")):
                        continue
                    if continuation.get("timelineTruncated") and (timeline or row.get("timeline")):
                        from chat_display_projection import merged_events

                        continuation["timeline"] = merged_events(row.get("timeline") or timeline, continuation.get("timeline"))
                        continuation.pop("timelineTruncated", None)
                terminal = project_runtime_turn_event(
                    self._ports.redact(_public_event(continuation)), bound_timeline=chat_boundary is None,
                )
        return terminal

    def record_queue_event(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = params or {}
        client_turn_id = str(params.get("client_turn_id") or params.get("clientTurnId") or "").strip()
        if not client_turn_id:
            raise self._ports.error_factory("clientTurnId is required.", 400)
        event = {
            "event": "runtime_turn_queued",
            "status": "queued",
            "sessionId": str(params.get("session_id") or params.get("sessionId") or "").strip(),
            "clientTurnId": client_turn_id,
            "attachmentCount": len(_ensure_list(params.get("attachments"))),
            "provider": params.get("provider") or "",
            "providerLabel": params.get("providerLabel") or params.get("provider_label") or "",
            "model": params.get("model") or "",
            "projectRoot": params.get("projectRoot") or params.get("project_root") or params.get("projectPath") or "",
        }
        self.append(event)
        return {"ok": True, "status": "queued", "event": event}

    def list_runs(
        self,
        *,
        limit: int = 50,
        session_id: str = "",
        project_root: str = "",
        client_turn_id: str = "",
        notification_only: bool = False,
        include_details: bool = True,
        include_archived: bool = False,
    ) -> dict[str, Any]:
        session_id = session_id.strip()
        project_root = project_root.strip()
        client_turn_id = client_turn_id.strip()
        normalized_project_root = self._normalized_project_path(project_root) if project_root else ""

        def project_matches(value: Any) -> bool:
            candidate = str(value or "").strip()
            return (not normalized_project_root or not candidate
                    or self._normalized_project_path(candidate) == normalized_project_root)

        events, start_times, related_approval_ids = self._list_runs_events(
            session_id=session_id, client_turn_id=client_turn_id,
            project_root=normalized_project_root, limit=max(limit * 8, 100), include_approvals=True,
        )
        if include_archived:
            archived_events: list[dict[str, Any]] = []
            for row in iter_archived_jsonl_records(self.log_path, newest_first=False):
                if session_id and str(row.get("sessionId") or "") != session_id:
                    continue
                if client_turn_id and str(row.get("clientTurnId") or "") != client_turn_id:
                    continue
                if not project_matches(row.get("projectRoot")):
                    continue
                if row.get("event") == "runtime_turn_started":
                    s_id = str(row.get("sessionId") or "").strip()
                    t_id = str(row.get("turnId") or "").strip()
                    started_val = str(row.get("createdAt") or "")
                    if s_id and t_id and started_val:
                        start_times.setdefault((s_id, t_id), started_val)
                archived_events.append(row)
            if archived_events:
                events = archived_events + events
        filtered_events: list[dict[str, Any]] = []
        for event in events:
            related_by_approval = bool(related_approval_ids.intersection(_event_approval_ids(event)))
            if session_id and str(event.get("sessionId") or "") != session_id and not related_by_approval:
                continue
            if client_turn_id and str(event.get("clientTurnId") or "") != client_turn_id:
                continue
            if not project_matches(str(event.get("projectRoot") or "")):
                continue
            filtered_events.append(event)

        runs_by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
        event_count_by_key: dict[tuple[str, str, str], int] = {}
        known_runs: dict[tuple[str, str], set[tuple[str, str, str]]] = {}
        for event in filtered_events:
            session = str(event.get("sessionId") or "").strip()
            client = str(event.get("clientTurnId") or "").strip()
            turn = str(event.get("turnId") or "").strip()
            if session and client:
                key = (session, "turn", turn) if turn else (session, "client", client)
                if turn:
                    known_runs.setdefault((session, client), set()).add(key)
                known_runs.setdefault(("", client), set()).add(key)

        for index, event in enumerate(filtered_events):
            session = str(event.get("sessionId") or "").strip()
            client = str(event.get("clientTurnId") or "").strip()
            turn = str(event.get("turnId") or "").strip()
            if session and turn:
                key = (session, "turn", turn)
            elif client:
                candidates = known_runs.get((session, client), set())
                if not session:
                    # Legacy client-only cancellation may annotate an unambiguous
                    # run, but must never overwrite a different session's row.
                    turns = {key for key in candidates if key[1] == "turn"}
                    if turns and len({key[0] for key in candidates}) == 1:
                        candidates = turns
                    if len(candidates) != 1 and event.get("event") == "runtime_turn_cancel_requested":
                        continue
                key = next(iter(candidates)) if len(candidates) == 1 else (session, "client", client)
            else:
                key = (session, "event", str(event.get("id") or index))
            event_count_by_key[key] = event_count_by_key.get(key, 0) + 1
            previous = runs_by_key.get(key, {})
            merged = {**previous, **event}
            if cancelled(previous) and event.get("event") != "runtime_turn_cancel_requested":
                merged = dict(previous)
            elif previous.get("status") == "cancel_requested" and event.get("status") == "running":
                merged = dict(previous)
            elif event.get("event") == "runtime_turn_cancel_requested":
                # A cancellation request can arrive after execution has finished.
                # Keep that request in events without reopening the completed run.
                if previous.get("event") in {"runtime_turn_completed", "runtime_turn_waiting_user"}:
                    merged = dict(previous)
                    if previous.get("status") == "cancelled" and not previous.get("cancellationReason"):
                        reason = event.get("cancellationReason") or event.get("reason")
                        if reason:
                            merged["cancellationReason"] = reason
                    if previous.get("status") == "cancelled":
                        for flag in _RUN_NOTIFICATION_FLAGS:
                            if event.get(flag) is True:
                                merged[flag] = True
                else:
                    for identity_key in ("sessionId", "turnId"):
                        if not event.get(identity_key) and previous.get(identity_key):
                            merged[identity_key] = previous[identity_key]
            merged["eventCount"] = event_count_by_key[key]
            merged["lastEvent"] = event.get("event") or ""
            runs_by_key[key] = merged
        runs = sorted(
            runs_by_key.values(),
            key=lambda item: str(item.get("updatedAt") or item.get("createdAt") or item.get("timestamp") or ""),
            reverse=True,
        )[: max(1, min(limit, 200))]
        for run in runs:
            if run.get("status") == "blocked" and _awaits_tool_callback(run, run.get("shellStatus")):
                # Older receipts stored every suspended invocation as blocked.
                run["status"] = "parked"
            started_at = start_times.get((str(run.get("sessionId") or ""), str(run.get("turnId") or "")))
            if started_at:
                run["startedAt"] = started_at
        if notification_only:
            # Give the observer one bounded excerpt from the durable receipt,
            # including after restart, without shipping the timeline or steps.
            return {
                "ok": True,
                "schema": "vrcforge.runtime_runs.v1",
                "runs": [
                    self._ports.redact({
                        **{key: run[key] for key in _RUN_NOTIFICATION_FIELDS if isinstance(run.get(key), str)},
                        **{key: run[key] for key in _RUN_NOTIFICATION_FLAGS if isinstance(run.get(key), bool)},
                        **self._notification_details(run),
                    })
                    for run in runs
                ],
                "count": len(runs),
            }
        if not include_details:
            # The activity list only needs stable identity and lifecycle metadata.
            # Do not send retained model/tool history until a user opens one row.
            def project_overview(item: dict[str, Any]) -> dict[str, Any]:
                return self._ports.redact(RuntimeRunOverview.from_run(_public_event(item)).to_public())

            return {
                "ok": True,
                "schema": "vrcforge.runtime_runs.v1",
                "runs": [project_overview(item) for item in runs],
                "count": len(runs),
            }
        return {
            "ok": True,
            "schema": "vrcforge.runtime_runs.v1",
            "runs": [self._ports.redact(_public_event(item)) for item in runs],
            "events": [
                self._ports.redact(_public_event(item))
                for item in filtered_events[-max(1, min(limit, 200)) :]
            ],
            "count": len(runs),
        }

    def _notification_details(self, run: dict[str, Any]) -> dict[str, Any]:
        receipt = _ensure_dict(run.get("continuationEvent"))
        plan = _ensure_dict(receipt.get("plan"))
        details = {}
        gate = _ensure_dict(plan.get("completionGate"))
        if (run.get("status") == "blocked" or gate.get("status") == "reported") and isinstance(gate.get("reason"), str):
            details["completionReason"] = gate["reason"]
        if run.get("status") == "blocked" and gate.get("reason") == "question_pending":
            question_notifications = {}
            for step in run.get("steps") or []:
                if not isinstance(step, dict) or step.get("historical"):
                    continue
                result = _ensure_dict(step.get("result"))
                if step.get("tool") == "vrcforge_request_project_selection" and result.get("projectSelectionRequested") is True:
                    details["projectSelectionRequested"] = True
                question = _ensure_dict(result.get("question"))
                candidate_id = question.get("questionId")
                if isinstance(candidate_id, str) and candidate_id:
                    question_notifications[candidate_id] = question.get(
                        "notifyOnCreate", step.get("tool") in {"vrcforge_ask_user", "vrcforge_call_user"}
                    )
            question_id = gate.get("questionId")
            # Older receipts can identify the cause when the turn created only one question.
            if not question_id and len(question_notifications) == 1:
                question_id = next(iter(question_notifications))
            if question_notifications.get(question_id) is True:
                details["notificationQuestionId"] = question_id
        for value in (plan.get("reply"), run.get("error"), run.get("planSummary")):
            if isinstance(value, str) and value.strip():
                details["notificationPreview"] = self._ports.summarize_text(value, 420)
                break
        return details

    def _list_runs_events(
        self, *, session_id: str, client_turn_id: str, limit: int, include_approvals: bool,
        project_root: str = "",
    ) -> tuple[list[dict[str, Any]], dict[tuple[str, str], str], set[str]]:
        """Decode only this query's rows; the shared index retains locations and associations."""
        paths: dict[str, str] = {"": project_root}
        try:
            rebuilt = False
            while True:
                with self._ports.ledger_lock, self.log_path.open("rb") as source:
                    index = self._ensure_scope_index(source)
                    unresolved = index.project_roots.difference(paths) if project_root else set()
                    if not unresolved:
                        try:
                            events, approvals = index.select(
                                source, session_id=session_id, client_turn_id=client_turn_id,
                                project_roots={raw for raw, normalized in paths.items() if normalized == project_root}
                                if project_root else None,
                                limit=limit, include_approvals=include_approvals,
                            )
                        except (ValueError, RecursionError):
                            if rebuilt:
                                raise
                            # A stale checkpoint can point inside a row.
                            stat = os.fstat(source.fileno())
                            self._run_scope_index = _RunScopeIndex(stat)
                            self._run_scope_index.advance(source, stat)
                            rebuilt = True
                            continue
                        keys = ((str(event.get("sessionId") or ""), str(event.get("turnId") or "")) for event in events)
                        start_times = {key: index.start_times[key] for key in keys if key in index.start_times}
                        return events, start_times, approvals
                paths.update((path, self._normalized_project_path(path)) for path in unresolved)
        except OSError:
            return [], {}, set()

    _CONTINUATIONS_CACHE_VERSION = 2

    def _continuations_cache_path(self) -> Path:
        return self.log_path.with_name(f"{self.log_path.name}.continuations.json")

    def _load_continuations_disk_cache(
        self, stat: os.stat_result, continuation_window: int, capped_limit: int,
    ) -> list[dict[str, Any]] | None:
        if continuation_window != 512 or capped_limit != 64:
            return None
        cache_path = self._continuations_cache_path()
        try:
            with cache_path.open("r", encoding="utf-8") as handle:
                version, identity, size, mtime_ns, offset, boundary_hex, items = json.load(handle)
            if (
                version != self._CONTINUATIONS_CACHE_VERSION
                or tuple(identity) != (stat.st_dev, stat.st_ino)
                or size != stat.st_size
                or mtime_ns != stat.st_mtime_ns
                or not 0 <= offset <= size
                or not isinstance(items, list)
            ):
                return None
            with self.log_path.open("rb") as source:
                if _RunScopeIndex._read_boundary(source, offset) != bytes.fromhex(boundary_hex):
                    return None
            return items
        except (OSError, ValueError, TypeError, RecursionError):
            return None

    def _save_continuations_disk_cache(
        self, index: _RunScopeIndex, items: list[dict[str, Any]],
    ) -> None:
        cache_path = self._continuations_cache_path()
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", dir=self.log_path.parent,
                prefix=f"{cache_path.name}.", delete=False,
            ) as temp:
                temp_path = Path(temp.name)
                json.dump(
                    (
                        self._CONTINUATIONS_CACHE_VERSION,
                        index.identity,
                        index.size,
                        index.mtime_ns,
                        index.offset,
                        index.boundary.hex(),
                        items,
                    ),
                    temp,
                    separators=(",", ":"),
                )
            os.replace(temp_path, cache_path)
        except OSError:
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _project_continuation_events(
        self, events: list[dict[str, Any]], start_times: dict[tuple[str, str], str],
    ) -> list[dict[str, Any]]:
        by_key: dict[tuple[str, str], dict[str, Any]] = {}
        order: list[tuple[str, str]] = []
        for event in events:
            continuation = _terminal_continuation(event)
            if not isinstance(continuation, dict):
                continue
            if is_sub_agent_wait(_ensure_dict(continuation.get("plan"))):
                continuation = project_runtime_turn_event(continuation)
                if continuation is None:
                    continue
            session_id = str(continuation.get("sessionId") or "").strip()
            turn_id = str(continuation.get("turnId") or "").strip()
            client_turn_id = str(continuation.get("clientTurnId") or "").strip()
            if not session_id or not turn_id:
                continue
            started_at = start_times.get((session_id, turn_id))
            if started_at:
                continuation["startedAt"] = started_at
            key = (session_id, client_turn_id or turn_id)
            if key not in by_key:
                order.append(key)
            # Older receipt rows can replace a terminal projection without
            # carrying its timestamp. Retain that same turn's terminal fact;
            # issuing a receipt or reconnecting must never move the clock.
            previous = by_key.get(key, {})
            if previous.get("turnId") == turn_id and cancelled(previous):
                continue
            if (event.get("event") == "runtime_turn_journey_receipt_issued"
                    and not continuation.get("completedAt")
                    and previous.get("turnId") == turn_id
                    and previous.get("completedAt")):
                continuation["completedAt"] = previous["completedAt"]
            by_key[key] = self._ports.redact(public_runtime_payload(continuation))
        return [by_key[key] for key in order]

    def list_runtime_continuations(self, *, limit: int = 64) -> list[dict[str, Any]]:
        """Return bounded durable chat projections for reconnect replay."""
        capped_limit = max(1, min(int(limit), 200))
        continuation_window = 512 if int(limit) <= 64 else max(int(limit) * 8, 100)
        with self._ports.ledger_lock:
            try:
                stat = self.log_path.stat()
            except OSError:
                return []
            disk_items = self._load_continuations_disk_cache(stat, continuation_window, capped_limit)
            if disk_items is not None:
                return disk_items

            try:
                with self.log_path.open("rb") as source:
                    index = self._ensure_scope_index(source)
                    key_groups: dict[tuple[str, str], list[tuple[_RunRow, str, tuple[str, str, str] | None]]] = {}
                    selected_rows: list[_RunRow] = []
                    for row, session, turn_key, event_name in reversed(index.continuation_entries[-continuation_window:]):
                        turn_id_part = row.client_turn_id if isinstance(row.client_turn_id, str) and row.client_turn_id else (
                            turn_key[2] if turn_key and turn_key[1] == "turn" else ""
                        )
                        if not session or not turn_id_part:
                            selected_rows.append(row)
                            continue
                        dedup_key = (session, turn_id_part)
                        group = key_groups.get(dedup_key)
                        if group is None:
                            key_groups[dedup_key] = [(row, event_name, turn_key)]
                        else:
                            _, latest_name, latest_turn_key = group[0]
                            # A completed row can carry the stop for this same
                            # invocation even if a stale receipt arrived later.
                            terminal_for_turn = (event_name == "runtime_turn_completed" and turn_key is not None
                                                 and turn_key == latest_turn_key)
                            if terminal_for_turn or (
                                latest_name == "runtime_turn_journey_receipt_issued"
                                and event_name != "runtime_turn_journey_receipt_issued"
                                and len(group) == 1
                            ):
                                group.append((row, event_name, turn_key))

                    # Decode the newest capped_limit key groups first; only expand if
                    # sub_agent_wait filtering drops any group.
                    groups = list(key_groups.values())
                    for offset in range(0, max(1, len(groups)), capped_limit):
                        for group in groups[offset:offset + capped_limit]:
                            selected_rows.extend(row for row, _, _ in group)
                        try:
                            events = [index.event_at(source, row) for row in sorted(selected_rows, key=attrgetter("offset"))]
                        except (ValueError, RecursionError):
                            stat = os.fstat(source.fileno())
                            index = _RunScopeIndex(stat)
                            index.advance(source, stat)
                            self._run_scope_index = index
                            events = [index.event_at(source, row) for row in index.continuations[-continuation_window:]]
                            projected = self._project_continuation_events(events, dict(index.start_times))[-capped_limit:]
                            break
                        projected = self._project_continuation_events(events, dict(index.start_times))[-capped_limit:]
                        if len(projected) >= capped_limit:
                            break
                    if continuation_window == 512 and capped_limit == 64:
                        self._save_continuations_disk_cache(index, projected)
                    return projected
            except OSError:
                return []

    def archive_old_records(
        self,
        *,
        retention_days: int = LEDGER_ARCHIVE_RETENTION_DAYS,
        now: datetime | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Losslessly archive settled runtime-run rows older than ``retention_days``."""
        with self._ports.ledger_lock:
            path = self.log_path
            if not path.is_file():
                return {"ok": True, "archived": False, "reason": "missing", "archivedCount": 0, "keptCount": 0}
            protected_turn_keys: set[tuple[str, str, str]] = set()
            protected_client_keys: set[tuple[str, str]] = set()
            protected_shells: set[str] = set()
            try:
                with path.open("rb") as source:
                    index = self._ensure_scope_index(source)
                    protected_turn_keys.update(index.owned_starts.keys())
                    for shell_id, shell_row in index.shells.items():
                        try:
                            shell_event = index.event_at(source, shell_row)
                            if str(shell_event.get("shellContinuationState") or "").strip() in {"pending", "dispatching"}:
                                protected_shells.add(shell_id)
                        except (OSError, ValueError, RecursionError):
                            protected_shells.add(shell_id)
                    for row, session, turn_key, _name in index.continuation_entries[-64:]:
                        if turn_key is not None:
                            protected_turn_keys.add(turn_key)
                        if session and isinstance(row.client_turn_id, str) and row.client_turn_id:
                            protected_client_keys.add((session, row.client_turn_id))
            except OSError:
                return {"ok": False, "archived": False, "reason": "index_error", "archivedCount": 0, "keptCount": 0}

            def keep_record(record: dict[str, Any]) -> bool:
                turn_key = _turn_key(record)
                if turn_key is not None and turn_key in protected_turn_keys:
                    return True
                session = str(record.get("sessionId") or "").strip()
                client_turn_id = str(record.get("clientTurnId") or "").strip()
                if session and client_turn_id and (session, client_turn_id) in protected_client_keys:
                    return True
                shell_id = _RunScopeIndex.shell_session(record)
                if shell_id and shell_id in protected_shells:
                    return True
                return False

            receipt = archive_jsonl_ledger(
                path,
                keep_predicate=keep_record,
                retention_days=retention_days,
                now=now,
                force=force,
            )
            if receipt.get("archived"):
                self._run_scope_index = None
                for stale in (_RunScopeIndex._checkpoint_path(path), self._continuations_cache_path()):
                    try:
                        stale.unlink(missing_ok=True)
                    except OSError:
                        pass
            return receipt

    def shell_continuation_states(self, *, limit: int = 200) -> list[dict[str, Any]]:
        """Return latest Shell state by indexed byte locations, without loading JSONL history."""

        with self._ports.ledger_lock:
            return self._read_shell_continuation_states_locked(limit=limit)

    def _read_shell_continuation_states_locked(
        self, *, limit: int = 0, session_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Decode only requested latest rows; the index owns offsets, never the returned dictionaries."""
        try:
            with self.log_path.open("rb") as source:
                index = self._ensure_scope_index(source)
                shells = index.shell_rows(source)
                if session_id is not None:
                    row = shells.get(session_id)
                    return [index.event_at(source, row)] if row is not None else []
                rows = shells.values()
                if int(limit) > 0:
                    rows = deque(rows, maxlen=min(int(limit), 200))
                return [index.event_at(source, row) for row in rows]
        except OSError:
            self._run_scope_index = None
            return []

    def stage_shell_continuation(
        self,
        *,
        shell_session_id: str,
        task_seed: dict[str, Any],
        terminal_event: dict[str, Any],
    ) -> bool:
        """Durably stage one stable Shell terminal identity before dispatch."""

        session_id = str(shell_session_id or "").strip()[:100]
        if not session_id or not isinstance(task_seed, dict) or not isinstance(terminal_event, dict):
            return False
        terminal_session_id = str(terminal_event.get("shellSessionId") or "").strip()
        if terminal_session_id and terminal_session_id != session_id:
            return False
        with self._ports.ledger_lock:
            if self._latest_shell_continuation_locked(session_id) is not None:
                return False
            self.append(
                {
                    "event": "runtime_shell_continuation_pending",
                    "status": "pending",
                    "shellContinuationState": "pending",
                    "shellSessionId": session_id,
                    "sessionId": str(terminal_event.get("runtimeSessionId") or "")[:180],
                    "turnId": str(terminal_event.get("turnId") or "")[:180],
                    "clientTurnId": str(terminal_event.get("clientTurnId") or "")[:240],
                    "continuationTaskSeed": dict(task_seed),
                    "continuationTerminalEvent": dict(terminal_event),
                }
            )
        return True

    def claim_shell_continuation(self, shell_session_id: str) -> dict[str, Any] | None:
        """CAS one pending continuation to fsynced dispatching state."""

        session_id = str(shell_session_id or "").strip()[:100]
        if not session_id:
            return None
        with self._ports.ledger_lock:
            current = self._latest_shell_continuation_locked(session_id)
            if current is None or current.get("shellContinuationState") != "pending":
                return None
            if (owner := _turn_key(current)) and owner[1] == "turn":
                with self.log_path.open("rb") as source:
                    index = self._ensure_scope_index(source)
                    for row in reversed(index.turn_stops.get(owner, ())):
                        event = index.event_at(source, row)
                        if (event.get("event") == "runtime_turn_cancel_requested" or event.get("status") == "cancelled"
                                or is_stopped_runtime_interruption(_ensure_dict(event.get("continuationEvent")))):
                            break
                    else:
                        event = None
                if event is not None:
                    self._append_shell_continuation_state_locked(current, "interrupted", reason="user_stop")
                    return None
            task_seed = current.get("continuationTaskSeed")
            terminal_event = current.get("continuationTerminalEvent")
            if not isinstance(task_seed, dict) or not isinstance(terminal_event, dict):
                self._append_shell_continuation_state_locked(
                    current,
                    "interrupted",
                    reason="durable_continuation_payload_missing",
                )
                return None
            self._append_shell_continuation_state_locked(current, "dispatching")
            return {
                "shellSessionId": session_id,
                "taskSeed": dict(task_seed),
                "terminalEvent": dict(terminal_event),
            }

    def deliver_shell_continuation(self, shell_session_id: str) -> bool:
        """Mark a claimed continuation delivered after its callback returns."""

        return self._finish_shell_continuation(shell_session_id, "delivered")

    def interrupt_shell_continuation(self, shell_session_id: str, *, reason: str) -> bool:
        """Fail closed after a dispatch exception or abandoned process owner."""

        return self._finish_shell_continuation(shell_session_id, "interrupted", reason=reason)

    def cancel_pending_shell_continuation(self, shell_session_id: str, *, reason: str) -> bool:
        return self._finish_shell_continuation(shell_session_id, "interrupted", reason=reason, expected="pending")

    def _finish_shell_continuation(
        self,
        shell_session_id: str,
        state: str,
        *,
        reason: str = "",
        expected: str = "dispatching",
    ) -> bool:
        session_id = str(shell_session_id or "").strip()[:100]
        if not session_id or state not in {"delivered", "interrupted"}:
            return False
        with self._ports.ledger_lock:
            current = self._latest_shell_continuation_locked(session_id)
            if current is None or current.get("shellContinuationState") != expected:
                return False
            self._append_shell_continuation_state_locked(current, state, reason=reason)
        return True

    def read_shell_continuation_state(self, shell_session_id: str) -> dict[str, Any] | None:
        with self._ports.ledger_lock:
            return self._latest_shell_continuation_locked(shell_session_id)

    def _latest_shell_continuation_locked(self, shell_session_id: str) -> dict[str, Any] | None:
        rows = self._read_shell_continuation_states_locked(session_id=shell_session_id)
        return rows[0] if rows else None

    def _append_shell_continuation_state_locked(
        self,
        current: dict[str, Any],
        state: str,
        *,
        reason: str = "",
    ) -> None:
        self.append(
            {
                "event": f"runtime_shell_continuation_{state}",
                "status": state,
                "shellContinuationState": state,
                "shellSessionId": str(current.get("shellSessionId") or "")[:100],
                "sessionId": str(current.get("sessionId") or "")[:180],
                "turnId": str(current.get("turnId") or "")[:180],
                "clientTurnId": str(current.get("clientTurnId") or "")[:240],
                **(
                    {"continuationTaskSeed": dict(current["continuationTaskSeed"])}
                    if isinstance(current.get("continuationTaskSeed"), dict)
                    else {}
                ),
                **(
                    {"continuationTerminalEvent": dict(current["continuationTerminalEvent"])}
                    if isinstance(current.get("continuationTerminalEvent"), dict)
                    else {}
                ),
                **(
                    {"continuationInterruptedReason": self._ports.summarize_text(reason, 240)}
                    if reason
                    else {}
                ),
            }
        )

    def build_run_from_turn(
        self,
        *,
        event: str,
        status: str,
        agent_name: str,
        session_id: str,
        turn_id: str,
        client_turn_id: str,
        message: str,
        attachments: list[dict[str, Any]],
        params: dict[str, Any],
        top_plan: dict[str, Any],
        steps: list[dict[str, Any]],
        shell_payload: dict[str, Any] | None,
        skill_payload: dict[str, Any] | None,
        write_payload: dict[str, Any] | None,
        approval_id: str,
        continuation_event: dict[str, Any] | None = None,
        context_usage: dict[str, Any] | None = None,
        usage_reconciliation: dict[str, Any] | None = None,
        context_compaction: dict[str, Any] | None = None,
        cancellation_reason: str | None = None,
    ) -> dict[str, Any]:
        approval_ids = []
        if approval_id:
            approval_ids.append(approval_id)
        for payload in (shell_payload, skill_payload, write_payload):
            record = _ensure_dict(payload)
            extracted = str(record.get("approval_id") or record.get("approvalId") or "").strip()
            if extracted and extracted not in approval_ids:
                approval_ids.append(extracted)
            nested = _ensure_dict(record.get("approval"))
            nested_id = str(nested.get("id") or "").strip()
            if nested_id and nested_id not in approval_ids:
                approval_ids.append(nested_id)
        record = {
            "event": event,
            "status": status,
            "agent": agent_name,
            "sessionId": session_id,
            "turnId": turn_id,
            "clientTurnId": client_turn_id,
            "goalDeliveryId": str(params.get("goalDeliveryId") or params.get("goal_delivery_id") or ""),
            "messageSummary": self._ports.summarize_text(message, 240),
            "attachmentCount": len(attachments),
            "provider": params.get("provider") or "",
            "providerLabel": params.get("providerLabel") or params.get("provider_label") or "",
            "model": params.get("model") or "",
            "projectRoot": params.get("projectRoot") or params.get("project_root") or params.get("projectPath") or "",
            "computerUseVisualTheme": str(params.get("_computerUseVisualTheme") or "light"),
            "computerUseVisualAccent": self.normalize_visual_accent(params.get("_computerUseVisualAccent")),
            "planSummary": self._ports.summarize_text(str(top_plan.get("summary") or top_plan.get("reply") or ""), 240),
            "planner": top_plan.get("planner") or "",
            "nextStep": top_plan.get("nextStep") or "",
            "stepCount": len(steps),
            "steps": steps,
            "approvalIds": approval_ids,
            "shellStatus": shell_payload.get("status") if shell_payload else "none",
            "skillStatus": skill_payload.get("status") if skill_payload else "none",
            "skillTool": skill_payload.get("tool") if skill_payload else "",
            "writeStatus": write_payload.get("status") if write_payload else "none",
            "writeTool": write_payload.get("tool") if write_payload else "",
        }
        if context_usage:
            record["contextUsage"] = context_usage
        if cancellation_reason:
            record["cancellationReason"] = cancellation_reason
        if top_plan.get("nextStep") == "waiting_for_tool" and top_plan.get("reason"):
            record["reason"] = top_plan["reason"]
        if event == "runtime_turn_waiting_user":
            record["reason"] = _ensure_dict(top_plan.get("completionGate")).get("reason") or "question_pending"
        if usage_reconciliation:
            record["usageReconciliation"] = usage_reconciliation
        if context_compaction:
            record["contextCompaction"] = context_compaction
        if continuation_event:
            record["continuationEvent"] = continuation_event
        return record

    @staticmethod
    def turn_run_status(
        *,
        top_plan: dict[str, Any],
        shell_payload: dict[str, Any] | None,
        skill_payload: dict[str, Any] | None,
        write_payload: dict[str, Any] | None,
        approval_id: str,
    ) -> str:
        plan_outcome, plan_label = classify_runtime_plan_outcome(top_plan)
        if plan_outcome == "cancelled":
            return "cancelled"
        if _awaits_tool_callback(top_plan, _ensure_dict(shell_payload).get("status")):
            return "parked"
        # A live ask-user boundary is the current turn terminal even when an
        # earlier diagnostic/write step in the same turn failed.  Keep this
        # narrow: only the explicit question_pending plan reason and a real
        # questionId from either user-question tool qualifies; generic needs_user_action
        # receipts (scope denial, failed verification, etc.) remain terminal
        # failures/blocked outcomes below.
        question_boundary = (
            str(top_plan.get("nextStep") or "").strip() == "needs_user_action"
            and str(_ensure_dict(top_plan.get("completionGate")).get("reason") or "").strip()
            in {"question_pending", "visual_checkpoint_pending"}
        )
        question_payload = _ensure_dict(skill_payload)
        question_id = ""
        if question_boundary and question_payload.get("tool") in {"vrcforge_ask_user", "vrcforge_call_user"}:
            for candidate in (
                _ensure_dict(question_payload.get("result")).get("question"),
                question_payload.get("outcome"),
            ):
                if isinstance(candidate, dict):
                    question_id = str(candidate.get("questionId") or "").strip()
                    if question_id:
                        break
        if (
            question_id
            and question_payload.get("ok") is not False
            and str(question_payload.get("status") or "").strip() in {"needs_user_action", "awaiting_approval"}
        ):
            return "blocked"
        completion = _ensure_dict(top_plan.get("completionGate"))
        reported_preview = (
            top_plan.get("nextStep") == "done"
            and completion.get("reason") == "preview_rejection_reported"
            and completion.get("status") == "reported"
            and bool(completion.get("actionId"))
            and completion["actionId"] == question_payload.get("actionId")
        )
        settled = settled_action_keys(top_plan)
        reported = _ensure_dict(top_plan.get("task")).get("unconfirmedActions", {}) if top_plan.get("nextStep") == "done" else {}
        payloads = [
            _ensure_dict(payload)
            for payload in (shell_payload, skill_payload, write_payload)
            if isinstance(payload, dict)
            and not ((payload.get("taskActionId") or payload.get("actionId")) in reported
                     and payload.get("status") in {"pending", "unknown", "partial", "running"})
            and not (payload is shell_payload and settled_failure("shell", payload, settled))
            and not (payload is skill_payload and (reported_preview or settled_failure("skill", payload, settled)))
            and not (payload is write_payload and settled_failure("write", payload, settled))
        ]
        statuses = {
            str(payload.get("status") or "").strip().lower().replace("-", "_")
            for payload in payloads
        }
        failure_classes = {classify_runtime_step_failure(payload) for payload in payloads}
        if "permission_denied" in failure_classes:
            return "denied"
        if statuses & {"denied", "rejected", "permission_denied"}:
            return "denied"
        if statuses & {"failed", "failure", "error", "unavailable", "timeout", "timed_out", "not_executed", "partial", "unknown", "rollback_failed"}:
            return "failed"
        if any(payload.get("ok") is False for payload in payloads):
            return "failed"
        blocked_statuses = {
            "blocked",
            "pending",
            "pending_approval",
            "approval_required",
            "awaiting_approval",
            "needs_input",
            "waiting_for_approval",
            "waiting_for_answer",
            "needs_user_action",
        }
        if statuses & blocked_statuses:
            return "blocked"
        if approval_id and not statuses & {"applied", "executed", "completed", "success", "done", "rolled_back"}:
            return "blocked"
        if plan_outcome == "failed" and top_plan.get("nextStep") != "done":
            return "failed"
        if reported_preview or plan_label == "incomplete":
            return "completed"
        if plan_outcome == "parked":
            return "blocked"
        return "completed"


def get_runtime_session(
    session_id: str,
    *,
    read_session: Callable[[str], dict[str, Any] | None],
    read_final_response: Callable[..., dict[str, Any]],
    ledger: AgentRuntimeRunLedger,
    client_turn_id: str = "",
) -> dict[str, Any]:
    if str(client_turn_id or "").strip():
        final_response = read_final_response(
            session_id=session_id,
            client_turn_id=client_turn_id,
        )
        if final_response.get("status") != "missing":
            return final_response
        continuation = ledger.read_terminal_continuation(
            session_id=session_id,
            client_turn_id=client_turn_id,
            include_parked=True,
        )
        if continuation is None:
            return final_response
        response = dict(continuation)
        response["ok"] = True
        response["session_id"] = continuation["sessionId"]
        response["turn_id"] = continuation["turnId"]
        response["observe"] = {}
        response_plan = dict(_ensure_dict(continuation.get("plan")))
        response_plan["shellNeeded"] = False
        response["plan"] = response_plan
        return {
            "ok": True,
            "sessionId": continuation["sessionId"],
            "clientTurnId": continuation["clientTurnId"],
            "status": "completed",
            "response": response,
        }
    session = read_session(session_id)
    if not session:
        raise AgentGatewayError(f"Runtime session was not found: {session_id}", status_code=404)
    return {"ok": True, "session": session}
