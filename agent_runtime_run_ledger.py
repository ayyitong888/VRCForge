from __future__ import annotations

import json
import os
import secrets
import copy
import tempfile
from collections import OrderedDict, deque
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Callable, NamedTuple

from background_goal_runtime import classify_runtime_plan_outcome, classify_runtime_step_failure, reported_read_action_ids
from runtime_planner_service import public_runtime_payload
from agent_runtime_event_projection import capture_timeline_from_steps, is_sub_agent_wait, project_runtime_turn_event
from agent_tool_result_contract import SHELL_PREFLIGHT_REJECTION_CODES


_COMPLETED_RUN_STATUSES = frozenset({"completed", "failed", "denied", "cancelled"})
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


class _RunScopeIndex:
    """Byte locations and recovery metadata derived from the authoritative JSONL."""

    _VERSION = 1
    _CHECKPOINT_INTERVAL = 8 * 1024 * 1024

    def __init__(self, stat: os.stat_result) -> None:
        self.identity = (stat.st_dev, stat.st_ino)
        self.size = stat.st_size
        self.mtime_ns = stat.st_mtime_ns
        self.offset = 0
        self.boundary = b""
        self.checkpoint_offset = 0
        self.entries: list[_RunIndexEntry] = []
        self.sessions: dict[str, list[_RunRow]] = {}
        self.approvals: dict[str, list[_RunRow]] = {}
        self.session_approvals: dict[str, set[str]] = {}
        self.start_times: dict[tuple[str, str], str] = {}
        self.owned_starts: dict[tuple[str, str, str], _RunRow] = {}
        self.ended_turns: set[tuple[str, str, str]] = set()
        self.timelines: dict[tuple[str, str, str], list[_RunRow]] = {}
        self.continuations: list[_RunRow] = []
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
        ))

    def _add(self, entry: _RunIndexEntry) -> None:
        self.entries.append(entry)
        row, session, approvals, key, name, started_at, owned_start, continuation, shell_session = entry
        if session:
            self.sessions.setdefault(session, []).append(row)
            if approvals:
                self.session_approvals.setdefault(session, set()).update(approvals)
        for approval in approvals:
            self.approvals.setdefault(approval, []).append(row)
        if key:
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
        if shell_session:
            self.shells[shell_session] = row

    def advance(self, source: BinaryIO, stat: os.stat_result,
                on_event: Callable[[dict[str, Any]], None] | None = None) -> None:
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
                if on_event:
                    on_event(event)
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
               project_matches: Callable[[str], bool], limit: int,
               include_approvals: bool) -> tuple[list[dict[str, Any]], set[str]]:
        approvals = set(self.session_approvals.get(session_id, ())) if include_approvals else set()
        rows = {row.offset: row for row in self.sessions.get(session_id, ())}
        for approval in approvals:
            rows.update((row.offset, row) for row in self.approvals[approval])
        selected = [row for _, row in sorted(rows.items())
                    if (not client_turn_id or row.client_turn_id == client_turn_id) and project_matches(row.project_root)]
        events = [self.event_at(source, row) for row in selected[-limit:]]
        if not include_approvals:
            # Timeline access is scoped by the authoritative record even if an
            # external edit left our cached byte location pointing elsewhere.
            events = [event for event in events if event.get("sessionId") == session_id
                      and (not client_turn_id or event.get("clientTurnId") == client_turn_id)]
        return events, approvals


def _public_event(value: dict[str, Any]) -> dict[str, Any]:
    projected = dict(value)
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


