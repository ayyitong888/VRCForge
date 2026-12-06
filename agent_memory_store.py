"""Compatibility store and idempotent promotion for accepted VRCForge Memory."""

from __future__ import annotations

import copy
import hashlib
import json
import os
from atomic_file_replace import replace_with_retry
from credential_redaction import redact_credential_text
import re
import secrets
import stat
import threading
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import Any, Callable, Iterable, Iterator, Mapping

from agent_receipt_facts import normalized_receipt_path
from context_compaction import (
    PROJECT_ASSET_PATH, PROJECT_AVATAR_ASSET_BINDING, PROJECT_CORRECTED_PACKAGE_PATH, PROJECT_VERIFIED_PREREQUISITE,
)
from diagnostic_dreaming import diagnostic_record_version
from durable_audit_outbox import DurableMetadataAudit
from memory_consolidation_sources import project_scope_key, redact_memory_text
from memory_safety import memory_text_is_instruction_sensitive

AGENT_MEMORY_SCHEMA = "vrcforge.agent_memory.v1"
MEMORY_REVIEW_AUDIT_SCHEMA = "vrcforge.memory_review_audit.v1"
MAX_MEMORY_TEXT_CHARS = 2_000
MAX_MEMORY_JSONL_LINE_BYTES = 1_048_576
DIAGNOSTIC_KINDS = {"diagnostic_experience", "diagnostic_method"}
_TRANSIENT_PROJECT_MEMORY = re.compile(
    r"windowHandle|screenshotId|待办|待辦|待完成|进行中|進行中|等待用户|等待用戶|"
    r"\b(?:to[- ]?do|pending|in[-_ ]progress|awaiting (?:user|approval)|waiting for (?:the )?user)\b", re.I,
)
_PROJECT_EVIDENCE_KINDS = {
    PROJECT_ASSET_PATH: "project_fact",
    PROJECT_AVATAR_ASSET_BINDING: "project_fact",
    PROJECT_VERIFIED_PREREQUISITE: "pitfall_lesson",
    PROJECT_CORRECTED_PACKAGE_PATH: "pitfall_lesson",
}
_PROJECT_EVIDENCE_FORMATS = {
    PROJECT_ASSET_PATH: re.compile(r"Verified (package source|project prefab): `([^`]+)`\."),
    PROJECT_VERIFIED_PREREQUISITE: re.compile(r"Verified prerequisite for `([^`]+)`: `([^`]+)`\."),
    PROJECT_CORRECTED_PACKAGE_PATH: re.compile(
        r"Package inspection failed on a missing source\. The corrected source was verified at `([^`]+)`\."
    ),
}


def _legacy_project_evidence_type(kind: Any, text: str) -> str:
    for evidence_type, pattern in _PROJECT_EVIDENCE_FORMATS.items():
        if _PROJECT_EVIDENCE_KINDS[evidence_type] != kind or not (match := pattern.fullmatch(text)):
            continue
        if evidence_type == PROJECT_ASSET_PATH:
            label, path = match.groups()
            normalized = normalized_receipt_path(path)
            if label == "project prefab":
                return evidence_type if normalized.startswith("assets/") and normalized.endswith(".prefab") else ""
            return evidence_type if normalized and not normalized.startswith(("assets/", "packages/")) else ""
        if all(normalized_receipt_path(path) for path in match.groups()):
            return evidence_type
    return ""


def project_memory_is_default_safe(record: Mapping[str, Any]) -> bool:
    """Accept objective receipt evidence for default cross-chat recall."""
    if (record.get("scope") != "project" or record.get("source") != "verified_project_receipt"
            or not isinstance(record.get("receiptId"), str) or not record["receiptId"].strip()
            or not isinstance(record.get("text"), str)):
        return False
    if "evidenceType" in record:
        evidence_type = record["evidenceType"]
        return (isinstance(evidence_type, str) and evidence_type in _PROJECT_EVIDENCE_KINDS
                and _PROJECT_EVIDENCE_KINDS[evidence_type] == record.get("kind"))
    # Old facts and recipes share one kind and have no evidence type. Recognize
    # only the owning producer's complete path/lesson formats, never arbitrary prose.
    return bool(_legacy_project_evidence_type(record.get("kind"), record["text"])
                and re.fullmatch(r"mem_project_[0-9a-f]{24}", str(record.get("memoryId") or "")))


def memory_text_is_private(text: Any, *, preserve_paths: bool = False) -> bool:
    """Use the same privacy boundary for direct saves, recall and consolidation."""
    _, report = redact_memory_text(text, limit=MAX_MEMORY_TEXT_CHARS, preserve_paths=preserve_paths)
    return bool(report.get("total"))


def _private_diagnostic_text(text: str) -> bool:
    if memory_text_is_private(text, preserve_paths=True) or redact_credential_text(text) != text:
        return True
    # A slash inside a Unity hierarchy (including immediately after a closing
    # bracket) is part of the relative name. Check roots at token boundaries.
    tokens = re.split(r"""[\s="'`<>,;:(\[，；：（【]+""", text)
    return any(PureWindowsPath(token).root for token in tokens if token and token != "/")


def _visible_memory(row: Mapping[str, Any]) -> bool:
    if row.get("kind") == "diagnostic_method":
        text = str(row.get("text") or "")
        redacted, _ = redact_memory_text(text, limit=None, preserve_paths=True)
        return redacted == text
    if row.get("kind") in DIAGNOSTIC_KINDS:
        return not _private_diagnostic_text(str(row.get("text") or "")) and not any(
            _private_diagnostic_text(ref.removeprefix("vrcforge://")) for ref in row.get("evidenceRefs", ())
        )
    return not memory_text_is_private(row.get("text"), preserve_paths=row.get("source") == "verified_project_receipt")

PathSource = str | Path | Callable[[], str | Path]

_BACKUP_TOKEN_RE = re.compile(r"^[0-9a-fA-F]{8,64}$")
_ATOMIC_TEMP_TOKEN_RE = re.compile(r"^\d+\.[0-9a-f]{8}$")
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400


