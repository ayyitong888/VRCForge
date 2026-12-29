"""Durable, scope-bound questions between an Agent run and its user.

The service owns only the Question JSONL projection.  It opens no listener,
process, or external connection.  Its one app-lifetime file/lock dependency,
scope rules, and optional Goal continuation are supplied as narrow typed ports
by the composition root.
"""

from __future__ import annotations
from copy import deepcopy

import json
import hashlib
import os
import secrets
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO, Callable, Mapping, Protocol
from agent_runtime_turn_identity import dispatch_turn_id
from backend.tasks import visual_feedback
from backend.tasks.question_guidance import QUESTION_TECHNICAL_DELEGATION_INSTRUCTION
from ledger_archive import (
    LEDGER_ARCHIVE_RETENTION_DAYS,
    archive_jsonl_ledger,
    iter_archived_jsonl_records,
    record_timestamp,
)


AGENT_QUESTION_SCHEMA = "vrcforge.agent_question.v1"
AGENT_QUESTION_MAX_ITEMS = 60
QUESTION_KINDS = frozenset({"decision", "visual_checkpoint"})
_PRIVATE_QUESTION_FIELDS = frozenset({"runtimeTaskSeed", "runtimeSessionId", "runtimeClientTurnId", "runtimeTaskId", "runtimeContinuesParent", "runtimeNativeSkipBinding"})
_ACTIVE_CONTINUATIONS = frozenset({"queued", "claimed", "running", "cancelling"})
_HISTORY_SEED_FIELDS = (
    "agentName", "sessionId", "projectRoot", "clientTurnId", "turnId", "usageParentTurnId",
    "requestedTool", "acceptanceGoalId", "parentChatId", "_nativeCallId", "_toolLoopPause",
)
_QUESTION_CHECKPOINT_VERSION = 1
RUNTIME_TOOL_LOOP_SOURCE = "runtime_tool_loop"
ASK_USER_USAGE_INSTRUCTION = (
    "Use ask_user for a missing fact, preference, or decision only the user can supply and that changes the next step. "
    "Before asking, check the user's instructions and current evidence, and use the relevant tools to resolve factual uncertainty. "
    + QUESTION_TECHNICAL_DELEGATION_INSTRUCTION +
    "If the user gives you a criterion, apply it yourself. For example, capture and inspect current screenshots to identify clipping "
    "before asking which outfit needs adjustment. Continue once the evidence resolves the choice. "
    "Ask only about what remains unresolved and requires the user's input, and keep doing independent work when possible. "
    "If some work is independent, set blocking=false and take the next independent action as soon as the question is posted. "
    "Wait for the answer before doing anything that depends on it. Use blocking=true when the answer is required for further progress. "
    "Example: ask which color they prefer while checking the existing material setup. Apply the chosen texture after they reply. "
)
CALL_USER_USAGE_INSTRUCTION = (
    "Use call_user as an exceptional human handoff for a specific action or judgment the user must perform. "
    "Example: ask the user to inspect the screenshot and confirm whether the fitted outfit is acceptable. "
    "First inspect current evidence and relevant supported tools, "
    "and identify the specific capability or permission gap requiring a human action or judgment. "
    + QUESTION_TECHNICAL_DELEGATION_INSTRUCTION +
    "A failed tool call alone does not establish this gap. Do not use call_user for routine technical checks, "
    "untested UI guesses, progress acknowledgments, or work the agent can complete. "
    "Before requesting clicks, confirm the requested control and action exist; do not invent UI instructions. "
    "Consolidate the same unresolved issue into one pending request rather than repeatedly interrupting. "
    "At the requested review point or final delivery, show the actual result in Unity or a current screenshot. Do not request acceptance for routine intermediate adjustments. "
    "Continue dependent work when the user accepts. If a position needs adjustment, use vrcforge_select_scene_object to select the exact movable object in Unity, then hand it to the user. "
    "Pause edits to that target while the user adjusts it. On handback, read the current transform and bindings, preserve the user adjustment, and finish the remaining approved work and review. "
    "For manual actions only, fill completedWork with the work actually finished, "
    "userAction with what the user must do, and afterUserAction with what you will do when they respond. "
    "For a decision or visual review that permits independent work, set blocking=false and continue that work unless the user asked you to wait. "
    "Existing approval and checkpoint requirements remain authoritative. "
)
QUESTION_CONFIRMATION_INSTRUCTION = (
    "If a tool already created a pending confirmation, reuse the existing confirmation card. "
    "A skippedQuestions receipt in host runtime context means the user skipped that question. Leave work that depends on its answer unresolved, continue independent work, and ask again only if the user reopens it or new facts require a distinct decision. "
    "Use the browser confirmation flow for age checks, cookie choices, or account authorization, and the dedicated approval flow for supervised Unity writes. "
)
QUESTION_LANGUAGE_INSTRUCTION = (
    "For both ask_user and call_user, write the heading, question and choices in the user's language, using everyday language. "
    "Start with what you found and why the user's help is needed. Ask for one concrete decision or action. "
    "Say what accepting or declining would do in this situation. Name the website or object and the specific change, permission, or data involved. "
    "For a manual action, use short numbered steps: where to click, what to change, important limits, and how to report the result. "
    "Keep exact visible names needed to find an object, component or button; explain unavoidable technical terms beside them. "
    "Leave API names, internal IDs, diagnostic details and the agent's verification plan out of the question. "
    "Use short, specific choices such as 'Use the green texture' and 'Keep the current texture' instead of a bare 'Yes' or 'No'. Include an unsure choice when relevant. "
    "For visual_checkpoint, ask one short question about the pictures. Omit the handoff summary. Use explicit pass and fail resolutions. "
    "A submitted reply closes that question. Only pass grants visual acceptance; follow up only when there is a new decision to make. "
)
QUESTION_INPUT_SCHEMA = {
    "type": "object", "required": ["question"], "additionalProperties": True,
    "properties": {
        "blocking": {"type": "boolean", "default": True, "description": "Set false to continue independent work during a decision or visual review. Dependent work waits. Set true when no independent work remains or the user asked to wait. Goal acceptance always blocks."},
        "header": {"type": "string", "maxLength": 120, "description": "A short heading in the user's language describing the help needed, without technical jargon."},
        "kind": {"type": "string", "enum": ["decision", "visual_checkpoint"],
                 "description": "Use decision for user input or visual_checkpoint to request the user's visual acceptance."},
        "rechecksQuestionId": {"type": "string", "maxLength": 180,
                               "description": "For a visual_checkpoint only, identify the earlier unaccepted visual checkpoint for the same issue. Use only when showing a new result for that issue."},
        "visualEvidenceTarget": {"type": "string", "maxLength": 500,
                                 "description": "For a visual_checkpoint, the exact Unity hierarchy path of the disputed object as shown by the observation receipts."},
        "reviewedActionIds": {"type": "array", "maxItems": 12, "items": {"type": "string"},
                               "description": "For a visual_checkpoint, cite the actual observation action IDs being shown, when available."},
        "reviewedCaptureIds": {"type": "array", "maxItems": 32, "items": {"type": "string"},
                              "description": "Exact capture IDs to show, including an earlier comparison frame or a specific view from a repeated or multi-view capture."},
        "modelReview": {"type": "string", "enum": ["settled_normal_clear", "needs_adjustment"],
                        "description": "For runtime observation acceptance, only after inspecting the actual images and mesh, "
                                       "confirm a settled target, normal visibility and no known issues with settled_normal_clear. "
                                       "Cite reviewedCaptureIds as jobId:fileIndex from one observation run, visualEvidenceTarget "
                                       "as the avatar path and reviewedTodoIds. Use a decision instead if adjustment is needed."},
        "reviewedTodoIds": {"type": "array", "maxItems": 16, "uniqueItems": True,
                            "items": {"type": "string", "minLength": 1, "maxLength": 120},
                            "description": "For a visual_checkpoint, identify the current conversation's TODO items whose result the user is being asked to review."},
        "question": {
            "type": "string", "minLength": 1, "maxLength": 1000,
            "description": QUESTION_LANGUAGE_INSTRUCTION + "Put alternatives in options, not in a long diagnosis here.",
        },
        "options": {
            "type": "array",
            "description": "Two or more distinct choices in everyday language, recommended first. Describe what the user chooses or has observed. Omit only for an open-ended question; a custom reply is always available.",
            "items": {"anyOf": [
                {"type": "string", "minLength": 1, "maxLength": 160},
                {"type": "object", "required": ["label"], "properties": {
                    "id": {"type": "string", "maxLength": 120},
                    "label": {"type": "string", "minLength": 1, "maxLength": 160, "description": "A short answer in everyday language, such as completed, could not find the button, or unsure; no implementation jargon."},
                    "description": {"type": "string", "maxLength": 500, "description": "If needed, explain the consequence of this choice in the user's language; omit diagnostic details."},
                    "value": {"type": "string", "maxLength": 500},
                    "resolution": {"type": "string", "enum": ["pass", "fail", "uncertain", "later"], "description": "For visual_checkpoint options only, bind this choice to its explicit gate result."},
                }},
            ]},
        },
    },
}
_CALL_USER_SUMMARY_LIMIT = 1000
_CALL_USER_SUMMARY_DESCRIPTIONS = {
    "completedWork": "State what the Agent finished and verified before handing off. Say what is known if work is still incomplete.",
    "userAction": "Give the concrete action or judgment the user must perform, using exact names of visible controls when relevant.",
    "afterUserAction": "Explain what the Agent will read back, verify or continue after the user responds.",
}
CALL_USER_INPUT_SCHEMA = {
    **QUESTION_INPUT_SCHEMA,
    "if": {"required": ["kind"], "properties": {"kind": {"const": "visual_checkpoint"}}},
    "else": {"required": list(_CALL_USER_SUMMARY_DESCRIPTIONS)},
    "properties": {
        **QUESTION_INPUT_SCHEMA["properties"],
        **{field: {
            "type": "string", "minLength": 1, "maxLength": _CALL_USER_SUMMARY_LIMIT, "pattern": r"\S",
            "description": description + " Use the user's language.",
        } for field, description in _CALL_USER_SUMMARY_DESCRIPTIONS.items()},
    },
}