@dataclass(frozen=True)
class _RuntimeRunOverview:
    """Typed lifecycle projection used by the bounded activity list."""

    id: str | None = None
    schema: str | None = None
    event: str | None = None
    lastEvent: str | None = None
    status: str | None = None
    transactionStatus: str | None = None
    completionStatus: str | None = None
    sessionId: str | None = None
    turnId: str | None = None
    clientTurnId: str | None = None
    parentClientTurnId: str | None = None
    parentTurnId: str | None = None
    continuationSource: str | None = None
    agent: str | None = None
    messageSummary: str | None = None
    notificationPreview: str | None = None
    notificationQuestionId: str | None = None
    completionReason: str | None = None
    projectSelectionRequested: bool | None = None
    provider: str | None = None
    providerLabel: str | None = None
    model: str | None = None
    projectRoot: str | None = None
    planSummary: str | None = None
    planner: str | None = None
    nextStep: str | None = None
    reason: str | None = None
    cancellationReason: str | None = None
    stepCount: int | None = None
    eventCount: int | None = None
    attachmentCount: int | None = None
    approvalId: str | None = None
    approvalIds: list[str] | None = None
    checkpointId: str | None = None
    checkpointIds: list[str] | None = None
    targetTool: str | None = None
    shellStatus: str | None = None
    skillStatus: str | None = None
    skillTool: str | None = None
    writeStatus: str | None = None
    writeTool: str | None = None
    dispatchStopped: bool | None = None
    unityWriteMayHaveExecuted: bool | None = None
    error: str | None = None
    startedAt: str | None = None
    completedAt: str | None = None
    createdAt: str | None = None
    updatedAt: str | None = None

    @classmethod
    def from_run(cls, run: dict[str, Any]) -> "_RuntimeRunOverview":
        return cls(
            id=run.get("id"), schema=run.get("schema"), event=run.get("event"), lastEvent=run.get("lastEvent"),
            status=run.get("status"), transactionStatus=run.get("transactionStatus"), completionStatus=run.get("completionStatus"),
            sessionId=run.get("sessionId"), turnId=run.get("turnId"), clientTurnId=run.get("clientTurnId"),
            parentClientTurnId=run.get("parentClientTurnId"), parentTurnId=run.get("parentTurnId"),
            continuationSource=run.get("continuationSource"), agent=run.get("agent"), messageSummary=run.get("messageSummary"),
            notificationPreview=run.get("notificationPreview"), notificationQuestionId=run.get("notificationQuestionId"),
            completionReason=run.get("completionReason"), projectSelectionRequested=run.get("projectSelectionRequested"),
            provider=run.get("provider"), providerLabel=run.get("providerLabel"), model=run.get("model"), projectRoot=run.get("projectRoot"),
            planSummary=run.get("planSummary"), planner=run.get("planner"), nextStep=run.get("nextStep"), reason=run.get("reason"),
            cancellationReason=run.get("cancellationReason"), stepCount=run.get("stepCount"), eventCount=run.get("eventCount"),
            attachmentCount=run.get("attachmentCount"), approvalId=run.get("approvalId"),
            approvalIds=list(run["approvalIds"]) if isinstance(run.get("approvalIds"), list) else None,
            checkpointId=run.get("checkpointId"),
            checkpointIds=list(run["checkpointIds"]) if isinstance(run.get("checkpointIds"), list) else None,
            targetTool=run.get("targetTool"), shellStatus=run.get("shellStatus"), skillStatus=run.get("skillStatus"),
            skillTool=run.get("skillTool"), writeStatus=run.get("writeStatus"), writeTool=run.get("writeTool"),
            dispatchStopped=run.get("dispatchStopped"), unityWriteMayHaveExecuted=run.get("unityWriteMayHaveExecuted"),
            error=run.get("error"), startedAt=run.get("startedAt"), completedAt=run.get("completedAt"),
            createdAt=run.get("createdAt"), updatedAt=run.get("updatedAt"),
        )

    def to_public(self) -> dict[str, Any]:
        return {key: value for key, value in asdict(self).items() if value is not None}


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
    actions, stored_actions = seed.get("actions"), stored_seed.get("actions")
    if isinstance(actions, list) and isinstance(stored_actions, list):
        # Redaction preserves list positions. Only the task loop's own action
        # flag is private resume state; fields inside tool results stay redacted.
        for action, stored in zip(actions, stored_actions):
            if (isinstance(action, dict) and isinstance(stored, dict)
                    and action.get("kind") == "skill" and action.get("_nativeReadObservation") is True):
                stored["_nativeReadObservation"] = True
    return projected