def _assert_regular_or_absent(path: Path, *, label: str) -> None:
    """Reject link-like and non-file store targets without following them."""

    try:
        metadata = os.lstat(path)
    except FileNotFoundError:
        return
    attributes = int(getattr(metadata, "st_file_attributes", 0) or 0)
    if stat.S_ISLNK(metadata.st_mode) or attributes & _FILE_ATTRIBUTE_REPARSE_POINT:
        raise OSError(f"{label} cannot be a link or reparse point.")
    if not stat.S_ISREG(metadata.st_mode):
        raise OSError(f"{label} must be a regular file.")


def _same_file_identity(left: os.stat_result, right: os.stat_result) -> bool:
    left_identity = (int(getattr(left, "st_dev", 0) or 0), int(getattr(left, "st_ino", 0) or 0))
    right_identity = (int(getattr(right, "st_dev", 0) or 0), int(getattr(right, "st_ino", 0) or 0))
    if left_identity[1] and right_identity[1]:
        return left_identity == right_identity
    return True


def _open_regular_file(path: Path, flags: int, *, label: str, mode: int = 0o600) -> int:
    """Open one exact regular file and verify the handle before any content I/O."""

    _assert_regular_or_absent(path, label=label)
    safe_flags = flags | int(getattr(os, "O_BINARY", 0) or 0)
    safe_flags |= int(getattr(os, "O_NOFOLLOW", 0) or 0)
    descriptor = os.open(path, safe_flags, mode)
    try:
        handle_metadata = os.fstat(descriptor)
        if not stat.S_ISREG(handle_metadata.st_mode):
            raise OSError(f"{label} must be a regular file.")
        _assert_regular_or_absent(path, label=label)
        path_metadata = os.lstat(path)
        if not _same_file_identity(handle_metadata, path_metadata):
            raise OSError(f"{label} changed while it was being opened.")
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _read_regular_bytes(path: Path, *, label: str) -> bytes:
    descriptor = _open_regular_file(path, os.O_RDONLY, label=label)
    with os.fdopen(descriptor, "rb", closefd=True) as handle:
        return handle.read()


def _resolve_path(source: PathSource) -> Path:
    value = source() if callable(source) else source
    return Path(value)


def _path_identity(path: Path) -> str:
    return os.path.normcase(str(path.resolve(strict=False)))


def _is_managed_backup_name(primary: Path, candidate: Path) -> bool:
    """Recognize only app-owned backup names beside one primary store."""

    name = candidate.name
    primary_name = primary.name
    stem = primary.stem
    suffix = primary.suffix
    if name in {f"{primary_name}.bak", f"{stem}.backup{suffix}"}:
        return True
    stem_prefix = f"{stem}.backup-"
    if suffix and name.startswith(stem_prefix) and name.endswith(suffix):
        token = name[len(stem_prefix) : -len(suffix)]
        return bool(_BACKUP_TOKEN_RE.fullmatch(token))
    full_prefix = f"{primary_name}.backup-"
    if name.startswith(full_prefix) and name.endswith(".bak"):
        token = name[len(full_prefix) : -len(".bak")]
        return bool(_BACKUP_TOKEN_RE.fullmatch(token))
    return False


def managed_backup_paths(primary: Path, explicit_paths: Iterable[Path] = ()) -> tuple[Path, ...]:
    """Return same-directory explicit and strictly named managed backups."""

    _assert_regular_or_absent(Path(primary), label="Accepted Memory store")
    primary = primary.resolve(strict=False)
    managed_parent = primary.parent
    primary_identity = _path_identity(primary)
    paths: dict[str, Path] = {}
    for raw_path in explicit_paths:
        explicit = Path(raw_path)
        _assert_regular_or_absent(explicit, label="Memory backup")
        resolved = explicit.resolve(strict=False)
        if _path_identity(resolved.parent) != _path_identity(managed_parent):
            raise ValueError("Memory backup path must stay in the managed store directory.")
        identity = _path_identity(resolved)
        if identity != primary_identity:
            paths[identity] = resolved

    if managed_parent.exists():
        for candidate in managed_parent.iterdir():
            if not _is_managed_backup_name(primary, candidate):
                continue
            _assert_regular_or_absent(candidate, label="Managed Memory backup")
            if not candidate.is_file():
                continue
            resolved = candidate.resolve(strict=False)
            identity = _path_identity(resolved)
            if identity != primary_identity:
                paths[identity] = resolved
    return tuple(sorted(paths.values(), key=lambda path: path.name.casefold()))


def managed_atomic_temp_paths(targets: Iterable[Path]) -> tuple[Path, ...]:
    """Return only app-owned atomic-write fragments beside exact targets."""

    normalized_targets: dict[str, Path] = {}
    for raw_target in targets:
        raw_path = Path(raw_target)
        _assert_regular_or_absent(raw_path, label="Accepted Memory store target")
        target = raw_path.resolve(strict=False)
        normalized_targets[_path_identity(target)] = target

    paths: dict[str, Path] = {}
    targets_by_parent: dict[str, list[Path]] = {}
    for target in normalized_targets.values():
        targets_by_parent.setdefault(_path_identity(target.parent), []).append(target)
    for parent_targets in targets_by_parent.values():
        parent = parent_targets[0].parent
        if not parent.exists():
            continue
        for candidate in parent.iterdir():
            matched = False
            for target in parent_targets:
                prefix = f".{target.name}."
                if candidate.name.startswith(prefix) and candidate.name.endswith(".tmp"):
                    token = candidate.name[len(prefix) : -len(".tmp")]
                    matched = bool(_ATOMIC_TEMP_TOKEN_RE.fullmatch(token))
                    if matched:
                        break
            if not matched:
                continue
            _assert_regular_or_absent(candidate, label="Managed Memory atomic temporary")
            if not candidate.is_file():
                continue
            resolved = candidate.resolve(strict=False)
            if _path_identity(resolved.parent) != _path_identity(parent):
                raise ValueError("Managed Memory atomic temporary escaped its store directory.")
            paths[_path_identity(resolved)] = resolved
    return tuple(sorted(paths.values(), key=lambda path: path.name.casefold()))


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _digest_json(value: Any) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _bounded_text(value: Any, *, field: str, limit: int, required: bool = True) -> str:
    text = str(value or "").strip().replace("\x00", "")
    if required and not text:
        raise ValueError(f"{field} is required.")
    if len(text) > limit:
        raise ValueError(f"{field} exceeds its size limit.")
    return text