def project_user_action_summary(value: object) -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    summary = {}
    for field in _CALL_USER_SUMMARY_DESCRIPTIONS:
        text = value.get(field)
        if not isinstance(text, str) or not 0 < len(text.strip()) <= _CALL_USER_SUMMARY_LIMIT:
            return {}
        summary[field] = text.strip()
    return summary


class AgentQuestionServiceError(RuntimeError):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


class LockPort(Protocol):
    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool: ...

    def release(self) -> None: ...


@dataclass(frozen=True, slots=True)
class AgentQuestionPersistencePorts:
    """The one app-owned JSONL target and existing durable-state lock."""

    log_path: Callable[[], Path]
    shared_state_lock: LockPort
    redact: Callable[[object], object]


@dataclass(frozen=True, slots=True)
class AgentQuestionScopePorts:
    """Existing scope and privacy rules, kept out of persistence mechanics."""

    normalize_path: Callable[[str], str]
    summarize: Callable[[str, int], str]
    redact_goal_persistence: Callable[[object], object]


@dataclass(frozen=True, slots=True)
class GoalQuestionResolutionPort:
    """Resolve an answered Question into an already-owned Goal delivery."""

    resolve: Callable[[str, str], Mapping[str, object] | None]
    skip: Callable[[str], Mapping[str, object] | None] | None = None


@dataclass(frozen=True, slots=True)
class RuntimeQuestionResolutionPort:
    """Return an answered foreground Question to its owning runtime task."""

    resolve: Callable[[str, Mapping[str, object], str], Mapping[str, object] | None]
    interrupt: Callable[[str, Mapping[str, object], str], object] | None = None
    settle_skip: Callable[[Mapping[str, object]], object] | None = None
    accept_visual: Callable[[Mapping[str, object]], object] | None = None
    pending_visual: Callable[[Mapping[str, object]], object] | None = None
    separate_user_message: bool = False
    accepted_reviews: Callable[[str, str], set[tuple[str, str]]] | None = None
    review_captures: Callable[[Mapping[str, object]], dict[str, object]] | None = None
    review_current: Callable[[Mapping[str, object]], bool] | None = None