@dataclass(frozen=True)
class AgentRuntimeRunLedgerPorts:
    """Fixed capabilities for the app-owned runtime-run JSONL ledger.

    Filesystem authority is limited to the dynamic ``log_path`` supplied by
    the containing AgentGateway. The owner has no Provider, tool execution,
    approval, checkpoint, session, or network capability. Its lifetime and
    shared lock are owned by that Gateway.
    """

    log_path: Callable[[], Path]
    shared_state_lock: AbstractContextManager[Any]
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

    __slots__ = ("_ports", "_instance_nonce", "_list_runs_cache", "_run_scope_index")

    def __init__(self, ports: AgentRuntimeRunLedgerPorts) -> None:
        self._ports = ports
        # Process-local ownership marker. It is deliberately never exposed in
        # public projections; a fresh gateway instance cannot claim an old run.
        self._instance_nonce = secrets.token_hex(16)
        # The desktop snapshot polls this projection frequently.  Keep only
        # the filtered event window for each query and advance it from the
        # append boundary; never retain/parse the complete JSONL in memory.
        self._list_runs_cache: OrderedDict[tuple[Any, ...], dict[str, Any]] = OrderedDict()
        self._run_scope_index: _RunScopeIndex | None = None

    @property
    def log_path(self) -> Path:
        return self._ports.log_path()

    @property
    def shared_state_lock(self) -> AbstractContextManager[Any]:
        return self._ports.shared_state_lock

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
        with self._ports.shared_state_lock:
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
        with self.shared_state_lock:
            try:
                source = self.log_path.open("rb")
            except FileNotFoundError:
                self._run_scope_index = None
                return 0

            continuation_rows: deque[tuple[int, dict[str, Any]]] = deque(maxlen=512)
            with source:
                stat = os.fstat(source.fileno())
                index = _RunScopeIndex.load(self.log_path, source, stat)
                rebuild = index is None
                if index is None:
                    index = _RunScopeIndex(stat)

                def remember_continuation(event: dict[str, Any]) -> None:
                    if isinstance(event.get("continuationEvent"), dict):
                        continuation_rows.append((len(index.entries), event))

                if rebuild or index.size < stat.st_size:
                    index.advance(source, stat, remember_continuation if rebuild else None)
                    index.save(self.log_path)
                self._run_scope_index = index
                if rebuild:
                    # The first scan already parsed these rows. Reuse them on
                    # the next projection. Restarts with an index read lazily.
                    direct_events = list(continuation_rows)
                    self._list_runs_cache[("continuations", "", "", "", 512)] = {
                        "identity": index.identity, "mtime_ns": index.mtime_ns, "offset": index.offset,
                        "events": [row for _, row in direct_events],
                        "start_times": dict(index.start_times), "approval_ids": set(),
                        "direct_events": direct_events, "approval_events": [], "ordinal": len(index.entries),
                    }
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
        """Refresh an established index while the caller owns the state lock."""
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

    def read_events(
        self, *, limit: int = 400, contains: str | None = None,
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
                    if contains is not None and contains not in line:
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
            with self.shared_state_lock, self.log_path.open("rb") as source:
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
                with self.shared_state_lock:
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
        if not session_id or not project_root:
            return
        project = self._ports.normalize_path(project_root)
        seen = set()
        for event in self._exact_run_events(session_id, "", contains=receipt_id or tuple(f'"{name}"' for name in _RUN_BOUNDARIES)):
            event_project = event.get("projectRoot")
            if (event.get("event") not in _RUN_BOUNDARIES or not isinstance(event_project, str)
                    or not event_project or self._ports.normalize_path(event_project) != project):
                continue
            for step in _ensure_list(event.get("steps")):
                if not isinstance(step, dict) or step.get("historical") is True:
                    continue
                identity = step.get("actionId")
                if (not isinstance(identity, str) or not identity or identity in seen
                        or (receipt_id and identity != receipt_id)):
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
        after_sequence: int = 0, limit: int = 200,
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
                      "model", "projectRoot", "createdAt", "updatedAt", "startedAt", "completedAt")
        with self._ports.shared_state_lock:
            timeline_rows, _, _ = self._list_runs_events(
                cache_key=("timeline", session_id, client_turn_id, ""),
                session_id=session_id,
                client_turn_id=client_turn_id,
                project_matches=lambda _value: True,
                event_approval_ids=lambda _event: set(),
                limit=0,
                indexed_approvals=False,
            )
        started_turn_ids = [
            str(row.get("turnId") or "").strip()
            for row in timeline_rows
            if row.get("event") == "runtime_turn_started" and str(row.get("turnId") or "").strip()
        ]
        if started_turn_ids:
            latest_turn_id = started_turn_ids[-1]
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
            if not (previous.get("status") in _COMPLETED_RUN_STATUSES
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
            if event.get("event") == "runtime_turn_cancel_requested" and previous.get("event") in _RUN_BOUNDARIES:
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
        for row in self._exact_run_events(session_id, client_turn_id):
            row_turn_id = str(row.get("turnId") or "").strip()
            if select_latest_turn and row.get("event") == "runtime_turn_started":
                # A newer invocation with a reused client ID owns recovery. Do
                # not resurrect an earlier terminal if this turn is still live
                # or its durable public response was never recorded.
                terminal = None
                current_turn_id = row_turn_id
                continue
            event = row.get("event")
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
                terminal = project_runtime_turn_event(self._ports.redact(_public_event(continuation)))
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
            "messageSummary": self._ports.summarize_text(str(params.get("message") or ""), 240),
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
    ) -> dict[str, Any]:
        session_id = session_id.strip()
        project_root = project_root.strip()
        client_turn_id = client_turn_id.strip()
        normalized_project_root = self._ports.normalize_path(project_root) if project_root else ""

        def project_matches(value: str) -> bool:
            if not normalized_project_root:
                return True
            candidate = str(value or "").strip()
            if not candidate:
                return True
            return self._ports.normalize_path(candidate) == normalized_project_root

        cache_key = (session_id, normalized_project_root, client_turn_id,
                     max(1, min(int(limit), 200)))
        with self._ports.shared_state_lock:
            events, start_times, related_approval_ids = self._list_runs_events(
                cache_key=cache_key,
                session_id=session_id,
                client_turn_id=client_turn_id,
                project_matches=project_matches,
                event_approval_ids=_event_approval_ids,
                limit=max(limit * 8, 100),
                copy_events=not notification_only,
                indexed_approvals=True,
            )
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
            if event.get("event") == "runtime_turn_cancel_requested":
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
                return self._ports.redact(_RuntimeRunOverview.from_run(_public_event(item)).to_public())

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
        if run.get("status") == "blocked" and isinstance(gate.get("reason"), str):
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
        self, *, cache_key: tuple[Any, ...], session_id: str,
        client_turn_id: str, project_matches: Callable[[str], bool],
        event_approval_ids: Callable[[dict[str, Any]], set[str]], limit: int,
        event_matches: Callable[[dict[str, Any]], bool] | None = None,
        raw_line_matches: Callable[[bytes], bool] | None = None,
        copy_events: bool = True,
        indexed_approvals: bool | None = None,
    ) -> tuple[list[dict[str, Any]], dict[tuple[str, str], str], set[str]]:
        """Read one query window once, then consume only appended JSONL rows.

        Follow OpenClaw's logging/log-tail.ts cursor pattern: seek by bytes,
        advance only through complete newlines, and reset on replacement/shrink.
        Unlike a diagnostic tail, timeline paging must retain its full history.
        """
        path = self.log_path
        if not path.exists():
            self._list_runs_cache.pop(cache_key, None)
            return [], {}, set()
        try:
            stat = path.stat()
        except OSError:
            return [], {}, set()
        cached = self._list_runs_cache.get(cache_key)
        identity = (stat.st_dev, stat.st_ino)
        same_identity = bool(cached and cached["identity"] == identity)
        incremental = bool(same_identity and stat.st_size > cached["offset"])
        unchanged = bool(same_identity and stat.st_size == cached["offset"]
                         and stat.st_mtime_ns == cached["mtime_ns"])
        if unchanged:
            self._list_runs_cache.move_to_end(cache_key)
            cached_events = cached["events"]
            events = copy.deepcopy(cached_events) if copy_events else list(cached_events)
            return (events, dict(cached["start_times"]),
                    set(cached["approval_ids"]))
        indexed_session = bool(session_id and indexed_approvals is not None)
        indexed_continuations = (not session_id and cache_key[0] == "continuations"
                                 and not (incremental and "direct_events" in cached))
        if self._run_scope_index is not None and (indexed_session or indexed_continuations):
            try:
                with path.open("rb") as source:
                    index = self._scope_index_for(source)
                    if indexed_session:
                        events, approval_ids = index.select(
                            source, session_id=session_id, client_turn_id=client_turn_id,
                            project_matches=project_matches, limit=limit, include_approvals=indexed_approvals,
                        )
                    else:
                        direct = [(row.offset, index.event_at(source, row)) for row in index.continuations[-limit:]]
                        events = [event for _, event in direct]
                        approval_ids = set()
            except (OSError, ValueError, RecursionError):
                self._run_scope_index = None
            else:
                self._list_runs_cache[cache_key] = {
                    "identity": index.identity, "mtime_ns": index.mtime_ns, "offset": index.offset,
                    "events": events, "start_times": dict(index.start_times), "approval_ids": approval_ids,
                }
                if indexed_continuations:
                    self._list_runs_cache[cache_key].update(
                        direct_events=direct, approval_events=[], ordinal=index.offset,
                    )
                self._list_runs_cache.move_to_end(cache_key)
                while len(self._list_runs_cache) > 32:
                    self._list_runs_cache.popitem(last=False)
                return (copy.deepcopy(events) if copy_events else list(events),
                        dict(index.start_times), set(approval_ids))
        if incremental and "direct_events" in cached:
            self._list_runs_cache.move_to_end(cache_key)
            offset = cached["offset"]
            direct_events = deque(cached["direct_events"], maxlen=limit or None)
            approval_events = list(cached["approval_events"])
            start_times = dict(cached["start_times"])
            approval_ids = set(cached["approval_ids"])
            ordinal = int(cached["ordinal"])
        else:
            offset, start_times = 0, {}
            direct_events, approval_events, approval_ids, ordinal = deque(maxlen=limit or None), [], set(), 0
        try:
            with path.open("rb") as source:
                source.seek(offset)
                pending = b""
                remaining = stat.st_size - offset
                while remaining > 0:
                    chunk = source.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    pending += chunk
                    lines = pending.split(b"\n")
                    pending = lines.pop()
                    for line_bytes in lines:
                        ordinal += 1
                        if raw_line_matches is not None and not raw_line_matches(line_bytes):
                            continue
                        try:
                            event = json.loads(line_bytes.decode("utf-8", errors="replace"))
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(event, dict):
                            continue
                        if (event.get("event") == "runtime_turn_started"
                                and event.get("sessionId") and event.get("turnId")
                                and event.get("createdAt")):
                            start_times[(str(event["sessionId"]), str(event["turnId"]))] = str(event["createdAt"])
                        direct = ((event_matches is None or event_matches(event))
                                  and (not session_id or event.get("sessionId") == session_id)
                                  and (not client_turn_id or event.get("clientTurnId") == client_turn_id)
                                  and project_matches(str(event.get("projectRoot") or "")))
                        event_ids = event_approval_ids(event)
                        if session_id and event.get("sessionId") == session_id:
                            # Approval association is session-wide, even
                            # when this query targets another client turn.
                            approval_ids.update(event_ids)
                        if direct:
                            direct_events.append((ordinal, event))
                        if ((session_id or client_turn_id or cache_key[1]) and event_ids and not direct
                                and (not client_turn_id or event.get("clientTurnId") == client_turn_id)
                                and project_matches(str(event.get("projectRoot") or ""))):
                            approval_events.append((ordinal, event))
                new_offset = source.tell() - len(pending)
        except OSError:
            return [], {}, set()
        if session_id or client_turn_id or cache_key[1]:
            related = [row for row in approval_events
                       if approval_ids.intersection(event_approval_ids(row[1]))]
            ordered = sorted(list(direct_events) + related, key=lambda item: item[0])
            events = [row for _, row in ordered[-limit:]]
        else:
            events = [row for _, row in list(direct_events)[-limit:]]
        self._list_runs_cache[cache_key] = {
            "identity": identity, "mtime_ns": stat.st_mtime_ns, "offset": new_offset,
            # Parsed rows are private to the cache until returned. Keep one
            # event graph instead of deep-copying the large timelines twice.
            "events": events, "start_times": dict(start_times),
            "approval_ids": set(approval_ids), "direct_events": list(direct_events),
            "approval_events": approval_events, "ordinal": ordinal,
        }
        self._list_runs_cache.move_to_end(cache_key)
        while len(self._list_runs_cache) > 32:
            self._list_runs_cache.popitem(last=False)
        return (copy.deepcopy(events) if copy_events else list(events),
                dict(start_times), set(approval_ids))

    def list_runtime_continuations(self, *, limit: int = 64) -> list[dict[str, Any]]:
        """Return bounded durable chat projections for reconnect replay."""

        # Recovery is an explicit startup lifecycle step. Ordinary dashboard
        # polling must remain read-only and must not scan/rewrite the ledger.
        # Reuse the byte-cursor reader so repeated continuation projections do
        # not rescan the complete JSONL file.
        with self._ports.shared_state_lock:
            continuation_window = 512 if int(limit) <= 64 else max(int(limit) * 8, 100)
            events, start_times, _ = self._list_runs_events(
                cache_key=("continuations", "", "", "", continuation_window),
                session_id="",
                client_turn_id="",
                project_matches=lambda _value: True,
                event_approval_ids=lambda event: set(),
                limit=continuation_window,
                event_matches=lambda event: isinstance(event.get("continuationEvent"), dict),
                raw_line_matches=lambda line: (
                    b'"continuationEvent"' in line or b'"runtime_turn_started"' in line
                ),
                # This consumer builds a detached public projection and never
                # mutates the cached raw rows or their nested timeline data.
                copy_events=False,
            )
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
            if (event.get("event") == "runtime_turn_journey_receipt_issued"
                    and not continuation.get("completedAt")
                    and previous.get("turnId") == turn_id
                    and previous.get("completedAt")):
                continuation["completedAt"] = previous["completedAt"]
            by_key[key] = self._ports.redact(public_runtime_payload(continuation))
        selected = order[-max(1, min(int(limit), 200)) :]
        return [by_key[key] for key in selected]

    def shell_continuation_states(self, *, limit: int = 200) -> list[dict[str, Any]]:
        """Return latest Shell state by indexed byte locations, without loading JSONL history."""

        with self.shared_state_lock:
            return self._read_shell_continuation_states_locked(limit=limit)

    def _read_shell_continuation_states_locked(
        self, *, limit: int = 0, session_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Decode only requested latest rows; the index owns offsets, never the returned dictionaries."""
        try:
            with self.log_path.open("rb") as source:
                index = self._scope_index_for(source)
                if index is None:
                    stat = os.fstat(source.fileno())
                    index = _RunScopeIndex(stat)
                    index.advance(source, stat)
                    self._run_scope_index = index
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
        with self._ports.shared_state_lock:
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
        with self._ports.shared_state_lock:
            current = self._latest_shell_continuation_locked(session_id)
            if current is None or current.get("shellContinuationState") != "pending":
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

    def _finish_shell_continuation(
        self,
        shell_session_id: str,
        state: str,
        *,
        reason: str = "",
    ) -> bool:
        session_id = str(shell_session_id or "").strip()[:100]
        if not session_id or state not in {"delivered", "interrupted"}:
            return False
        with self._ports.shared_state_lock:
            current = self._latest_shell_continuation_locked(session_id)
            if current is None or current.get("shellContinuationState") != "dispatching":
                return False
            self._append_shell_continuation_state_locked(current, state, reason=reason)
        return True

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
            "computerUseRequested": bool(params.get("_computerUseRequested")),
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
        plan_outcome, _plan_label = classify_runtime_plan_outcome(top_plan)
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
        reported_reads = reported_read_action_ids(top_plan)
        shell_error = _ensure_dict(_ensure_dict(_ensure_dict(shell_payload).get("outcome")).get("error"))
        reported_shell_rejection = (
            top_plan.get("nextStep") == "done" and _ensure_dict(top_plan.get("task")).get("status") == "completed"
            and shell_error.get("code") in SHELL_PREFLIGHT_REJECTION_CODES
        )
        payloads = [
            _ensure_dict(payload)
            for payload in (shell_payload, skill_payload, write_payload)
            if isinstance(payload, dict)
            and not (payload is shell_payload and reported_shell_rejection)
            and not (payload is skill_payload and (reported_preview or str(payload.get("actionId") or "") in reported_reads))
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
        if plan_outcome == "failed":
            return "failed"
        if reported_preview:
            return "completed"
        if plan_outcome == "parked":
            return "blocked"
        return "completed"