def _summarize_text(value: Any, limit: int) -> str:
    compact = " ".join(str(value or "").split())
    if len(compact) <= limit:
        return compact
    return compact[: max(0, limit - 1)] + "…"


def _safe_id(value: Any, *, field: str) -> str:
    text = _bounded_text(value, field=field, limit=200)
    if any(character not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for character in text):
        raise ValueError(f"{field} is invalid.")
    return text


class AgentMemoryStore:
    """Read legacy Memory JSONL and add stable review promotions.

    The event shape stays compatible with the existing gateway projection.
    Review-specific audit rows contain identity and digests only, never prose.
    """

    def __init__(
        self,
        log_path: PathSource,
        metadata_audit_path: PathSource,
        *,
        backup_paths: Iterable[PathSource] = (),
        lock: threading.RLock | None = None,
    ) -> None:
        self._log_path_source = log_path
        self._metadata_audit_path_source = metadata_audit_path
        self._backup_path_sources = tuple(backup_paths)
        self._lock = lock or threading.RLock()
        self._metadata_audit = DurableMetadataAudit(
            lambda: self.metadata_audit_path,
            schema=MEMORY_REVIEW_AUDIT_SCHEMA,
            allowed_fields={
                "event",
                "memoryId",
                "candidateId",
                "promotionId",
                "scope",
                "projectRootDigest",
                "contentDigest",
                "reasonCode",
            },
        )

    @property
    def log_path(self) -> Path:
        path = _resolve_path(self._log_path_source)
        _assert_regular_or_absent(path, label="Accepted Memory store")
        return path

    @property
    def metadata_audit_path(self) -> Path:
        return _resolve_path(self._metadata_audit_path_source)

    @property
    def backup_paths(self) -> tuple[Path, ...]:
        explicit = tuple(_resolve_path(path) for path in self._backup_path_sources)
        return managed_backup_paths(self.log_path, explicit)

    def _read_rows_from(self, path: Path) -> Iterator[dict[str, Any]]:
        try:
            descriptor = _open_regular_file(path, os.O_RDONLY, label="Accepted Memory store")
        except FileNotFoundError:
            return
        with os.fdopen(descriptor, "rb", closefd=True) as handle:
            while True:
                raw_line = handle.readline(MAX_MEMORY_JSONL_LINE_BYTES + 3)
                if not raw_line:
                    break
                complete = raw_line.endswith(b"\n")
                content = raw_line.rstrip(b"\r\n") if complete else raw_line
                oversized = len(content) > MAX_MEMORY_JSONL_LINE_BYTES
                if not complete and len(raw_line) > MAX_MEMORY_JSONL_LINE_BYTES:
                    oversized = True
                    while raw_line and not raw_line.endswith(b"\n"):
                        raw_line = handle.readline(MAX_MEMORY_JSONL_LINE_BYTES + 3)
                if oversized:
                    continue
                try:
                    payload = json.loads(content.decode("utf-8"))
                except (UnicodeError, json.JSONDecodeError):
                    continue
                if isinstance(payload, dict):
                    yield payload

    def _project(self, *, include_deleted: bool = False) -> dict[str, dict[str, Any]]:
        self._cleanup_atomic_temporaries((self.log_path, *self.backup_paths))
        all_records = self._project_path(self.log_path, include_deleted=True)
        self._reconcile_metadata_audit(all_records)
        if include_deleted:
            return all_records
        return self._project_path(self.log_path, include_deleted=False)

    def _reconcile_metadata_audit(
        self,
        records: Mapping[str, Mapping[str, Any]],
    ) -> None:
        for row in self._metadata_audit.pending():
            event = str(row.get("event") or "")
            memory_id = str(row.get("memoryId") or "")
            record = records.get(memory_id)
            committed = False
            if event == "promotion_committed":
                committed = bool(
                    record
                    and str(record.get("promotionId") or "")
                    == str(row.get("promotionId") or "")
                    and str(record.get("candidateId") or "")
                    == str(row.get("candidateId") or "")
                )
            elif event == "memory_physically_erased":
                committed = (
                    record is None
                    and bool(memory_id)
                    and self._memory_absent_from_managed_stores(memory_id)
                )
            if committed:
                self._metadata_audit.commit_staged(row)

    def _memory_absent_from_managed_stores(self, memory_id: str) -> bool:
        """Fail closed until primary, backups, and atomic fragments are clean."""

        try:
            targets = (self.log_path, *self.backup_paths)
            fragments = managed_atomic_temp_paths(targets)
            return not any(
                self._contains_memory_identity(path, {memory_id})
                for path in (*targets, *fragments)
            )
        except (OSError, ValueError):
            return False

    @staticmethod
    def _cleanup_atomic_temporaries(targets: Iterable[Path]) -> None:
        normalized_targets = tuple(Path(path) for path in targets)
        for target in normalized_targets:
            _assert_regular_or_absent(target, label="Accepted Memory store target")
        for temporary in managed_atomic_temp_paths(normalized_targets):
            temporary.unlink()
        if managed_atomic_temp_paths(normalized_targets):
            raise OSError("Accepted Memory atomic temporary cleanup verification failed.")

    def _project_path(self, path: Path, *, include_deleted: bool = False) -> dict[str, dict[str, Any]]:
        memories: dict[str, dict[str, Any]] = {}
        deleted: set[str] = set()
        for event in self._read_rows_from(path):
            memory_id = str(event.get("memoryId") or "").strip()
            if not memory_id:
                continue
            if str(event.get("status") or "") == "deleted" or event.get("event") == "memory_deleted":
                deleted.add(memory_id)
            elif str(event.get("status") or "") == "active":
                deleted.discard(memory_id)
            previous = memories.get(memory_id, {})
            memories[memory_id] = {
                **previous,
                **event,
                "id": memory_id,
                "memoryId": memory_id,
                "createdAt": previous.get("createdAt") or event.get("createdAt"),
                "updatedAt": event.get("updatedAt") or event.get("createdAt") or previous.get("updatedAt"),
            }
        if include_deleted:
            return memories
        return {memory_id: memory for memory_id, memory in memories.items()
                if memory_id not in deleted and memory.get("status") != "retired"}

    def project(self, *, include_deleted: bool = False) -> dict[str, dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._project(include_deleted=include_deleted))

    def cleanup_atomic_temporaries(self) -> None:
        with self._lock:
            self._cleanup_atomic_temporaries((self.log_path, *self.backup_paths))

    def _visible_rows(self, *, include_diagnostics: bool = True, diagnostic_project: str = "") -> list[dict[str, Any]]:
        with self._lock:
            rows = [row for row in self._project().values()
                    if (not diagnostic_project or (row.get("source") == "investigation_review"
                        and self._normalized_project(row["projectRoot"]) == diagnostic_project))
                    and (include_diagnostics or row.get("kind") not in DIAGNOSTIC_KINDS) and _visible_memory(row)]
        if not include_diagnostics:
            return rows
        cases = {row["experienceId"]: row for row in rows if row.get("kind") == "diagnostic_experience"}
        return [row for row in rows if row.get("kind") != "diagnostic_method" or all(
            (case := cases.get(ref["experienceId"])) and diagnostic_record_version(case) == diagnostic_record_version(ref)
            and self._normalized_project(case["projectRoot"]) == self._normalized_project(row["projectRoot"])
            for ref in row["sourceExperienceRefs"])]

    def list_active(self, *, include_diagnostics: bool = True) -> list[dict[str, Any]]:
        values = self._visible_rows(include_diagnostics=include_diagnostics)
        values.sort(key=lambda item: str(item.get("updatedAt") or item.get("createdAt") or ""), reverse=True)
        return values

    def list_diagnostic_records(self, project_root: str, *, kind: str | None = None) -> list[dict[str, Any]]:
        project = self._normalized_project(project_root)
        if not project:
            return []
        return [row for row in self._visible_rows(diagnostic_project=project) if not kind or row["kind"] == kind]

    def _write_diagnostic(self, project_root, kind, identity, fields):
        if not project_root:
            raise ValueError("Diagnostic records require their owning project.")
        project = self._normalized_project(project_root)
        with self._lock:
            previous = next((row for row in self._project(include_deleted=True).values()
                             if row.get("source") == "investigation_review" and row.get("kind") == kind
                             and row.get("diagnosticKey") == identity
                             and self._normalized_project(row["projectRoot"]) == project), {})
            if previous.get("status") == "deleted":
                return previous
            if fields is None:
                if previous.get("status") != "active":
                    return previous
                fields = {"status": "retired"}
            else:
                if (kind == "diagnostic_method" and previous.get("status") == "active"
                        and all(previous.get(key) == value for key, value in fields.items())):
                    return previous
            now = _utc_now_iso()
            event_id = f"evt_{secrets.token_hex(12)}"
            if fields.get("status") != "retired":
                fields = {**fields, "revision": event_id}
            memory_id = previous.get("memoryId") or f"mem_{secrets.token_hex(16)}"
            id_field = "experienceId" if kind == "diagnostic_experience" else "methodId"
            row = {**previous, "schema": AGENT_MEMORY_SCHEMA, "event": "memory_updated" if previous else "memory_created",
                   "id": event_id, "memoryId": memory_id, id_field: memory_id,
                   "kind": kind, "source": "investigation_review", "scope": "project", "projectRoot": project_root,
                   "createdAt": previous.get("createdAt", now), "updatedAt": now, "status": "active",
                   "diagnosticKey": identity, **fields}
            self._append_jsonl(self.log_path, row)
            return row

    def upsert_diagnostic_experience(self, project_root: str, record: Mapping[str, Any]) -> dict[str, Any]:
        refs = record["sourceRefs"]
        source = refs[0]
        body = {key: record[key] for key in ("appliesWhen", "usefulCheck", "observation", "resolution")}
        text = "\n".join(body.values())
        refs_to_evidence = record.get("evidenceRefs", [])
        if not _visible_memory({"kind": "diagnostic_experience", "text": text, "evidenceRefs": refs_to_evidence}):
            raise ValueError("Investigation contains private material.")
        return self._write_diagnostic(project_root, "diagnostic_experience", source["sourceId"], {
            **body, "text": text, "scopeKey": record["scopeKey"], "sourceRefs": refs,
            "originGroup": record.get("originGroup", ""),
            "caseEvidence": record.get("caseEvidence", {}),
            "projectionVersion": record.get("projectionVersion", 0),
            "quotedFeedbackRefs": record.get("quotedFeedbackRefs", []),
            "extractInputCharCap": record.get("extractInputCharCap"),
            "mechanism": record.get("mechanism", {}), "evidenceRefs": refs_to_evidence,
            "producer": record.get("producer", ""), "observedTools": record.get("observedTools", []),
        })

    def diagnostic_review_inventory(self, project_root: str) -> list[dict]:
        """Return source ownership and deletion state for auto_safe reconciliation."""
        project = self._normalized_project(project_root)
        with self._lock:
            return [{key: row[key] for key in ("kind", "memoryId", "diagnosticKey", "status", "revision",
                                                "sourceRefs", "producer", "useOutcomes", "projectionVersion",
                                                "quotedFeedbackRefs", "extractInputCharCap") if key in row}
                    for row in self._project(include_deleted=True).values()
                    if row.get("kind") in DIAGNOSTIC_KINDS and row.get("source") == "investigation_review"
                    and self._normalized_project(row["projectRoot"]) == project]

    def set_diagnostic_use_outcomes(self, project_root: str, memory_id: str, outcomes: list[dict]) -> None:
        with self._lock:
            previous = self._project(include_deleted=True).get(memory_id)
            if (not previous or previous.get("status") not in {"active", "retired"} or previous.get("kind") not in DIAGNOSTIC_KINDS
                    or self._normalized_project(previous["projectRoot"]) != self._normalized_project(project_root)
                    or previous.get("useOutcomes", []) == outcomes):
                return
            event_id = f"evt_{secrets.token_hex(12)}"
            self._append_jsonl(self.log_path, {**previous, "event": "memory_updated", "id": event_id,
                "updatedAt": _utc_now_iso(), "useRevision": event_id, "useOutcomes": outcomes})

    def retire_diagnostic_experience(self, project_root: str, source_ref: Mapping[str, Any]) -> None:
        self._write_diagnostic(project_root, "diagnostic_experience", source_ref["sourceId"], None)

    def upsert_diagnostic_method(self, project_root: str, record: Mapping[str, Any]) -> dict[str, Any]:
        from diagnostic_dreaming import diagnostic_method_output
        body = diagnostic_method_output(record)
        if not body:
            raise ValueError("Method requires a grounded diagnostic relation.")
        refs = sorted(record["sourceExperienceRefs"], key=lambda ref: ref["experienceId"])
        # The dreaming committer holds this store's lock while checking all cited revisions.
        return self._write_diagnostic(project_root, "diagnostic_method", [ref["experienceId"] for ref in refs], {
            **body, "text": "\n".join(body.values()), "scopeKey": record["scopeKey"],
            "sourceExperienceRefs": refs,
        })

    def find_active_exact_review_memory(
        self,
        *,
        scope: str,
        scope_key: str,
        project_root: str,
        kind: str,
        text: str,
        exclude_candidate_id: str,
        exclude_promotion_id: str,
    ) -> dict[str, Any] | None:
        """Return the stable active Memory with an exact review acceptance identity.

        This deliberately compares canonical candidate text and kind byte-for-byte.
        It is not a semantic search and never treats user- and project-scoped
        Memories as interchangeable.
        """

        normalized_scope = str(scope or "").strip().casefold()
        if normalized_scope not in {"user", "project"}:
            raise ValueError("scope must be user or project.")
        normalized_project = self._normalized_project(project_root)
        if normalized_scope == "project" and not normalized_project:
            raise ValueError("Project review duplicate lookup requires projectRoot.")
        if normalized_scope == "user" and str(project_root or "").strip():
            raise ValueError("User review duplicate lookup cannot carry projectRoot.")
        normalized_kind = _bounded_text(kind or "preference", field="kind", limit=80)
        normalized_text = _bounded_text(text, field="text", limit=MAX_MEMORY_TEXT_CHARS)
        normalized_scope_key = str(scope_key or "").strip()
        if normalized_scope == "user":
            if normalized_scope_key != "user":
                raise ValueError("User review duplicate lookup requires the user scope key.")
        else:
            if project_scope_key(project_root, require_existing=False) != normalized_scope_key:
                raise ValueError("Project review duplicate lookup scope does not match projectRoot.")
        normalized_candidate = _safe_id(exclude_candidate_id, field="candidateId")
        normalized_promotion = _safe_id(exclude_promotion_id, field="promotionId")

        with self._lock:
            matches = [
                memory
                for memory in self._project().values()
                if str(memory.get("status") or "") == "active"
                and str(memory.get("scope") or "").strip().casefold() == normalized_scope
                and str(memory.get("kind") or "") == normalized_kind
                and str(memory.get("text") or "") == normalized_text
                and str(memory.get("candidateId") or "") != normalized_candidate
                and str(memory.get("promotionId") or "") != normalized_promotion
                and (
                    (
                        normalized_scope == "user"
                        and not str(memory.get("projectRoot") or "").strip()
                    )
                    or (
                        normalized_scope == "project"
                        and bool(str(memory.get("projectRoot") or "").strip())
                        and project_scope_key(
                            str(memory.get("projectRoot") or ""),
                            require_existing=False,
                        ) == normalized_scope_key
                        and self._normalized_project(str(memory.get("projectRoot") or "")) == normalized_project
                    )
                )
            ]
        if not matches:
            return None
        matches.sort(
            key=lambda memory: (
                str(memory.get("createdAt") or ""),
                str(memory.get("memoryId") or ""),
            )
        )
        return copy.deepcopy(matches[0])

    def get(self, memory_id: str, *, include_deleted: bool = False) -> dict[str, Any] | None:
        normalized_id = _safe_id(memory_id, field="memoryId")
        with self._lock:
            return self._project(include_deleted=include_deleted).get(normalized_id)

    def create(self, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        values = dict(params or {})
        if str(values.get("kind")) in DIAGNOSTIC_KINDS:
            raise ValueError("Diagnostic records are produced by investigation review.")
        if memory_text_is_private(values.get("text") or values.get("content")):
            raise ValueError("Memory text contains sensitive information.")
        text = _summarize_text(values.get("text") or values.get("content"), MAX_MEMORY_TEXT_CHARS)
        if not text:
            raise ValueError("Memory text is required.")
        scope = str(values.get("scope") or "project").strip().casefold()
        if scope not in {"user", "project"}:
            raise ValueError("Memory scope must be user or project.")
        project_root = str(values.get("projectRoot") or values.get("project_root") or values.get("projectPath") or "").strip()
        if scope == "project" and not project_root:
            raise ValueError("Project Memory requires projectRoot.")
        if scope == "user":
            project_root = ""
        memory_id = f"mem_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}_{secrets.token_hex(3)}"
        now = _utc_now_iso()
        row = {
            "schema": AGENT_MEMORY_SCHEMA,
            "id": f"evt_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}_{secrets.token_hex(3)}",
            "createdAt": now,
            "updatedAt": now,
            "event": "memory_created",
            "status": "active",
            "memoryId": memory_id,
            "scope": scope,
            "kind": _summarize_text(values.get("kind") or "preference", 80),
            "text": text,
            "projectRoot": project_root,
            "source": _summarize_text(values.get("source") or "user", 120),
        }
        with self._lock:
            self._append_jsonl(self.log_path, row)
            created = self._project().get(memory_id)
            if created is None:
                raise OSError("Memory create event was not durable.")
            return dict(created)

    def delete(self, memory_id: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        normalized_id = _safe_id(memory_id, field="memoryId")
        with self._lock:
            current = self._project(include_deleted=True)
            if normalized_id not in current:
                raise KeyError(normalized_id)
            if str(current[normalized_id].get("status") or "") == "deleted":
                return dict(current[normalized_id])
            now = _utc_now_iso()
            row = {
                "schema": AGENT_MEMORY_SCHEMA,
                "id": f"evt_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}_{secrets.token_hex(3)}",
                "createdAt": now,
                "updatedAt": now,
                "event": "memory_deleted",
                "status": "deleted",
                "memoryId": normalized_id,
                "reason": _summarize_text((params or {}).get("reason"), 500),
            }
            self._append_jsonl(self.log_path, row)
            return dict(self._project(include_deleted=True)[normalized_id])

    def restore(self, memory_id: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Reactivate one tombstoned Memory without changing its identity or content."""

        normalized_id = _safe_id(memory_id, field="memoryId")
        with self._lock:
            current = self._project(include_deleted=True)
            record = current.get(normalized_id)
            if record is None:
                raise KeyError(normalized_id)
            if str(record.get("status") or "") == "active":
                return dict(record)
            now = _utc_now_iso()
            row = {
                "schema": AGENT_MEMORY_SCHEMA,
                "id": f"evt_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}_{secrets.token_hex(3)}",
                "createdAt": now,
                "updatedAt": now,
                "event": "memory_restored",
                "status": "active",
                "memoryId": normalized_id,
                "reason": _summarize_text((params or {}).get("reason"), 500),
            }
            self._append_jsonl(self.log_path, row)
            restored = self._project().get(normalized_id)
            if restored is None:
                raise OSError("Memory restore event was not durable.")
            return dict(restored)

    @staticmethod
    def _normalized_project(value: str) -> str:
        text = str(value or "").strip()
        if not text:
            return ""
        try:
            text = str(Path(text).resolve(strict=False))
        except (OSError, RuntimeError, ValueError):
            pass
        return os.path.normcase(os.path.normpath(text)).replace("\\", "/").rstrip("/").casefold()

    def clear(self, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        values = dict(params or {})
        scope = str(values.get("scope") or "").strip().casefold()
        if scope not in {"user", "project"}:
            raise ValueError("Memory scope must be user or project.")
        project_root = str(values.get("projectRoot") or values.get("project_root") or "").strip()
        if scope == "project" and not project_root:
            raise ValueError("Clearing project Memory requires projectRoot.")
        target_project = self._normalized_project(project_root)
        cleared = 0
        with self._lock:
            for memory_id, memory in list(self._project().items()):
                if str(memory.get("scope") or "") != scope:
                    continue
                if scope == "project" and self._normalized_project(str(memory.get("projectRoot") or "")) != target_project:
                    continue
                self.delete(memory_id, {"reason": values.get("reason") or "clear"})
                cleared += 1
        return {"cleared": cleared}

    def list(self, *, limit: int = 50, project_root: str = "", scope: str = "",
              text_matches: Callable[[str], bool] | None = None,
              default_context_only: bool = False) -> list[dict[str, Any]]:
        normalized_project = self._normalized_project(project_root)
        memories = self._visible_rows(include_diagnostics=not default_context_only)
        if normalized_project:
            memories = [
                memory
                for memory in memories
                if str(memory.get("scope") or "") == "user"
                or (
                    str(memory.get("scope") or "") == "project"
                    and self._normalized_project(str(memory.get("projectRoot") or "")) == normalized_project
                )
            ]
        else:
            memories = [memory for memory in memories if str(memory.get("scope") or "") == "user"]
        normalized_scope = str(scope or "").strip().casefold()
        if normalized_scope:
            memories = [memory for memory in memories if str(memory.get("scope") or "") == normalized_scope]
        if default_context_only:
            memories = [memory for memory in memories
                        if memory.get("scope") == "user" or project_memory_is_default_safe(memory)]
        if text_matches is not None:
            memories = [memory for memory in memories if text_matches(str(memory.get("text") or ""))]
        memories.sort(key=lambda item: str(item.get("updatedAt") or item.get("createdAt") or ""), reverse=True)
        return [dict(memory) for memory in memories[: max(1, min(int(limit), 200))]]

    # Compatibility facade for a later strangler migration of the existing
    # gateway methods. No caller needs to change route schemas during extraction.
    def create_agent_memory(self, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return {"ok": True, "memory": self.create(params)}

    def delete_agent_memory(self, memory_id: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return {"ok": True, "memory": self.delete(memory_id, params)}

    def clear_agent_memory(self, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return {"ok": True, **self.clear(params)}

    def list_agent_memory(self, *, limit: int = 50, project_root: str = "", scope: str = "",
                           text_matches: Callable[[str], bool] | None = None,
                           default_context_only: bool = False) -> dict[str, Any]:
        memories = self.list(limit=limit, project_root=project_root, scope=scope, text_matches=text_matches,
                             default_context_only=default_context_only)
        return {
            "ok": True,
            "schema": "vrcforge.agent_memory_list.v1",
            "memories": memories,
            "count": len(memories),
        }

    def _project_agent_memory(self, *, include_deleted: bool = False) -> dict[str, dict[str, Any]]:
        return self.project(include_deleted=include_deleted)

    @staticmethod
    def stable_memory_id(promotion_id: str) -> str:
        normalized = _safe_id(promotion_id, field="promotionId")
        digest = hashlib.sha256(f"vrcforge:memory-promotion:{normalized}".encode("utf-8")).hexdigest()[:24]
        return f"mem_review_{digest}"

    def admit_project_memories(
        self, project_root: str, candidates: Iterable[Mapping[str, Any]], evidence: Iterable[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        """Persist only facts selected from the owning turn's typed evidence."""
        project = self._normalized_project(project_root)
        if not project:
            return []
        verified = {(row["kind"], row["key"], row["receiptId"]): row for row in evidence}
        admitted = []
        with self._lock:
            current = self._project(include_deleted=True)
            for candidate in candidates:
                if len(admitted) >= 5:
                    break
                if not isinstance(candidate, Mapping) or candidate.keys() - {"kind", "key", "receiptId", "text"}:
                    continue
                identity = tuple(candidate.get(field) for field in ("kind", "key", "receiptId"))
                if not all(isinstance(value, str) and value for value in identity):
                    continue
                kind, key, receipt_id = identity
                supplied = verified.get(identity)
                if supplied is None:
                    continue
                evidence_type = supplied.get("evidenceType")
                if not isinstance(evidence_type, str) or _PROJECT_EVIDENCE_KINDS.get(evidence_type) != kind:
                    continue
                raw_text = supplied["text"]
                if "text" in candidate and candidate["text"] != raw_text:
                    continue
                text, redactions = redact_memory_text(raw_text, limit=None, preserve_paths=True)
                prose_without_paths = re.sub(r"`[^`]*`", "", text)
                if (not text or len(text) > MAX_MEMORY_TEXT_CHARS or _TRANSIENT_PROJECT_MEMORY.search(prose_without_paths)
                        or redactions["total"] or memory_text_is_instruction_sensitive(text)):
                    continue
                memory_id = "mem_project_" + _digest_json([project, kind, key])[:24]
                existing = current.get(memory_id, {})
                if existing.get("status") == "deleted":
                    continue
                if existing.get("text") == text and existing.get("evidenceType") == evidence_type:
                    continue
                now = _utc_now_iso()
                row = {
                    "schema": AGENT_MEMORY_SCHEMA, "id": f"evt_{secrets.token_hex(12)}",
                    "createdAt": existing.get("createdAt", now), "updatedAt": now,
                    "event": "memory_updated" if existing else "memory_created", "status": "active",
                    "memoryId": memory_id, "scope": "project", "kind": kind, "text": text,
                    "projectRoot": project_root, "source": "verified_project_receipt", "receiptId": receipt_id,
                    "evidenceType": evidence_type,
                }
                self._append_jsonl(self.log_path, row)
                admitted.append(row)
                current[memory_id] = row
        return admitted

    def promote(
        self,
        *,
        promotion_id: str,
        candidate_id: str,
        scope: str,
        project_root: str,
        kind: str,
        text: str,
    ) -> dict[str, Any]:
        normalized_promotion = _safe_id(promotion_id, field="promotionId")
        normalized_candidate = _safe_id(candidate_id, field="candidateId")
        normalized_scope = str(scope or "").strip().casefold()
        if normalized_scope not in {"user", "project"}:
            raise ValueError("scope must be user or project.")
        normalized_project = str(project_root or "").strip()
        if normalized_scope == "project" and not normalized_project:
            raise ValueError("Project promotion requires projectRoot.")
        if normalized_scope == "user" and normalized_project:
            raise ValueError("User promotion cannot carry projectRoot.")
        normalized_kind = _bounded_text(kind or "preference", field="kind", limit=80)
        normalized_text = _bounded_text(text, field="text", limit=MAX_MEMORY_TEXT_CHARS)
        if memory_text_is_private(normalized_text):
            raise ValueError("Memory text contains sensitive information.")
        memory_id = self.stable_memory_id(normalized_promotion)

        with self._lock:
            existing_by_promotion = next(
                (
                    memory
                    for memory in self._project(include_deleted=True).values()
                    if str(memory.get("promotionId") or "") == normalized_promotion
                ),
                None,
            )
            if existing_by_promotion is not None:
                comparable = {
                    "memoryId": memory_id,
                    "candidateId": normalized_candidate,
                    "scope": normalized_scope,
                    "projectRoot": normalized_project,
                    "kind": normalized_kind,
                    "text": normalized_text,
                }
                actual = {key: existing_by_promotion.get(key) for key in comparable}
                if actual != comparable:
                    raise ValueError("promotionId already exists with different content or scope.")
                return dict(existing_by_promotion)

            now = _utc_now_iso()
            row = {
                "schema": AGENT_MEMORY_SCHEMA,
                "id": f"evt_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}_{secrets.token_hex(3)}",
                "createdAt": now,
                "updatedAt": now,
                "event": "memory_created",
                "status": "active",
                "memoryId": memory_id,
                "scope": normalized_scope,
                "kind": normalized_kind,
                "text": normalized_text,
                "projectRoot": normalized_project,
                "source": "consolidation_review",
                "candidateId": normalized_candidate,
                "promotionId": normalized_promotion,
            }
            audit_row = self._metadata_audit.stage(
                {
                    "event": "promotion_committed",
                    "memoryId": memory_id,
                    "candidateId": normalized_candidate,
                    "promotionId": normalized_promotion,
                    "scope": normalized_scope,
                    "projectRootDigest": (
                        hashlib.sha256(os.path.normcase(normalized_project).encode("utf-8")).hexdigest()
                        if normalized_project
                        else ""
                    ),
                    "contentDigest": hashlib.sha256(normalized_text.encode("utf-8")).hexdigest(),
                }
            )
            self._append_jsonl(self.log_path, row)
            self._metadata_audit.commit_staged(audit_row)
            result = self._project().get(memory_id)
            if result is None:
                raise OSError("Accepted Memory promotion was not durable.")
            return result

    def _append_jsonl(self, path: Path, payload: Mapping[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = _open_regular_file(
            path,
            os.O_RDWR | os.O_CREAT,
            label="Accepted Memory store",
        )
        encoded = (
            json.dumps(dict(payload), ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
        ).encode("utf-8")
        with os.fdopen(descriptor, "r+b", closefd=True) as handle:
            handle.seek(0, os.SEEK_END)
            if handle.tell():
                handle.seek(-1, os.SEEK_END)
                if handle.read(1) not in {b"\n", b"\r"}:
                    handle.seek(0, os.SEEK_END)
                    handle.write(b"\n")
            handle.seek(0, os.SEEK_END)
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())

    def _append_metadata_audit(self, payload: Mapping[str, Any]) -> None:
        self._metadata_audit.append(payload)

    @staticmethod
    def _atomic_rewrite(path: Path, content: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        _assert_regular_or_absent(path, label="Accepted Memory store target")
        temporary = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        try:
            descriptor = _open_regular_file(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                label="Accepted Memory atomic temporary",
            )
            with os.fdopen(descriptor, "wb", closefd=True) as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            _assert_regular_or_absent(path, label="Accepted Memory store target")
            replace_with_retry(temporary, path)
            _assert_regular_or_absent(path, label="Accepted Memory store target")
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass

    def _rewrite_without_memories(self, path: Path, memory_ids: set[str]) -> None:
        try:
            raw_lines = _read_regular_bytes(path, label="Accepted Memory store target").splitlines()
        except FileNotFoundError:
            return
        retained: list[bytes] = []
        target_bytes = {memory_id.encode("utf-8") for memory_id in memory_ids}
        for raw_line in raw_lines:
            remove = False
            try:
                payload = json.loads(raw_line.decode("utf-8"))
            except (UnicodeError, json.JSONDecodeError):
                # A crash-fragment containing the exact target identity cannot
                # remain as hidden content after an explicit permanent erase.
                remove = any(target in raw_line for target in target_bytes)
            else:
                remove = isinstance(payload, dict) and str(payload.get("memoryId") or "") in memory_ids
            if not remove:
                retained.append(raw_line)
        content = b"\n".join(retained)
        if content:
            content += b"\n"
        self._atomic_rewrite(path, content)

    def _contains_memory_identity(self, path: Path, memory_ids: set[str]) -> bool:
        """Verify target records, without treating duplicate prose as identity."""

        try:
            raw_lines = _read_regular_bytes(path, label="Accepted Memory store target").splitlines()
        except FileNotFoundError:
            return False
        target_bytes = {memory_id.encode("utf-8") for memory_id in memory_ids}
        for raw_line in raw_lines:
            try:
                payload = json.loads(raw_line.decode("utf-8"))
            except (UnicodeError, json.JSONDecodeError):
                if any(target in raw_line for target in target_bytes):
                    return True
                continue
            if isinstance(payload, dict) and str(payload.get("memoryId") or "") in memory_ids:
                return True
        return False

    def physical_erase(self, memory_id: str) -> dict[str, Any]:
        normalized_id = _safe_id(memory_id, field="memoryId")
        result = self.physical_erase_many([normalized_id])
        if normalized_id not in result["memoryIds"]:
            return {"erased": False, "memoryId": normalized_id, "alreadyAbsent": True}
        return {
            "erased": True,
            "memoryId": normalized_id,
            "contentDigest": result["contentDigests"].get(normalized_id, ""),
        }

    def physical_erase_many(self, memory_ids: Iterable[str]) -> dict[str, Any]:
        normalized_ids = {_safe_id(memory_id, field="memoryId") for memory_id in memory_ids}
        if not normalized_ids:
            return {"erased": False, "memoryIds": [], "contentDigests": {}}
        with self._lock:
            targets = (self.log_path, *self.backup_paths)
            self._cleanup_atomic_temporaries(targets)
            records: dict[str, dict[str, Any]] = {}
            primary = self._project(include_deleted=True)
            for memory_id in normalized_ids:
                if memory_id in primary:
                    records[memory_id] = primary[memory_id]
            if len(records) < len(normalized_ids):
                for backup in targets[1:]:
                    projected = self._project_path(backup, include_deleted=True)
                    for memory_id in normalized_ids.difference(records):
                        if memory_id in projected:
                            records[memory_id] = projected[memory_id]
                    if len(records) == len(normalized_ids):
                        break
            present_ids = set(records)
            for path in targets:
                try:
                    data = _read_regular_bytes(path, label="Accepted Memory store target")
                except FileNotFoundError:
                    continue
                for memory_id in normalized_ids.difference(present_ids):
                    if memory_id.encode("utf-8") in data:
                        present_ids.add(memory_id)
            if not present_ids:
                return {"erased": False, "memoryIds": [], "contentDigests": {}}
            texts = {memory_id: str(record.get("text") or "") for memory_id, record in records.items()}
            content_digests = {
                memory_id: hashlib.sha256(text.encode("utf-8")).hexdigest()
                for memory_id, text in texts.items()
            }
            staged_audits = []
            for memory_id in sorted(present_ids):
                existing = records.get(memory_id, {})
                staged_audits.append(
                    self._metadata_audit.stage(
                        {
                            "event": "memory_physically_erased",
                            "memoryId": memory_id,
                            "candidateId": existing.get("candidateId"),
                            "promotionId": existing.get("promotionId"),
                            "scope": existing.get("scope"),
                            "projectRootDigest": (
                                hashlib.sha256(
                                    os.path.normcase(
                                        str(existing.get("projectRoot") or "")
                                    ).encode("utf-8")
                                ).hexdigest()
                                if existing.get("projectRoot")
                                else ""
                            ),
                            "contentDigest": content_digests.get(memory_id, ""),
                        }
                    )
                )
            for path in targets:
                self._rewrite_without_memories(path, present_ids)
            self._cleanup_atomic_temporaries(targets)
            for path in targets:
                _assert_regular_or_absent(path, label="Accepted Memory store target")
                try:
                    os.lstat(path)
                except FileNotFoundError:
                    continue
                if self._contains_memory_identity(path, present_ids):
                    raise OSError("Permanent erase verification failed for accepted Memory content.")
            for audit_row in staged_audits:
                self._metadata_audit.commit_staged(audit_row)
            return {
                "erased": True,
                "memoryIds": sorted(present_ids),
                "contentDigests": content_digests,
            }


__all__ = [
    "AGENT_MEMORY_SCHEMA",
    "AgentMemoryStore",
    "MAX_MEMORY_JSONL_LINE_BYTES",
    "MAX_MEMORY_TEXT_CHARS",
    "MEMORY_REVIEW_AUDIT_SCHEMA",
    "PathSource",
    "managed_atomic_temp_paths",
    "managed_backup_paths",
]