class AgentQuestionPersistence:
    """Append/read one app-owned Question JSONL without broad host access."""

    def __init__(self, ports: AgentQuestionPersistencePorts) -> None:
        self._ports = ports
        self._projection_file: tuple[Path, int, int, int, int] | None = None
        self._projection_offset = 0
        self._projection_boundary = b""
        self._questions: dict[str, dict[str, object]] = {}
        self._answered: set[str] = set()
        self._seed_offsets: dict[str, tuple[int, int]] = {}
        self._uncommitted_tail: dict[str, object] | None = None

    @property
    def log_path(self) -> Path:
        return Path(self._ports.log_path())

    @property
    def shared_state_lock(self) -> LockPort:
        return self._ports.shared_state_lock

    def redact(self, value: object) -> object:
        return self._ports.redact(value)

    def append(self, event: Mapping[str, object]) -> dict[str, object]:
        payload = dict(event)
        seed = payload.get("runtimeTaskSeed")
        conversation = seed.get("_nativeConversation") if isinstance(seed, Mapping) else None
        if isinstance(conversation, Mapping):
            # The private replay was always preserved verbatim. Keep its large
            # payload out of the redaction walk before putting it on disk.
            payload["runtimeTaskSeed"] = {key: value for key, value in seed.items() if key != "_nativeConversation"}
        row = self._ports.redact(
            {
                "schema": AGENT_QUESTION_SCHEMA,
                "id": f"evt_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}_{secrets.token_hex(3)}",
                "createdAt": _utc_now_iso(),
                "updatedAt": _utc_now_iso(),
                **payload,
            }
        )
        if not isinstance(row, dict):
            raise OSError("Question storage redaction did not return an object.")
        # This file also owns pending runtime continuations. Preserve their
        # private replay; public question projections remove the entire seed.
        if isinstance(conversation, Mapping):
            row["runtimeTaskSeed"]["_nativeConversation"] = deepcopy(conversation)
        with _locked(self._ports.shared_state_lock):
            path = self.log_path
            path.parent.mkdir(parents=True, exist_ok=True)
            self._ensure_append_boundary_locked(path)
            with path.open("a", encoding="utf-8") as log_file:
                log_file.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
                log_file.flush()
                os.fsync(log_file.fileno())
        return row

    def read(self) -> list[dict[str, object]]:
        with _locked(self._ports.shared_state_lock):
            path = self.log_path
            if not path.exists():
                return []
            try:
                lines = path.read_bytes().splitlines()
            except OSError:
                return []
        events: list[dict[str, object]] = []
        for raw_line in lines:
            try:
                decoded = raw_line.decode("utf-8")
                payload = json.loads(decoded)
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if isinstance(payload, dict):
                events.append(payload)
        return events

    def project(self, *, include_answered: bool) -> dict[str, dict[str, object]]:
        """Fold only new durable records into the latest state of each question."""
        with _locked(self._ports.shared_state_lock):
            path = self.log_path
            try:
                stat = path.stat()
                file_state = (path, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
                if self._projection_file != file_state:
                    self._advance_projection(path, file_state)
            except OSError:
                self._projection_file = None
                self._projection_offset = 0
                self._projection_boundary = b""
                self._questions = {}
                self._answered = set()
                self._seed_offsets = {}
                self._uncommitted_tail = None
                return {}
            questions = self._questions.copy()
            answered = self._answered
            if self._uncommitted_tail is not None:
                answered = answered.copy()
                self._apply_event(self._uncommitted_tail, questions, answered)
            if include_answered:
                return questions
            return {
                question_id: item for question_id, item in questions.items()
                if question_id not in answered and str(item.get("status") or "") == "pending"
            }

    @property
    def projection_revision(self):
        return self._projection_file

    def _advance_projection(self, path: Path, file_state: tuple[Path, int, int, int, int]) -> None:
        size = file_state[3]
        tail = None
        with path.open("rb") as source:
            previous = self._projection_file
            if (previous is not None and file_state[:3] == previous[:3] and size > previous[3]
                    and self._boundary_at(source, self._projection_offset) == self._projection_boundary):
                questions, answered, seed_offsets, offset, boundary = (
                    self._questions.copy(), self._answered.copy(), self._seed_offsets.copy(), self._projection_offset,
                    self._projection_boundary,
                )
            else:
                questions, answered, seed_offsets, offset, boundary = self._load_checkpoint(path, file_state, source)
            checkpoint_hit = offset == size and offset != 0
            source.seek(offset)
            while offset < size and (raw_line := source.readline(size - offset)):
                # Older logs can end with a valid record lacking a newline.
                # Show it now but retry that byte range when more data arrives.
                for line in raw_line.splitlines(keepends=True):
                    complete = line.endswith((b"\n", b"\r"))
                    try:
                        event = json.loads(line.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        event = None
                    if isinstance(event, dict):
                        if complete:
                            question_id, keeps_seed = self._apply_event(event, questions, answered)
                            if question_id:
                                if not keeps_seed:
                                    seed_offsets.pop(question_id, None)
                                elif isinstance(event.get("runtimeTaskSeed"), dict):
                                    seed_offsets[question_id] = offset, len(line)
                        else:
                            tail = event
                    if complete:
                        offset += len(line)
            if not checkpoint_hit:
                boundary = self._boundary_at(source, offset)
        self._questions, self._answered = questions, answered
        self._seed_offsets = seed_offsets
        self._uncommitted_tail = tail
        self._projection_offset = offset
        self._projection_boundary = boundary
        self._projection_file = file_state
        if offset == size and not checkpoint_hit:
            self._save_checkpoint(path, file_state)

    def archive_old_records(
        self,
        *,
        retention_days: int = LEDGER_ARCHIVE_RETENTION_DAYS,
        now: datetime | None = None,
        force: bool = False,
    ) -> dict[str, object]:
        """Losslessly archive settled questions older than ``retention_days``."""
        with _locked(self._ports.shared_state_lock):
            path = self.log_path
            if not path.is_file():
                return {"ok": True, "archived": False, "reason": "missing", "archivedCount": 0, "keptCount": 0}
            # Inspect active/pending/recent question IDs before archiving any row.
            all_questions = self.project(include_answered=True)
            now_utc = now if now is not None else datetime.now(timezone.utc)
            if now_utc.tzinfo is None:
                now_utc = now_utc.replace(tzinfo=timezone.utc)
            cutoff_ts = now_utc.timestamp() - max(1, int(retention_days)) * 86400.0
            protected_ids: set[str] = set()
            for q_id, item in all_questions.items():
                status = str(item.get("status") or "").strip()
                if q_id not in self._answered or status == "pending":
                    protected_ids.add(q_id)
                    continue
                if item.get("runtimeContinuationStatus") in _ACTIVE_CONTINUATIONS:
                    protected_ids.add(q_id)
                    continue
                ts = record_timestamp(item, "updatedAt", "answeredAt", "createdAt")
                if ts is None or ts.timestamp() >= cutoff_ts:
                    protected_ids.add(q_id)

            receipt = archive_jsonl_ledger(
                path,
                keep_predicate=lambda record: str(record.get("questionId") or "").strip() in protected_ids,
                retention_days=retention_days,
                now=now_utc,
                force=force,
            )
            if receipt.get("archived"):
                self._projection_file = None
                self._projection_offset = 0
                self._projection_boundary = b""
                self._questions = {}
                self._answered = set()
                self._seed_offsets = {}
                self._uncommitted_tail = None
                try:
                    self._checkpoint_path(path).unlink(missing_ok=True)
                except OSError:
                    pass
            return receipt

    @staticmethod
    def _boundary_at(source: BinaryIO, offset: int) -> bytes:
        length = min(64, offset)
        source.seek(offset - length)
        return source.read(length)

    @staticmethod
    def _checkpoint_path(path: Path) -> Path:
        return path.with_suffix(".projection.json")

    def _load_checkpoint(
        self, path: Path, file_state: tuple[Path, int, int, int, int], source: BinaryIO,
    ) -> tuple[dict[str, dict[str, object]], set[str], dict[str, tuple[int, int]], int, bytes]:
        try:
            with self._checkpoint_path(path).open(encoding="utf-8") as saved:
                data = json.load(saved)
            dev, ino, offset, mtime = data["file"]
            if (data["version"] != _QUESTION_CHECKPOINT_VERSION or (dev, ino) != file_state[1:3]
                    or not 0 <= offset <= file_state[3]
                    or (offset == file_state[3] and mtime != file_state[4])):
                return {}, set(), {}, 0, b""
            boundary = self._boundary_at(source, offset)
            if boundary.hex() != data["boundary"]:
                return {}, set(), {}, 0, b""
            questions = data["questions"]
            if not isinstance(questions, dict) or not all(isinstance(row, dict) for row in questions.values()):
                return {}, set(), {}, 0, b""
            seed_offsets = {}
            for question_id, (seed_offset, seed_length) in data["seedOffsets"].items():
                if not (0 <= seed_offset < seed_offset + seed_length <= offset):
                    return {}, set(), {}, 0, b""
                source.seek(seed_offset)
                event = json.loads(source.read(seed_length))
                if str(event.get("questionId") or "").strip() != question_id or not isinstance(event.get("runtimeTaskSeed"), dict):
                    return {}, set(), {}, 0, b""
                questions[question_id]["runtimeTaskSeed"] = event["runtimeTaskSeed"]
                seed_offsets[question_id] = seed_offset, seed_length
            return questions, set(data["answered"]), seed_offsets, offset, boundary
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            # The journal is authoritative even when its optional cache is lost.
            return {}, set(), {}, 0, b""

    def _save_checkpoint(self, path: Path, file_state: tuple[Path, int, int, int, int]) -> None:
        data = {
            "version": _QUESTION_CHECKPOINT_VERSION,
            "file": file_state[1:],
            "boundary": self._projection_boundary.hex(),
            "questions": {
                question_id: ({key: value for key, value in row.items() if key != "runtimeTaskSeed"}
                              if question_id in self._seed_offsets else row)
                for question_id, row in self._questions.items()
            },
            "answered": sorted(self._answered),
            "seedOffsets": self._seed_offsets,
        }
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as saved:
                temporary = Path(saved.name)
                json.dump(data, saved, ensure_ascii=False, separators=(",", ":"))
            os.replace(temporary, self._checkpoint_path(path))
            temporary = None
        except OSError:
            pass
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass

    @staticmethod
    def _needs_runtime_seed(question: Mapping[str, object]) -> bool:
        return question.get("status") != "cancelled" and (
            (question.get("status") == "pending" and question.get("sourceTool") != RUNTIME_TOOL_LOOP_SOURCE)
            or question.get("runtimeContinuationStatus") in _ACTIVE_CONTINUATIONS
        )

    @staticmethod
    def _apply_event(event: dict[str, object], questions: dict[str, dict[str, object]], answered: set[str]) -> tuple[str, bool]:
        question_id = str(event.get("questionId") or "").strip()
        if not question_id:
            return "", False
        if str(event.get("status") or "") in {"answered", "cancelled"} or event.get("event") == "question_answered":
            answered.add(question_id)
        previous = questions.get(question_id, {})
        merged = {
            **previous,
            **event,
            "id": question_id,
            "questionId": question_id,
            "createdAt": previous.get("createdAt") or event.get("createdAt"),
            "updatedAt": event.get("updatedAt") or event.get("createdAt") or previous.get("updatedAt"),
        }
        if event.get("event") == "question_answered":
            merged["answeredAt"] = event.get("createdAt") or event.get("updatedAt")
        seed = event.get("runtimeTaskSeed")
        if isinstance(seed, Mapping) and seed.get("usageParentTurnId"):
            # Older event logs recorded the task root on resumed turns.
            merged["originTurnId"] = dispatch_turn_id(seed)
        for field in ("options", "question", "header"):
            if not event.get(field) and previous.get(field):
                merged[field] = previous[field]
        if observations := merged.pop("previousObservations", ()):
            reviewed = merged.get("reviewedActionIds", ())
            merged.setdefault("reviewedVisualActionIds", list(dict.fromkeys(
                row["actionId"] for row in observations if row.get("actionId") in reviewed
                and (row.get("previewAvailable") or row.get("auditQuestion"))
            )))
        merged_seed = merged.get("runtimeTaskSeed")
        keeps_seed = isinstance(merged_seed, Mapping) and AgentQuestionPersistence._needs_runtime_seed(merged)
        if isinstance(merged_seed, Mapping) and not keeps_seed:
            # Closed records retain only what ownership, skip receipts and an
            # idempotent visual-acceptance callback still consult.
            history_seed = {key: merged_seed[key] for key in _HISTORY_SEED_FIELDS if key in merged_seed}
            if merged.get("kind") == "visual_checkpoint":
                history_seed.update({key: merged_seed[key] for key in (
                    "requestedArguments", "managedVisualCaptureActionIds",
                ) if key in merged_seed})
            if merged.get("selectedOptionId") == "skip" and isinstance(conversation := merged_seed.get("_nativeConversation"), Mapping):
                merged["runtimeNativeSkipBinding"] = conversation.get("binding")
            merged["runtimeTaskSeed"] = history_seed
        questions[question_id] = merged
        return question_id, keeps_seed

    @staticmethod
    def _ensure_append_boundary_locked(path: Path) -> None:
        try:
            if not path.exists() or path.stat().st_size == 0:
                return
            with path.open("r+b") as handle:
                handle.seek(-1, os.SEEK_END)
                if handle.read(1) not in {b"\n", b"\r"}:
                    handle.seek(0, os.SEEK_END)
                    handle.write(b"\n")
                    handle.flush()
                    os.fsync(handle.fileno())
        except OSError:
            # The authoritative append immediately after this helper must
            # surface its own failure rather than losing that error here.
            return


class AgentQuestionService:
    """Create, answer, list and project Questions with exact scope checks."""

    def __init__(
        self,
        persistence: AgentQuestionPersistence,
        scope: AgentQuestionScopePorts,
        goal_resolution: GoalQuestionResolutionPort,
        runtime_resolution: RuntimeQuestionResolutionPort | None = None,
    ) -> None:
        self._persistence = persistence
        self._scope = scope
        self._goal_resolution = goal_resolution
        self._runtime_resolution = runtime_resolution
        self._visual_revision = None
        self._visual_acceptances = ()

    def bind_runtime_resolution(self, resolution: RuntimeQuestionResolutionPort) -> None:
        self._runtime_resolution = resolution

    @property
    def log_path(self) -> Path:
        return self._persistence.log_path

    def create(self, params: Mapping[str, object] | None = None) -> dict[str, object]:
        values = dict(params or {})
        source_tool = str(values.get("sourceTool") or values.get("source_tool") or "").strip().lower()
        kind = str(values.get("kind") or values.get("questionKind") or "decision").strip().lower()
        action_summary = {}
        if source_tool == "call_user" and kind != "visual_checkpoint":
            for field in _CALL_USER_SUMMARY_DESCRIPTIONS:
                value = values.get(field)
                if not isinstance(value, str) or not value.strip():
                    raise AgentQuestionServiceError(f"call_user requires a nonblank {field}.", status_code=400)
                action_summary[field] = _question_text(value, field, _CALL_USER_SUMMARY_LIMIT)
        runtime_seed = values.get("_runtimeTaskSeed")
        tool_loop_pause = (
            source_tool == RUNTIME_TOOL_LOOP_SOURCE
            and isinstance(runtime_seed, Mapping)
            and runtime_seed.get("_toolLoopPause") is True
        )
        if source_tool == RUNTIME_TOOL_LOOP_SOURCE and not tool_loop_pause:
            raise AgentQuestionServiceError("Runtime tool-loop Questions require an owned pause seed.", status_code=403)
        if kind not in QUESTION_KINDS:
            raise AgentQuestionServiceError("Unsupported Question kind.", status_code=400)
        question = _question_text(values.get("question") or values.get("prompt"), "question", 1000)
        if not question:
            raise AgentQuestionServiceError("Question is required.", status_code=400)
        raw_options = _as_list(values.get("options") or values.get("choices")) or (
            visual_feedback.DEFAULT_REVIEW_CHOICES if kind == "visual_checkpoint" else ())
        options: list[dict[str, str]] = []
        for index, option in enumerate(raw_options):
            if isinstance(option, str):
                label = _question_text(option, "option.label", 160)
                value = label
                description = ""
                option_id = f"option-{index + 1}"
                resolution = ""
            elif isinstance(option, Mapping):
                label = _question_text(option.get("label") or option.get("value"), "option.label", 160)
                value = _question_text(option.get("value") or label, "option.value", 500)
                description = _question_text(option.get("description"), "option.description", 500)
                option_id = _question_text(option.get("id") or f"option-{index + 1}", "option.id", 120)
                resolution = str(option.get("resolution") or "").strip().lower()
                if resolution and resolution not in visual_feedback.VISUAL_RESOLUTIONS:
                    raise AgentQuestionServiceError("Unsupported visual checkpoint option resolution.", status_code=400)
            else:
                continue
            if label:
                normalized_option = {"id": option_id, "label": label, "value": value, "description": description}
                if resolution and kind == "visual_checkpoint":
                    normalized_option["resolution"] = resolution
                options.append(normalized_option)
        if len(options) == 1:
            raise AgentQuestionServiceError("Question choices require at least two options.", status_code=400)
        project_root = self._scope_text(values, "projectRoot", "project_root", "projectPath")
        session_id = self._scope_text(values, "sessionId", "session_id")
        goal_delivery_id = str(values.get("goalDeliveryId") or values.get("goal_delivery_id") or "").strip()
        goal_review = kind == "visual_checkpoint" and isinstance(runtime_seed, Mapping) and runtime_seed.get("acceptanceGoalId")
        blocking = values.get("blocking") is not False or bool(goal_delivery_id or goal_review)
        if tool_loop_pause:
            option_ids = {option["id"] for option in options}
            if (kind != "decision" or not blocking or goal_delivery_id
                    or len(options) != 2 or option_ids != {"continue", "stop"}):
                raise AgentQuestionServiceError(
                    "Runtime tool-loop Questions require a blocking continue/stop decision.", status_code=400,
                )
        question_id = f"question_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}_{secrets.token_hex(3)}"
        event: dict[str, object] = {
            "event": "question_created",
            "status": "pending",
            "questionId": question_id,
            "kind": kind,
            "header": _question_text(values.get("header"), "header", 120),
            "question": question,
            "options": options,
            "projectRoot": project_root,
            "sessionId": session_id,
            "owner": self._summarize(values.get("owner") or "agent", 80),
            "goalDeliveryId": goal_delivery_id,
        }
        reviewed_todos = values.get("reviewedTodoIds", [])
        if (not isinstance(reviewed_todos, list) or len(reviewed_todos) > 16
                or any(not isinstance(todo, str) or not todo.strip() or len(todo.strip()) > 120 for todo in reviewed_todos)
                or len(reviewed_todos) != len({todo.strip() for todo in reviewed_todos})
                or (reviewed_todos and kind != "visual_checkpoint")):
            raise AgentQuestionServiceError("reviewedTodoIds requires unique TODO IDs on a visual checkpoint.", status_code=400)
        if reviewed_todos:
            event["reviewedTodoIds"] = [todo.strip() for todo in reviewed_todos]
        if source_tool:
            event["sourceTool"] = source_tool
        if action_summary:
            event["userActionSummary"] = action_summary
        event["blocking"] = blocking
        if kind == "visual_checkpoint" and isinstance(review := values.get("_validatedVisualEvidence"), Mapping):
            if review.get("reviewError"):
                raise AgentQuestionServiceError(f"Invalid visual evidence: {review['reviewError']}", status_code=400)
            if review.get("observationRunId"):
                event["observationRunId"] = review["observationRunId"]
            if review.get("observationRunId") or review.get("requiresCaptureDisplay"):
                event["requiresCaptureDisplay"] = True
            event.update({key: review[key] for key in ("visualEvidenceTarget", "reviewedActionIds", "reviewedVisualActionIds",
                                                       "reviewedVisualReceiptIds", "reviewedCaptures", "unavailableCaptureIds", "visualReview")
                          if key in review})
        if isinstance(runtime_seed, Mapping) and runtime_seed:
            event["runtimeTaskSeed"] = dict(runtime_seed)
            event["runtimeSessionId"] = str(values.get("_runtimeSessionId") or values.get("sessionId") or "").strip()
            event["runtimeClientTurnId"] = str(values.get("_runtimeClientTurnId") or "").strip()
            event["runtimeTaskId"] = str(runtime_seed.get("taskId") or "").strip()
            event["originClientTurnId"] = str(runtime_seed.get("clientTurnId") or "")
            event["originTurnId"] = dispatch_turn_id(runtime_seed)
        with _locked(self._persistence.shared_state_lock):
            rechecks = _question_text(values.get("rechecksQuestionId"), "rechecksQuestionId", 180)
            if rechecks:
                previous = self._project(include_answered=True).get(rechecks)
                if (kind != "visual_checkpoint" or not session_id or previous is None
                        or previous.get("sessionId") != session_id
                        or bool(previous.get("projectRoot")) != bool(project_root)
                        or self._scope.normalize_path(str(previous.get("projectRoot") or ""))
                        != self._scope.normalize_path(project_root)
                        or previous.get("kind") != "visual_checkpoint"
                        or previous.get("status") != "answered" or previous.get("resolution") == "pass"):
                    raise AgentQuestionServiceError(
                        "rechecksQuestionId must identify an unaccepted visual checkpoint in this session and project.",
                        status_code=400,
                    )
                event["rechecksQuestionId"] = rechecks
            runtime_ask = event.get("originTurnId") and isinstance(runtime_seed, Mapping) and runtime_seed.get("requestedTool") == "vrcforge_ask_user"
            if source_tool == "call_user" or runtime_ask:
                for existing in self._project(include_answered=False).values():
                    if (
                        str(existing.get("sourceTool") or "") == source_tool
                        and str(existing.get("kind") or "decision") == kind
                        and existing.get("blocking", True) == event["blocking"]
                        and existing.get("originTurnId") == event.get("originTurnId")
                        and (existing.get("goalDeliveryId") or "") == goal_delivery_id
                        and str(existing.get("question") or "") == question
                        and existing.get("options", []) == options
                        and str(existing.get("rechecksQuestionId") or "") == rechecks
                        and existing.get("reviewedTodoIds", []) == event.get("reviewedTodoIds", [])
                        and existing.get("visualEvidenceTarget") == event.get("visualEvidenceTarget")
                        and all(existing.get(key, []) == event.get(key, []) for key in (
                            "reviewedActionIds", "reviewedCaptures", "reviewedVisualReceiptIds", "visualReview"))
                        and str(existing.get("sessionId") or "") == session_id
                        and self._scope.normalize_path(str(existing.get("projectRoot") or ""))
                        == self._scope.normalize_path(project_root)
                    ):
                        if action_summary and not project_user_action_summary(existing.get("userActionSummary")):
                            self._persistence.append({
                                "event": "question_handoff_recorded", "questionId": existing["questionId"],
                                "userActionSummary": action_summary,
                            })
                            existing = self._project(include_answered=False)[str(existing["questionId"])]
                        return {"ok": True, "question": self._redact(existing), "deduplicated": True}
            if event.get("observationRunId") and visual_feedback.already_reviewed(
                    event, self._project(include_answered=True).values(), self._scope.normalize_path):
                raise AgentQuestionServiceError("This visual observation has already been reviewed.", status_code=409)
            self._persistence.append(event)
            created = self._project(include_answered=True).get(question_id)
        if created is None:
            raise OSError("Question storage did not preserve the new Question.")
        payload: dict[str, object] = {"ok": True, "question": self._redact(created)}
        if (isinstance(runtime_seed, Mapping) and runtime_seed) or event["goalDeliveryId"]:
            payload.update(
                {
                    "status": "needs_user_action" if event["blocking"] else "completed",
                    "outcome": {
                        "status": "needs_user_action" if event["blocking"] else "completed",
                        "summary": self._summarize(question, 600),
                        "questionId": question_id,
                    },
                }
            )
        return payload

    def answer(
        self, question_id: str, params: Mapping[str, object] | None = None, *, foreground_app: bool = False,
    ) -> dict[str, object]:
        values = dict(params or {})
        resolved_id = str(question_id or "").strip()
        if not resolved_id:
            raise AgentQuestionServiceError("questionId is required.", status_code=400)
        continuation_answer: str | None = None
        visual_acceptance_pending = False
        tool_loop_stop = False
        settle_only = bool(values.get("settleOnly") or values.get("settle_only"))
        feedback_attachments = _question_attachments(values.get("attachments"))
        with _locked(self._persistence.shared_state_lock):
            current = self._project(include_answered=True)
            existing = current.get(resolved_id)
            if existing is None:
                raise AgentQuestionServiceError(f"Question was not found: {resolved_id}", status_code=404)
            self._require_scope(existing, values)
            if existing.get("status") == "cancelled":
                raise AgentQuestionServiceError("The task that asked this Question was stopped.", status_code=409)
            goal_delivery_id = str(existing.get("goalDeliveryId") or "").strip()
            runtime_seed = existing.get("runtimeTaskSeed")
            tool_loop_pause = (
                str(existing.get("sourceTool") or "").strip().lower() == RUNTIME_TOOL_LOOP_SOURCE
                and isinstance(runtime_seed, Mapping)
                and runtime_seed.get("_toolLoopPause") is True
            )
            if settle_only:
                if goal_delivery_id:
                    raise AgentQuestionServiceError("settleOnly is not available for Goal-owned Questions.", status_code=409)
                if str(existing.get("kind") or "decision").strip().lower() != "visual_checkpoint":
                    raise AgentQuestionServiceError("settleOnly requires a visual checkpoint Question.", status_code=400)
                explicit_resolution = str(values.get("resolution") or "").strip().lower()
                if explicit_resolution not in {"pass", "fail"}:
                    raise AgentQuestionServiceError("settleOnly requires an explicit pass or fail resolution.", status_code=400)
            if str(existing.get("status") or "") == "answered":
                answered = existing
                payload: dict[str, object] = {"ok": True, "question": self._redact(existing), "idempotent": True}
            else:
                selected_option_id = _question_text(
                    values.get("selectedOptionId") or values.get("optionId"),
                    "selectedOptionId",
                    120,
                )
                answer_text = _question_text(values.get("answer") or values.get("value"), "answer", 2000)
                if settle_only and not answer_text:
                    answer_text = explicit_resolution
                if not answer_text and selected_option_id:
                    for option in _as_list(existing.get("options")):
                        if not isinstance(option, Mapping) or str(option.get("id") or "") != selected_option_id:
                            continue
                        answer_text = _question_text(option.get("value") or option.get("label"), "answer", 2000)
                        break
                if not answer_text and not feedback_attachments and selected_option_id != "skip":
                    raise AgentQuestionServiceError("An answer is required.", status_code=400)
                kind = str(existing.get("kind") or "decision").strip().lower()
                resolution = str(values.get("resolution") or "").strip().lower()
                selected_option = next(
                    (option for option in _as_list(existing.get("options"))
                     if isinstance(option, Mapping) and str(option.get("id") or "") == selected_option_id),
                    None,
                ) if selected_option_id else None
                if tool_loop_pause and (selected_option_id not in {"continue", "stop"} or feedback_attachments):
                    raise AgentQuestionServiceError(
                        "Choose Continue or Stop for this runtime tool-loop Question.", status_code=400,
                    )
                tool_loop_stop = tool_loop_pause and selected_option_id == "stop"
                skip_without_dispatch = selected_option_id == "skip"
                # The App submits custom replies and skips as answer-source IDs;
                # only a declared choice ID must belong to the Question options.
                if selected_option_id not in {"", "custom", "skip"} and selected_option is None:
                    raise AgentQuestionServiceError("Selected Question option does not belong to this Question.", status_code=400)
                if kind == "visual_checkpoint":
                    if resolution and resolution not in visual_feedback.VISUAL_RESOLUTIONS:
                        raise AgentQuestionServiceError("Unsupported visual checkpoint resolution.", status_code=400)
                    if selected_option_id == "skip" and resolution:
                        raise AgentQuestionServiceError("Skipping a Question cannot record a visual resolution.", status_code=400)
                    option_resolution = "" if selected_option_id == "skip" else visual_feedback.option_resolution(selected_option, answer_text)
                    if not resolution:
                        resolution = option_resolution
                    elif selected_option is not None:
                        declared_resolution = str(selected_option.get("resolution") or "").strip().lower()
                        if declared_resolution and declared_resolution != resolution:
                            raise AgentQuestionServiceError("Selected Question option does not match the visual resolution.", status_code=400)
                        if option_resolution and option_resolution != resolution:
                            raise AgentQuestionServiceError("Selected Question option does not match the visual resolution.", status_code=400)
                        if not declared_resolution and not option_resolution:
                            raise AgentQuestionServiceError("Selected Question option has no declared visual resolution.", status_code=400)
                    if resolution == "pass" and existing.get("requiresCaptureDisplay"):
                        error = visual_feedback.acceptance_error(existing, values.get("displayedCaptureUris"),
                                                                 current.values(), self._scope.normalize_path, self._runtime_resolution)
                        if error:
                            raise AgentQuestionServiceError(error, status_code=409)
                    # Keep a new continuation identity when an older app saved
                    # non-terminal feedback for this same question.
                    try:
                        feedback_revision = int(existing.get("questionFeedbackRevision") or 0) + 1
                    except (TypeError, ValueError):
                        feedback_revision = 1
                    visual_acceptance_pending = not settle_only and not skip_without_dispatch and resolution != "pass"
                continuation_answer = self._sanitize_answer_for_model(answer_text)
                event = {
                    "event": "question_answered",
                    "status": "answered",
                    "questionId": resolved_id,
                    "answer": str(self._scope.redact_goal_persistence(answer_text) or ""),
                    "selectedOptionId": selected_option_id,
                    "attachments": feedback_attachments,
                    "projectRoot": str(values.get("projectRoot") or existing.get("projectRoot") or ""),
                    "sessionId": str(values.get("sessionId") or existing.get("sessionId") or ""),
                }
                if kind == "visual_checkpoint":
                    event["resolution"] = resolution
                    event["questionFeedbackRevision"] = feedback_revision
                    event["runtimeQuestionFeedbackPending"] = bool(visual_acceptance_pending and runtime_seed and not goal_delivery_id)
                if settle_only or tool_loop_stop or skip_without_dispatch:
                    event["runtimeContinuationStatus"] = "settled_without_dispatch"
                elif runtime_seed and not goal_delivery_id:
                    # The saved answer and the not-yet-dispatched marker are
                    # one durable event, so a restart cannot lose the handoff.
                    event["runtimeContinuationStatus"] = "queued"
                if skip_without_dispatch:
                    self._settle_skipped_runtime_question(existing)
                self._persistence.append(event)
                answered = self._project(include_answered=True).get(resolved_id)
                if answered is None:
                    raise OSError("Question storage did not preserve the answer.")
                payload = {"ok": True, "question": self._redact(answered)}
        if (answered.get("kind") == "visual_checkpoint" and answered.get("selectedOptionId") != "skip"
                and self._runtime_resolution is not None):
            receipt = (self._runtime_resolution.accept_visual if answered.get("resolution") == "pass"
                       else self._runtime_resolution.pending_visual)
            if receipt is not None:
                receipt(deepcopy(answered))
        # A persisted answer can precede an interrupted Goal projection. Its
        # resolver is idempotent, so retries must finish that durable handoff.
        if goal_delivery_id and answered.get("selectedOptionId") == "skip":
            if self._goal_resolution.skip is not None:
                payload["goalDelivery"] = self._goal_resolution.skip(resolved_id)
        elif goal_delivery_id:
            payload["goalDelivery"] = self._goal_resolution.resolve(
                resolved_id,
                self._continuation_prompt(payload["question"], answer_text=continuation_answer),
            )
        if answered.get("runtimeContinuationStatus") == "settled_without_dispatch":
            payload["runtimeContinuation"] = {"ok": True, "status": "settled_without_dispatch", "questionId": resolved_id}
        elif (runtime_seed and not goal_delivery_id and not settle_only and not tool_loop_stop
                and self._runtime_resolution is not None
                and not payload.get("idempotent")):
            # This copy is ephemeral: durable Question records keep the stricter
            # redacted answer, while the trusted runtime handoff can bind an
            # explicit user instruction to the resumed action.
            dispatch_seed = self._runtime_dispatch_seed(answered)
            if continuation_answer:
                dispatch_seed["_authenticatedUserAnswer"] = continuation_answer
            if foreground_app:
                dispatch_seed["_foregroundAppQuestionAnswer"] = True
            question_snapshot = payload.get("question")
            continuation = self._runtime_resolution.resolve(
                resolved_id,
                dispatch_seed,
                self._continuation_prompt(payload["question"], answer_text=continuation_answer,
                                          answer_reference=self._runtime_resolution.separate_user_message
                                          and bool(dispatch_seed.get("_authenticatedUserAnswer"))),
            )
            payload["runtimeContinuation"] = continuation
            if isinstance(question_snapshot, dict) and isinstance(continuation, Mapping) and continuation.get("status") == "settled_without_dispatch":
                question_snapshot["runtimeContinuationStatus"] = "settled_without_dispatch"
                if "runtimeQuestionFeedbackPending" in question_snapshot:
                    question_snapshot["runtimeQuestionFeedbackPending"] = False
        return payload

    def refresh_pending_runtime_tasks(self, *, session_id: str, client_turn_id: str, task_seed: Mapping[str, object]) -> int:
        """Refresh pending async obligations without changing answer ownership."""
        refreshed = 0
        with _locked(self._persistence.shared_state_lock):
            for question_id, question in self._project(include_answered=True).items():
                previous = question.get("runtimeTaskSeed")
                if (question.get("status") != "pending" or question.get("blocking", True) is not False
                        or not isinstance(previous, Mapping)
                        or previous.get("sessionId") != session_id or previous.get("clientTurnId") != client_turn_id
                        or task_seed.get("sessionId") != session_id or task_seed.get("clientTurnId") != client_turn_id
                        or self._scope.normalize_path(str(previous.get("projectRoot") or "")) != self._scope.normalize_path(str(task_seed.get("projectRoot") or ""))):
                    continue
                seed = dict(task_seed)
                for key in ("requestedTool", "requestedKind", "requestedArguments", "requestedActionId"):
                    if key in previous:
                        seed[key] = previous[key]
                if seed == previous:
                    continue
                self._persistence.append({"event": "question_context_refreshed", "questionId": question_id, "runtimeTaskSeed": seed})
                refreshed += 1
        return refreshed

    def record_runtime_continuation(self, question_id: str, status: str, **fields: object) -> None:
        """Persist the lifecycle marker used by the app-owned dispatcher."""
        # A newer answer may have queued another continuation while the prior
        # provider turn was still unwinding.  Its queued marker is authoritative;
        # an older worker must not overwrite it with delivered.
        if str(status or "") == "delivered":
            current = self._project(include_answered=True).get(str(question_id or "").strip(), {})
            if current.get("runtimeContinuationStatus") == "queued" and fields.get("answerDeliveryConfirmed") is not True:
                return
        self._persistence.append({
            "event": "question_runtime_continuation_" + str(status or "unknown"),
            "runtimeContinuationStatus": str(status or "unknown")[:40],
            "questionId": str(question_id or "").strip(),
            **{str(key): value for key, value in fields.items()},
        })

    def claim_runtime_continuation(self, question_id: str, *, client_turn_id: str = "", continues_parent: bool = False) -> bool:
        """Only an unanswered dispatch claim can cross into the runtime."""
        with _locked(self._persistence.shared_state_lock):
            question = self._project(include_answered=True).get(question_id, {})
            if question.get("status") not in {"answered", "pending"} or question.get("runtimeContinuationStatus") != "queued":
                return False
            identity = {"runtimeContinuationClientTurnId": client_turn_id, "runtimeContinuationTurnId": ""} if client_turn_id else {}
            self.record_runtime_continuation(question_id, "claimed", runtimeContinuesParent=continues_parent, **identity)
            return True

    def claim_related_answers(self, question_id: str, *, session_id: str, project_root: str,
                              turn_id: str, client_turn_id: str, parent: Mapping | None = None) -> list[dict[str, object]]:
        """Claim matching queued decisions for an answer turn or the returning parent."""
        with _locked(self._persistence.shared_state_lock):
            questions = self._project(include_answered=True)
            owner = questions.get(question_id, {}) if question_id else parent or {}
            if (owner.get("sessionId") != session_id or owner.get("projectRoot") != project_root
                    or not owner.get("originTurnId") or not owner.get("runtimeTaskId")
                    or (question_id and (owner.get("runtimeContinuationStatus") != "claimed"
                        or owner.get("runtimeContinuationClientTurnId") != client_turn_id))):
                return []
            items = []
            for sibling_id, row in questions.items():
                if (sibling_id == question_id or row.get("runtimeContinuationStatus") != "queued"
                        or not row.get("runtimeContinuationClientTurnId") or row.get("runtimeContinuationTurnId")
                        or row.get("kind") != "decision" or row.get("status") != "answered"
                        or (not question_id and row.get("blocking") is not False)
                        or any(row.get(key) != owner.get(key) for key in (
                            "sessionId", "projectRoot", "originTurnId", "originClientTurnId", "runtimeTaskId"))
                        or (row.get("runtimeTaskSeed") or {}).get("requestedTool") not in {"vrcforge_ask_user", "vrcforge_call_user"}):
                    continue
                self.record_runtime_continuation(sibling_id, "claimed", runtimeContinuationClientTurnId=client_turn_id,
                                                 runtimeContinuationTurnId=turn_id, runtimeContinuesParent=False)
                items.append({"inputId": "question-answer:" + sibling_id,
                              "message": self._continuation_prompt(row, answer_reference=True),
                              "authenticatedAnswer": self._sanitize_answer_for_model(str(row.get("answer") or "")),
                              "attachments": row.get("attachments") or []})
            return items

    def cancel_queued_runtime_continuation(self, *, session_id: str, client_turn_id: str) -> bool:
        """Cancel an answer's own queued turn before it claims the runtime."""
        with _locked(self._persistence.shared_state_lock):
            for question_id, question in self._project(include_answered=True).items():
                if (question.get("sessionId") == session_id
                        and question.get("runtimeContinuationStatus") in {"queued", "cancelled"}
                        and not question.get("runtimeContinuationTurnId")
                        and question.get("runtimeContinuationClientTurnId") == client_turn_id
                        and question.get("originClientTurnId") != client_turn_id):
                    if question.get("runtimeContinuationStatus") == "queued":
                        self.record_runtime_continuation(question_id, "cancelled", runtimeQuestionFeedbackPending=False)
                    return True
        return False

    def cancel_runtime_questions(self, *, session_id: str = "", turn_id: str = "", client_turn_id: str = "") -> list[dict[str, object]]:
        """Persist cancellation and return trusted seeds for the stopped turn."""
        cancelled_seeds: list[dict[str, object]] = []
        with _locked(self._persistence.shared_state_lock):
            for question_id, question in self._project(include_answered=True).items():
                seed = question.get("runtimeTaskSeed")
                if not isinstance(seed, Mapping) or not any((session_id, turn_id, client_turn_id)):
                    continue
                if session_id and seed.get("sessionId") != session_id:
                    continue
                if turn_id and dispatch_turn_id(seed) != turn_id:
                    continue
                if client_turn_id and seed.get("clientTurnId") != client_turn_id:
                    continue
                if question.get("status") == "pending" or question.get("runtimeContinuationStatus") == "queued":
                    self._persistence.append({"event": "question_cancelled", "questionId": question_id, "status": "cancelled", "runtimeContinuationStatus": "interrupted"})
                    cancelled_seeds.append(deepcopy(dict(seed)))
        return cancelled_seeds

    def reconcile_runtime_continuations(self) -> dict[str, int]:
        """Resume unclaimed answers; never replay an ambiguous claimed task."""
        queued: list[dict[str, object]] = []
        interrupted: list[dict[str, object]] = []
        with _locked(self._persistence.shared_state_lock):
            for question_id, question in self._project(include_answered=True).items():
                state = question.get("runtimeContinuationStatus")
                if state == "claimed":
                    self.record_runtime_continuation(question_id, "interrupted", error="App restarted after dispatch began; inspect the task before continuing.")
                    interrupted.append(question)
                elif state == "queued":
                    queued.append(question)
        if self._runtime_resolution is not None:
            if self._runtime_resolution.interrupt is not None:
                for question in interrupted:
                    if question.get("runtimeContinuationTurnId"):
                        # Claimed inside an existing answer turn. Its own run ledger owns the terminal.
                        continue
                    seed = deepcopy(dict(question.get("runtimeTaskSeed") or {}))
                    seed["_continuedParent"] = question.get("runtimeContinuesParent") is True
                    if claimed_id := question.get("runtimeContinuationClientTurnId"):
                        seed["_interruptedRuntimeClientTurnId"] = claimed_id
                    self._runtime_resolution.interrupt(
                        str(question["questionId"]), seed,
                        "Your answer was saved. VRCForge restarted after continuation began; inspect the current task before continuing.",
                    )
            for question in queued:
                self._resolve_queued_question(question)
        return {"queued": len(queued), "interrupted": len(interrupted)}

    def reconcile_runtime_continuation(self, question_id: str) -> bool:
        """Retry only a newer queued answer for one question during runtime."""
        with _locked(self._persistence.shared_state_lock):
            question = self._project(include_answered=True).get(str(question_id or "").strip())
            if not isinstance(question, Mapping) or question.get("runtimeContinuationStatus") != "queued":
                return False
        return self._resolve_queued_question(question)

    def _resolve_queued_question(self, question: Mapping[str, object]) -> bool:
        if self._runtime_resolution is None:
            return False
        if question.get("selectedOptionId") == "skip":
            # Older builds could persist Skip as queued before they crashed.
            with _locked(self._persistence.shared_state_lock):
                self._settle_skipped_runtime_question(question)
                self.record_runtime_continuation(str(question["questionId"]), "settled_without_dispatch",
                    runtimeQuestionFeedbackPending=False, runtimeContinuationClientTurnId="", runtimeContinuationTurnId="")
            return False
        seed = self._runtime_dispatch_seed(question)
        result = self._runtime_resolution.resolve(
            str(question["questionId"]), seed,
            self._continuation_prompt(question, answer_reference=self._runtime_resolution.separate_user_message
                                      and bool(seed.get("_authenticatedUserAnswer"))),
        )
        return isinstance(result, Mapping) and result.get("status") in {"queued", "ok"}

    @staticmethod
    def _runtime_dispatch_seed(question: Mapping[str, object]) -> dict[str, object]:
        raw_seed = question.get("runtimeTaskSeed")
        seed = deepcopy(dict(raw_seed)) if isinstance(raw_seed, Mapping) else {}
        seed["_questionBlocking"] = question.get("blocking", True)
        if answer := AgentQuestionService._sanitize_answer_for_model(str(question.get("answer") or "")):
            seed["_authenticatedUserAnswer"] = answer
        attachments = question.get("attachments")
        if isinstance(attachments, list) and attachments:
            seed["_authenticatedUserAttachments"] = deepcopy(attachments)
        if question.get("runtimeQuestionFeedbackPending"):
            seed["_authenticatedQuestionFeedbackPending"] = True
        if question.get("questionFeedbackRevision") is not None:
            seed["_questionFeedbackRevision"] = question.get("questionFeedbackRevision")
        if str(question.get("kind") or "") == "visual_checkpoint":
            seed["_questionKind"] = "visual_checkpoint"
            seed["_questionResolution"] = question.get("resolution")
            seed["_visualClarification"] = visual_feedback.needs_clarification(question)
        if seed.get("_browserClickTarget") or seed.get("_browserOpenRequest"):
            seed["_authenticatedBrowserApproved"] = question.get("selectedOptionId") == "approve"
        return seed

    def _settle_skipped_runtime_question(self, question: Mapping[str, object]) -> None:
        seed = question.get("runtimeTaskSeed")
        if (question.get("blocking", True) is not False and isinstance(seed, Mapping)
                and self._runtime_resolution is not None and self._runtime_resolution.settle_skip is not None):
            self._runtime_resolution.settle_skip(deepcopy(seed))

    def archive_old_records(
        self,
        *,
        retention_days: int = LEDGER_ARCHIVE_RETENTION_DAYS,
        now: datetime | None = None,
        force: bool = False,
    ) -> dict[str, object]:
        return self._persistence.archive_old_records(retention_days=retention_days, now=now, force=force)

    def _find_archived_question(self, question_id: str) -> dict[str, object] | None:
        normalized = str(question_id or "").strip()
        if not normalized:
            return None
        questions: dict[str, dict[str, object]] = {}
        answered: set[str] = set()
        for row in iter_archived_jsonl_records(self._persistence.log_path, newest_first=False):
            if str(row.get("questionId") or "").strip() == normalized:
                AgentQuestionPersistence._apply_event(row, questions, answered)
        found = questions.get(normalized)
        return found if isinstance(found, dict) else None

    def list(
        self,
        *,
        limit: int = 50,
        project_root: str = "",
        session_id: str = "",
        include_answered: bool = False,
        keep_active: bool = False,
        include_archived: bool = False,
    ) -> dict[str, object]:
        active_map = self._project(include_answered=include_answered)
        if include_answered and include_archived:
            archived_questions: dict[str, dict[str, object]] = {}
            archived_answered: set[str] = set()
            for row in iter_archived_jsonl_records(self._persistence.log_path, newest_first=False):
                AgentQuestionPersistence._apply_event(row, archived_questions, archived_answered)
            merged = dict(archived_questions)
            merged.update(active_map)
            questions = list(merged.values())
        else:
            questions = list(active_map.values())
        if project_root:
            normalized_project_root = self._scope.normalize_path(project_root)
            questions = [
                item
                for item in questions
                if self._scope.normalize_path(str(item.get("projectRoot") or "")) == normalized_project_root
            ]
        if session_id:
            questions = [item for item in questions if str(item.get("sessionId") or "") == session_id]
        # Answered history must not displace a question that still needs input
        # or whose owned continuation is active in a bounded App snapshot.
        def priority(item: Mapping[str, object]) -> int:
            if item.get("status") == "pending":
                return 2
            return int(item.get("runtimeContinuationStatus") in _ACTIVE_CONTINUATIONS)

        questions.sort(key=lambda item: (priority(item), str(item.get("updatedAt") or item.get("createdAt") or "")), reverse=True)
        retired = [item for item in questions if item.get("retiredLoopPause")] if include_answered and limit > 0 else []
        questions = [item for item in questions if not item.get("retiredLoopPause")]
        history_budget = max(0 if keep_active else 1, min(int(limit), AGENT_QUESTION_MAX_ITEMS))
        if keep_active:
            history_budget += sum(priority(item) > 0 for item in questions)
        questions = questions[:history_budget] + retired
        return {
            "ok": True,
            "schema": "vrcforge.agent_questions.v1",
            "questions": [self._redact(item, history=True) for item in questions],
            "count": len(questions),
        }

    def get_public(self, question_id: str) -> dict[str, object] | None:
        """Return one redacted public question snapshot by ID, or None if missing."""
        normalized = str(question_id or "").strip()
        if not normalized:
            return None
        question = self._project(include_answered=True).get(normalized)
        if not isinstance(question, Mapping):
            question = self._find_archived_question(normalized)
        return self._redact(question, history=True) if isinstance(question, Mapping) else None

    def rechecked_questions(self, question_id: str) -> tuple[dict[str, str], ...]:
        if not question_id:
            return ()
        questions = self._project(include_answered=True)
        ancestors = []
        while question_id and (question := questions.get(question_id)):
            seed = question.get("runtimeTaskSeed") or {}
            ancestors.append({"tool": str(seed.get("requestedTool") or ""),
                              "question": str(question["question"]), "questionId": question_id})
            question_id = question.get("rechecksQuestionId")
        return tuple(ancestors)

    def find_continuation_question_id(self, *, session_id: str, client_turn_id: str) -> str:
        """Find the answered question owning a queued/active continuation turn."""
        session_id = str(session_id or "").strip()
        client_turn_id = str(client_turn_id or "").strip()
        if not session_id or not client_turn_id:
            return ""
        for question_id, question in self._project(include_answered=True).items():
            if (question.get("sessionId") == session_id
                    and question.get("runtimeContinuationClientTurnId") == client_turn_id
                    and question.get("originClientTurnId") != client_turn_id):
                return str(question_id)
        return ""

    def get_scoped(self, question_id: str, *, session_id: str, project_root: str) -> dict[str, object]:
        """Look up the exact owned question independently of list limits and status."""
        question = self._project(include_answered=True).get(question_id)
        if question is None:
            question = self._find_archived_question(question_id)
        owner_project = str(question.get("projectRoot") or "").strip() if question else ""
        project_root = project_root.strip()
        if (question is None or not session_id or question.get("sessionId") != session_id
                or bool(owner_project) != bool(project_root)
                or (project_root and self._scope.normalize_path(owner_project) != self._scope.normalize_path(project_root))):
            raise AgentQuestionServiceError("Question does not belong to this session and project.", status_code=404)
        return self._redact(question, history=True)

    def skipped_native_questions(self, *, session_id: str, project_root: str, binding: str) -> list[dict[str, str]]:
        """Return saved skips with their owner call identity for a native request."""
        expected_project = self._scope.normalize_path(project_root) if project_root else ""
        receipts = []
        for question in self._project(include_answered=True).values():
            if (question.get("sessionId") != session_id or question.get("status") != "answered"
                    or question.get("selectedOptionId") != "skip"):
                continue
            seed = question.get("runtimeTaskSeed")
            if not isinstance(seed, Mapping):
                continue
            native_call_id = seed.get("_nativeCallId")
            conversation = seed.get("_nativeConversation")
            if not isinstance(native_call_id, str) or not native_call_id:
                continue
            owner_project = str(question.get("projectRoot") or "")
            if (self._scope.normalize_path(owner_project) if owner_project else "") != expected_project:
                continue
            source = conversation.get("binding") if isinstance(conversation, Mapping) else question.get("runtimeNativeSkipBinding")
            if not isinstance(source, str) or not source:
                continue
            if source != binding:
                from agent_native_history_store import project_native_binding

                if (source.startswith("project:")
                        or binding != project_native_binding(project_root)
                        or seed.get("sessionId") != session_id or "projectRoot" not in seed
                        or project_native_binding(str(seed["projectRoot"] or "")) != binding):
                    continue
            receipts.append({"callId": native_call_id, "questionId": str(question["questionId"]),
                             "question": self._sanitize_answer_for_model(str(question["question"]))})
        return receipts

    def _project(self, *, include_answered: bool = False) -> dict[str, dict[str, object]]:
        questions = self._persistence.project(include_answered=include_answered)
        for question_id, item in list(questions.items()):
            if item.get("sourceTool") != RUNTIME_TOOL_LOOP_SOURCE or item.get("status") != "pending":
                continue
            if not include_answered:
                del questions[question_id]
                continue
            # Legacy loop stops were recorded as blocking questions. Keep the
            # origin for display without changing the journal or inventing an answer.
            questions[question_id] = {
                **{key: item[key] for key in ("questionId", "sourceTool", "sessionId", "projectRoot",
                                            "originClientTurnId", "originTurnId", "createdAt") if key in item},
                "status": "cancelled",
                "blocking": False,
                "retiredLoopPause": True,
            }
        return questions

    def _require_scope(self, existing: Mapping[str, object], values: Mapping[str, object]) -> None:
        requested_session = self._scope_text(values, "sessionId", "session_id")
        existing_session = str(existing.get("sessionId") or "").strip()
        if requested_session and requested_session != existing_session:
            raise AgentQuestionServiceError("Question does not belong to this session.", status_code=404)
        requested_project = self._scope_text(values, "projectRoot", "project_root", "projectPath")
        existing_project = str(existing.get("projectRoot") or "").strip()
        if requested_project and self._scope.normalize_path(requested_project) != self._scope.normalize_path(existing_project):
            raise AgentQuestionServiceError("Question does not belong to this project.", status_code=404)

    def prior_answer_context(self, *, session_id: str, project_root: str, current_question_id: str) -> list[dict[str, str]]:
        """Recover user decisions omitted from tool-only or compacted history."""
        with _locked(self._persistence.shared_state_lock):
            questions = list(self._project(include_answered=True).values())
        project = self._scope.normalize_path(project_root)
        answers = []
        for question in questions:
            if str(question.get("questionId") or "") == current_question_id:
                break
            if (
                question.get("sessionId") != session_id
                or self._scope.normalize_path(str(question.get("projectRoot") or "")) != project
                or question.get("status") != "answered"
                or question.get("selectedOptionId") == "skip"
                or question.get("kind") == "visual_checkpoint"
            ):
                continue
            if answer := self._sanitize_answer_for_model(str(question.get("answer") or "")):
                answers.append({"questionId": str(question["questionId"]), "resolution": "answered",
                                "question": str(question.get("question") or "")[:600], "answer": answer[:2000]})
        return answers[-8:]

    def visual_acceptances(self):
        with _locked(self._persistence.shared_state_lock):
            questions = self._persistence.project(include_answered=True)
            revision = self._persistence.projection_revision
            if revision != self._visual_revision:
                self._visual_acceptances = tuple(visual_feedback.latest_passes(questions.values(), self._scope.normalize_path))
                self._visual_revision = revision
            return self._visual_acceptances

    def unresolved_visual_feedback(self, *, session_id: str, project_root: str) -> list[dict[str, object]]:
        """Project visual answers from the Question journal, independently of continuation state."""
        if not session_id:
            return []
        questions = self._persistence.project(include_answered=True)
        accepted = self._runtime_resolution.accepted_reviews if self._runtime_resolution else None
        return visual_feedback.open_issues_for(
            questions.values(), session_id, project_root, self._scope.normalize_path, accepted,
        )

    def model_visual_feedback(self, issues: list[dict[str, object]]) -> list[dict[str, object]]:
        """Carry the disputed question and its verdict together across task handoffs."""
        return [{
            **{key: issue[key] for key in ("questionId", "originTurnId", "visualEvidenceTarget", "reviewedActionIds",
                                            "reviewedVisualReceiptIds", "reviewedCaptures", "reviewedTodoIds") if key in issue},
            "resolution": issue.get("resolution") or "feedback",
            **({"question": self._sanitize_answer_for_model(str(issue["question"]))} if issue.get("question") else {}),
            "answer": self._sanitize_answer_for_model(str(issue.get("answer") or "")),
        } for issue in issues[-6:]]

    def _continuation_prompt(self, question: object, *, answer_text: str | None = None, answer_reference: bool = False) -> str:
        values = question if isinstance(question, Mapping) else {}
        question_text = str(values.get("question") or "Pending question").strip()
        answer = self._sanitize_answer_for_model(
            str(answer_text if answer_text is not None else values.get("answer") or "").strip()
        )
        selected_option_id = str(values.get("selectedOptionId") or "").strip()
        handoff = project_user_action_summary(values.get("userActionSummary"))
        handoff_context = ""
        if handoff:
            handoff_context = (
                f"Completed before asking: {self._sanitize_answer_for_model(handoff['completedWork'])}\n"
                f"Requested user action: {self._sanitize_answer_for_model(handoff['userAction'])}\n"
                f"Announced follow-up after the answer: {self._sanitize_answer_for_model(handoff['afterUserAction'])}\n"
            )
        guidance = "Resume the unfinished work under the existing constraints and do not repeat completed steps."
        if values.get("kind") == "visual_checkpoint":
            resolution = str(values.get("resolution") or "")
            if resolution != "pass":
                disposition = "skip" if selected_option_id == "skip" else resolution or "feedback without a verdict"
                guidance = f"Visual checkpoint response is {disposition}. It does not approve the preview. "
                if disposition in {"later", "uncertain", "skip"}:
                    guidance += "The result remains unassessed, not rejected. Honor the user's answer and continue only independent authorized work. Do not repeat the question."
                elif visual_feedback.needs_clarification(values):
                    guidance += "Ask which outfit or area needs adjustment and what is wrong. Wait for details before editing."
                else:
                    guidance += "Use the user's feedback to investigate the disputed result before requesting another review."
        answer_line = (f"Answer source: question-answer:{values['questionId']}" if answer_reference
                       else f"User answer: {answer or selected_option_id or 'No text provided.'}")
        return (
            "Continue the same task after the user answered a pending question.\n"
            f"Question: {question_text}\n"
            f"{handoff_context}{answer_line}\n{guidance}"
        )

    @staticmethod
    def _sanitize_answer_for_model(answer: str) -> str:
        # Question handoffs cross the model boundary; local evidence retains
        # its source text, while ordinary URLs, paths and layout remain usable.
        from diagnostic_privacy import redact_credential_text

        return redact_credential_text(answer)

    def _scope_text(self, values: Mapping[str, object], *names: str) -> str:
        return str(next((values[name] for name in names if values.get(name)), "") or "").strip()

    def _summarize(self, value: object, limit: int) -> str:
        return self._scope.summarize(str(value or "").strip(), limit)

    def _redact(self, value: object, *, history: bool = False) -> dict[str, object]:
        source = value if isinstance(value, Mapping) else {}
        if history and self._runtime_resolution and self._runtime_resolution.review_captures:
            images = self._runtime_resolution.review_captures(source)
            if "reviewedCaptures" in images:
                source = {**source, "unavailableCaptureIds": [], **images}
        public = deepcopy({key: item for key, item in source.items() if key not in _PRIVATE_QUESTION_FIELDS})
        redacted = self._persistence.redact(public)
        result = dict(redacted) if isinstance(redacted, Mapping) else {}
        seed = source.get("runtimeTaskSeed")
        runtime = seed if isinstance(seed, Mapping) else {}
        result["notifyOnCreate"] = runtime.get("agentName") != "sub-agent" and (
            source.get("sourceTool") == "call_user"
            or (runtime.get("requestedTool") == "vrcforge_ask_user" and source.get("sourceTool") != RUNTIME_TOOL_LOOP_SOURCE)
        )
        result["blocking"] = source.get("blocking", True) is not False
        result["needsUserAction"] = bool(
            source.get("status") == "pending"
            and (source.get("runtimeTaskSeed") or source.get("goalDeliveryId"))
            and source.get("runtimeContinuationStatus") not in {"queued", "claimed", "running"}
        )
        return result


def _question_text(value: object, field: str, limit: int) -> str:
    text = str(value or "").strip()
    if len(text) > limit:
        raise AgentQuestionServiceError(
            f"{field} exceeds {limit} characters. Shorten the text; the request was not saved.",
            status_code=400,
        )
    return text


def _question_attachments(value: object) -> list[dict[str, object]]:
    """Keep only admitted content-addressed attachment references.

    Question answers never accept arbitrary local paths or inline upload bytes;
    the existing chat attachment admission owns those operations.
    """
    attachments: list[dict[str, object]] = []
    for raw in _as_list(value)[:16]:
        if not isinstance(raw, Mapping):
            raise AgentQuestionServiceError("Attachment reference is invalid.", status_code=400)
        payload_hash = str(raw.get("payloadHash") or raw.get("payload_hash") or "").strip().lower()
        inline_value = str(raw.get("dataUrl") or raw.get("data_url") or raw.get("text") or "")
        if not payload_hash and inline_value:
            payload_hash = hashlib.sha256(inline_value.encode("utf-8")).hexdigest()
        if len(payload_hash) != 64 or any(char not in "0123456789abcdef" for char in payload_hash):
            raise AgentQuestionServiceError("Attachment must be an admitted content reference.", status_code=400)
        item: dict[str, object] = {
            "id": str(raw.get("id") or "")[:120],
            "name": str(raw.get("name") or "attachment")[:240],
            "type": str(raw.get("type") or "application/octet-stream")[:120],
            "size": max(0, int(raw.get("size") or 0)) if str(raw.get("size") or "0").isdigit() else 0,
            "payloadHash": payload_hash,
            "payloadKind": str(raw.get("payloadKind") or raw.get("payload_kind") or "metadata")[:32],
        }
        for key in ("vaultPayloadHash", "vaultKind", "replayable"):
            if key in raw:
                item[key] = raw[key]
        # These are already bounded by the chat admission normalizer; retain
        # them for the next model request instead of converting them to metadata.
        for key in ("dataUrl", "text"):
            if raw.get(key):
                item[key] = str(raw[key])
        attachments.append(item)
    return attachments


class _locked:
    def __init__(self, lock: LockPort) -> None:
        self._lock = lock

    def __enter__(self) -> None:
        if not self._lock.acquire():
            raise OSError("Question storage lock is unavailable.")

    def __exit__(self, _type: object, _value: object, _traceback: object) -> None:
        self._lock.release()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _as_list(value: object) -> list[object]:
    return list(value) if isinstance(value, (list, tuple)) else []
