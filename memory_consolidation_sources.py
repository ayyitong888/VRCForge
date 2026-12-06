"""Exact-scope source admission for VRCForge Memory Review.

The source adapter is intentionally narrow.  It accepts only documented,
first-party semantic projections and never traverses arbitrary payloads.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping
from urllib.parse import urlsplit

from context_compaction import redact_context_text


SOURCE_PROJECTION_SCHEMA = "vrcforge.memory_review_source.v1"
MAX_SOURCE_TEXT_CHARS = 2_000
MAX_SOURCE_ID_CHARS = 160
MAX_SOURCE_REVISION_CHARS = 120

_ALLOWED_SIGNAL_KINDS = frozenset({"preference", "fact", "correction", "decision"})
_ALWAYS_EXCLUDED_TYPES = frozenset(
    {
        "approval",
        "attachment",
        "background_goal",
        "capture",
        "compaction",
        "consolidator_output",
        "context_compaction",
        "cron",
        "diagnostic",
        "goal_delivery",
        "memory",
        "memory_candidate",
        "provider_payload",
        "provider_result",
        "question",
        "reminder",
        "schedule",
        "support",
        "system",
        "tool",
        "tool_result",
    }
)
_UNSAFE_SOURCE_STATUSES = frozenset(
    {
        "blocked",
        "cancelled",
        "denied",
        "dismissed",
        "failed",
        "incomplete",
        "pending",
        "rejected",
        "timed_out",
    }
)
_SECRET_QUERY_KEY = re.compile(
    r"(?i)(?:^|[_-])(?:api[_-]?key|access[_-]?token|auth|authorization|credential|password|passwd|secret|token)(?:$|[_-])"
)
_URL_PATTERN = re.compile(r"(?i)\bhttps?://[^\s<>\"']+")
_WHITESPACE_PATTERN = re.compile(r"[\t\f\v ]+")


class ScopeResolutionError(ValueError):
    """Raised when a requested Memory scope is missing, ambiguous, or unauthorized."""


class SourceAdmissionError(ValueError):
    """Raised when an otherwise eligible source violates its scope contract."""


@dataclass(frozen=True)
class MemoryScope:
    kind: str
    scope_key: str
    project_root: str = ""

    def as_storage_dict(self) -> dict[str, str]:
        payload = {"kind": self.kind, "scopeKey": self.scope_key}
        if self.kind == "project":
            payload["projectRootDigest"] = self.scope_key.removeprefix("project:")
        return payload


@dataclass(frozen=True)
class SourceProjection:
    source_type: str
    source_id: str
    source_revision: str
    source_digest: str
    kind: str
    text: str
    scope: MemoryScope
    observed_at: str = ""
    origin_group: str = ""
    source_chat_id: str = ""
    producer: str = ""
    evidence_refs: tuple[str, ...] = ()
    use_outcomes: tuple[dict, ...] = ()
    source_oversized: bool = False

    def reference(self) -> dict[str, str]:
        return {
            "sourceType": self.source_type,
            "sourceId": self.source_id,
            "sourceRevision": self.source_revision,
            **({"sourceDigest": self.source_digest} if self.source_digest else {}),
        }

    def as_provider_dict(self) -> dict[str, str]:
        payload = {
            "schema": SOURCE_PROJECTION_SCHEMA,
            "sourceType": self.source_type,
            "sourceId": self.source_id,
            "sourceRevision": self.source_revision,
            "sourceDigest": self.source_digest,
            "kind": self.kind,
            "text": self.text,
        }
        if self.observed_at:
            payload["observedAt"] = self.observed_at
        return payload


def _canonical_json_digest(value: Any) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def normalize_project_root(value: str, *, require_existing: bool = True) -> str:
    raw = str(value or "").strip().strip('"')
    if not raw:
        raise ScopeResolutionError("Project Memory Review requires one project root.")
    try:
        resolved = Path(raw).expanduser().resolve(strict=False)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ScopeResolutionError("Project root could not be normalized.") from exc
    if require_existing and (not resolved.exists() or not resolved.is_dir()):
        raise ScopeResolutionError("Project root does not exist or is not a directory.")
    normalized = os.path.normcase(os.path.normpath(str(resolved))).replace("\\", "/").rstrip("/")
    if not normalized:
        raise ScopeResolutionError("Project root could not be normalized.")
    return normalized.casefold()


def project_scope_key(project_root: str, *, require_existing: bool = True) -> str:
    normalized = normalize_project_root(project_root, require_existing=require_existing)
    return "project:" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def resolve_memory_scope(
    scope: str,
    project_root: str = "",
    *,
    authorized_project_roots: Iterable[str] | None = None,
    require_existing: bool = True,
) -> MemoryScope:
    normalized_scope = str(scope or "").strip().casefold().replace("-", "_")
    if normalized_scope == "user":
        if str(project_root or "").strip():
            raise ScopeResolutionError("Project material cannot be resolved as user Memory.")
        return MemoryScope(kind="user", scope_key="user")
    if normalized_scope != "project":
        raise ScopeResolutionError("Memory Review scope must be user or project.")

    normalized_root = normalize_project_root(project_root, require_existing=require_existing)
    if authorized_project_roots is not None:
        authorized: set[str] = set()
        for candidate in authorized_project_roots:
            try:
                authorized.add(normalize_project_root(candidate, require_existing=require_existing))
            except ScopeResolutionError:
                continue
        if normalized_root not in authorized:
            raise ScopeResolutionError("Project root is not in the authorized scope set.")
    return MemoryScope(
        kind="project",
        scope_key="project:" + hashlib.sha256(normalized_root.encode("utf-8")).hexdigest(),
        project_root=normalized_root,
    )


def _redact_url(match: re.Match[str]) -> str:
    raw = match.group(0)
    trailing = ""
    while raw and raw[-1] in ".,;:!?)]}" and not raw.endswith("/[REDACTED_URL]"):
        trailing = raw[-1] + trailing
        raw = raw[:-1]
    try:
        parsed = urlsplit(raw)
        hostname = parsed.hostname or ""
        if not hostname:
            return "[REDACTED_URL]" + trailing
        port = parsed.port
    except (TypeError, ValueError):
        return "[REDACTED_URL]" + trailing
    host = hostname.casefold()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    if port is not None:
        host = f"{host}:{port}"
    # Only the scheme and host are useful diagnostic context. User info,
    # path, query, and fragment may all carry private material.
    return f"{parsed.scheme.casefold()}://{host}/[REDACTED_URL]" + trailing


def redact_memory_text(value: Any, *, limit: int | None = MAX_SOURCE_TEXT_CHARS,
                       preserve_paths: bool = False) -> tuple[str, dict[str, int]]:
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 1):
        raise ValueError("limit must be a positive integer or None")
    raw = str(value or "")
    url_count = len(_URL_PATTERN.findall(raw))
    text = _URL_PATTERN.sub(_redact_url, raw)
    text, report = redact_context_text(text, preserve_paths=preserve_paths)
    text = text.replace("\x00", "")
    if not preserve_paths:
        text = "\n".join(_WHITESPACE_PATTERN.sub(" ", line).strip() for line in text.splitlines())
        text = "\n".join(line for line in text.splitlines() if line).strip()
    if limit is not None and len(text) > limit:
        text = text[: max(0, limit - 1)].rstrip() + "…"
    report["urls"] = url_count
    report["total"] = int(report.get("total", 0)) + url_count
    return text, report


def _bounded_identifier(value: Any, *, field: str, limit: int) -> str:
    text = str(value or "").strip()
    if not text or len(text) > limit or any(character in text for character in "\r\n\x00"):
        raise SourceAdmissionError(f"{field} is missing or invalid.")
    redacted, report = redact_memory_text(text, limit=limit)
    if int(report.get("total", 0)) or redacted != text:
        raise SourceAdmissionError(f"{field} failed the privacy boundary.")
    return text


def _bounded_observed_at(value: Any) -> str:
    text = str(value or "").strip()
    if not text or len(text) > 80 or any(character in text for character in "\r\n\x00"):
        return ""
    try:
        datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return ""
    return text


def _source_project_matches(source: Mapping[str, Any], scope: MemoryScope) -> bool:
    raw_project = str(
        source.get("projectRoot")
        or source.get("project_root")
        or source.get("projectPath")
        or ""
    ).strip()
    if scope.kind == "user":
        return not raw_project
    if not raw_project:
        return False
    try:
        return project_scope_key(raw_project) == scope.scope_key
    except ScopeResolutionError:
        return False


def _readback_value(item):
    if type(item) in (bool, int, float):
        return True
    if isinstance(item, str):
        return 0 < len(item) <= 64 and all(c.isalnum() or c in "_.-" for c in item)
    if isinstance(item, list):
        return bool(item) and all(type(part) in (int, float) for part in item)
    # ComponentCrudCore.DescribeValue returns named coordinates for vectors,
    # quaternions and colors; shader property inspection returns numeric arrays.
    if isinstance(item, Mapping) and set(item) in ({"x", "y"}, {"x", "y", "z"}, {"x", "y", "z", "w"}, {"r", "g", "b", "a"}):
        return all(type(part) in (int, float) for part in item.values())
    return False


def project_observation(value, container=""):
    """Project reported state from the original receipt while retaining its object and property."""
    if isinstance(value, list):
        return [clean for row in value if (clean := project_observation(row, container))]
    if not isinstance(value, Mapping):
        return {}
    fields, identifiers = {}, {}
    # The component reader identifies its property by path, the shader
    # inspector by name and type, and Animator conditions by parameter.
    domain_row = (value.get("preview") is not True and
                  (container in {"properties", "layers", "states", "conditions"} or
                   any(value.get(k) for k in ("propertyPath", "propertyName", "componentType", "rendererPath",
                                              "gameObjectPath", "materialAssetPath", "parameter", "parameterName"))
                   or (value.get("name") and value.get("type"))))
    for key, item in value.items():
        if key in {"expected", "preview", "desired", "arguments", "parameters", "input", "paging", "nextRequest"}:
            continue
        measured = (key.startswith(("actual", "current", "readback", "persisted"))
                    or key.endswith(("Visible", "Enabled", "Active")) or key in {"activeSelf", "activeInHierarchy", "enabled"}
                    or (domain_row and not key.startswith(("expected", "requested", "target", "preview"))
                        and (key in {"value", "state", "mode"} or key.endswith(("Value", "State", "Mode")))))
        if measured and _readback_value(item):
            fields[key] = item
        elif isinstance(item, str) and item and (key.endswith(("Path", "Ref", "Id", "Name"))
                                                  or key in {"name", "type", "valueType", "parameter", "componentType"}):
            identifiers[key] = item
        elif isinstance(item, (Mapping, list)):
            if nested := project_observation(item, key):
                fields[key] = nested
    return {**identifiers, **fields} if fields else {}


def _feedback_ref(row):
    return row.get("questionId") or row.get("inputId") or row.get("clientTurnId") or row.get("ref")


def select_investigation_attempts(case, fits):
    """Retain the latest observed result and a diagnostic turn with its evidence references."""
    if fits(case):
        return case
    selected = {key: case[key] for key in ("scopeKey", "ownerRef") if key in case}
    selected.update(excerpted=True, attempts=[], feedback=[], useOutcomes=[])
    if not fits(selected):
        return None
    attempts = case["attempts"]
    refs = {ref: i for i, row in enumerate(attempts) for ref in (row["actionRef"], row["evidenceRef"])}
    feedback = {_feedback_ref(row): row for row in case.get("feedback", [])}
    latest = next((i for i in reversed(range(len(attempts))) if not attempts[i]["observed"].get("unavailable")),
                  len(attempts) - 1 if attempts else None)
    kept = set()
    for key in ("desired", "issue", "next", "currentQuestion"):
        if case.get(key) and fits({**selected, key: case[key]}):
            selected[key] = case[key]
    if latest is not None:
        latest_attempt = attempts[latest]
        if not fits({**selected, "attempts": [latest_attempt]}):
            report = {key: value for key, value in latest_attempt["observed"].items() if key != "values"}
            if report:
                latest_attempt = {**latest_attempt, "observed": report, "excerpted": True}
        if fits({**selected, "attempts": [latest_attempt]}):
            selected["attempts"] = [latest_attempt]
            kept.add(latest)
            attempts = [latest_attempt if i == latest else row for i, row in enumerate(attempts)]
    if feedback:
        last_card = next((row for row in reversed(feedback.values()) if row.get("answer")), next(reversed(feedback.values())))
        if not fits({**selected, "feedback": [last_card]}):
            last_card = {**last_card, **{k: redact_memory_text(last_card[k], limit=300)[0]
                                        for k in ("answer", "question") if last_card.get(k)}, "excerpted": True}
        if fits({**selected, "feedback": [last_card]}):
            selected["feedback"] = [last_card]
    for key in ("observed", "userIntent", "remaining", "unavailableActionRefs"):
        if case.get(key) and fits({**selected, key: case[key]}):
            selected[key] = case[key]
    for use in reversed(case.get("useOutcomes", [])):
        action, observation = use.get("actionRef"), use.get("observationRef")
        trial = kept | ({refs[action]} if action in refs else set())
        cards = selected["feedback"]
        if observation in refs:
            trial.add(refs[observation])
        elif observation in feedback and feedback[observation] not in cards:
            cards = [*cards, feedback[observation]]
        group = {**selected, "attempts": [attempts[j] for j in sorted(trial)],
                 "feedback": cards, "useOutcomes": [use, *selected["useOutcomes"]]}
        if fits(group):
            selected, kept = group, trial
    priority = [i for i, row in enumerate(attempts) if row.get("disposition") or row.get("expected") or row["observed"].get("failure")]
    priority += [0] if attempts else []
    priority += list(reversed(range(len(attempts))))
    for i in dict.fromkeys(priority):
        trial = kept | {i}
        rows = [attempts[j] for j in sorted(trial)]
        if fits({**selected, "attempts": rows}):
            selected["attempts"] = rows
            kept = trial
    for row in case.get("feedback", []):
        if row not in selected["feedback"] and fits({**selected, "feedback": [*selected["feedback"], row]}):
            selected["feedback"].append(row)
    for row in case.get("unavailableAttempts", ()):
        items = [*selected.get("unavailableAttempts", ()), row]
        if fits({**selected, "unavailableAttempts": items}):
            selected["unavailableAttempts"] = items
    return selected if selected["attempts"] or any(row.get("answer") or row.get("resolution") for row in selected["feedback"]) else None


def _investigation_case(evidence):
    attempts = []
    for row in evidence.get("attempts", []):
        observed = row.get("observed")
        if not isinstance(observed, Mapping) or not row.get("evidenceRef") or not row.get("actionRef"):
            continue
        fields = observed.get("domainValues")
        actual = {"values": fields} if fields else {}
        if observed.get("effectReport"):
            actual["effectReport"] = observed["effectReport"]
        if observed.get("failure"):
            actual["failure"] = True
        attempts.append({"actionRef": row["actionRef"], "evidenceRef": row["evidenceRef"],
                         "expected": row.get("expected", ""), "observed": actual or {"unavailable": True},
                         **{k: row[k] for k in ("tool", "change", "disposition", "deliveryRefs") if row.get(k)},
                         "effect": row.get("operationEffect", ""), "status": observed.get("status", "")})
    feedback = [{k: row[k] for k in ("questionId", "inputId", "clientTurnId", "ref", "resolution", "unavailable",
                                     "question", "answer") if row.get(k)}
                for row in evidence.get("feedback", []) if _feedback_ref(row)]
    if not (attempts or any(row.get("answer") or row.get("resolution") for row in feedback)):
        return None
    return {"scopeKey": evidence.get("scopeKey", ""), "ownerRef": evidence.get("ownerRef", {}),
            "issue": str(evidence.get("issue") or "")[:300], "attempts": attempts, "feedback": feedback,
            **{k: evidence[k] for k in ("observed", "desired", "currentQuestion", "next", "remaining", "userIntent",
                                       "unavailableActionRefs", "unavailableAttempts") if evidence.get(k)},
            "useOutcomes": evidence.get("useOutcomes", [])}


def _build_projection(
    source: Mapping[str, Any],
    *,
    scope: MemoryScope,
    source_type: str,
    text_field: str,
    kind: str,
) -> SourceProjection:
    if not _source_project_matches(source, scope):
        raise SourceAdmissionError("Source project does not match the resolved Memory scope.")
    source_id = _bounded_identifier(source.get("sourceId") or source.get("id"), field="sourceId", limit=MAX_SOURCE_ID_CHARS)
    source_revision = _bounded_identifier(
        source.get("sourceRevision") or source.get("revision"),
        field="sourceRevision",
        limit=MAX_SOURCE_REVISION_CHARS,
    )
    # Admission defines source identity, not a display preview. Retain the full
    # safe source so downstream request pagination can reach its tail and a
    # tail-only edit cannot reuse the digest of a different source.
    source_oversized = False
    def redact_value(value: Any) -> Any:
        if isinstance(value, str):
            return redact_memory_text(value, limit=None)[0]
        if isinstance(value, list):
            return [redact_value(item) for item in value]
        if isinstance(value, dict):
            return {key: redact_value(item) for key, item in value.items()}
        return value

    if source_type in {"project_chat", "investigation_record"}:
        # Redact field values before JSON serialization: replacing a path in
        # escaped JSON text can otherwise leave an invalid escape sequence and
        # destroy the role boundaries used by evidence selection.
        conversation = source.get(text_field)
        if source_type == "project_chat":
            try:
                conversation = json.loads(str(conversation or ""))
            except (TypeError, ValueError) as exc:
                raise SourceAdmissionError("Project conversation evidence must be structured.") from exc
        redacted = redact_value(conversation)
        if source_type == "investigation_record" and redacted is not None:
            redacted = select_investigation_attempts(redacted, lambda case:
                len(json.dumps(case, ensure_ascii=False, separators=(",", ":"))) <= MAX_SOURCE_TEXT_CHARS)
            source_oversized = redacted is None
        redacted_text = ("" if source_type == "investigation_record" and redacted is None
                         else json.dumps(redacted, ensure_ascii=False, separators=(",", ":")))
    else:
        redacted_text, _report = redact_memory_text(source.get(text_field), limit=None)
    if not redacted_text and source_type != "investigation_record":
        raise SourceAdmissionError("Eligible source text is empty after redaction.")
    source_chat_id = (
        _bounded_identifier(source["chatId"], field="chatId", limit=MAX_SOURCE_ID_CHARS)
        if source_type == "user_chat" and source.get("chatId") else ""
    )
    # Investigation producers already own the evidence revision.
    source_digest = "" if source_type == "investigation_record" else _canonical_json_digest(
        {
            "scopeKey": scope.scope_key,
            "sourceType": source_type,
            "sourceId": source_id,
            "sourceRevision": source_revision,
            "kind": kind,
            "text": redacted_text,
            **({"chatId": source_chat_id} if source_chat_id else {}),
        }
    )
    supplied_digest = str(source.get("sourceDigest") or "").strip().casefold()
    if source_type == "validated_project_result":
        if not re.fullmatch(r"[0-9a-f]{64}", supplied_digest):
            raise SourceAdmissionError("Validated project evidence requires a stable sourceDigest.")
        source_digest = _canonical_json_digest({"projectionDigest": source_digest, "sourceDigest": supplied_digest})
    return SourceProjection(
        source_type=source_type,
        source_id=source_id,
        source_revision=source_revision,
        source_digest=source_digest,
        kind=kind,
        text=redacted_text,
        scope=scope,
        source_chat_id=source_chat_id,
        producer=str(source["producer"]) if source_type == "investigation_record" else "",
        evidence_refs=tuple(source.get("evidenceRefs", ())) if source_type == "investigation_record" else (),
        use_outcomes=tuple(redact_value(source["useOutcomes"])) if source_type == "investigation_record" else (),
        source_oversized=source_oversized,
        observed_at=_bounded_observed_at(source.get("observedAt") or source.get("completedAt")),
        origin_group=(
            _bounded_identifier(source.get("originGroup"), field="originGroup", limit=160)
            if str(source.get("originGroup") or "").strip()
            else ""
        ),
    )


def admit_memory_source(source: Mapping[str, Any], *, scope: MemoryScope) -> SourceProjection | None:
    if not isinstance(source, Mapping):
        return None
    source_type = str(source.get("sourceType") or source.get("type") or "").strip().casefold().replace("-", "_")
    if source_type in _ALWAYS_EXCLUDED_TYPES or not source_type:
        return None
    status = str(source.get("status") or "").strip().casefold().replace("-", "_")
    if source_type == "investigation_record":
        if (scope.kind != "project" or source.get("producer") not in {"internal", "external"}
                or not isinstance(source.get("evidence"), dict)):
            return None
        raw = source["evidence"]
        case = _investigation_case(raw)
        refs = ("experienceId", "workItemRef", "actionRef", "observationRef")
        uses = [{**row, **({"note": redact_memory_text(row["note"])[0]} if row.get("note") else {})}
                for row in raw.get("useOutcomes", ()) if row.get("attribution") != "unresolved"
                and all(isinstance(row.get(key), str) and row[key] for key in refs)]
        receipt_refs = {row.get(k) for row in raw.get("attempts", ()) for k in ("actionRef", "evidenceRef")}
        receipt_refs.update(ref for row in raw.get("attempts", ()) for ref in row.get("deliveryRefs", ()))
        receipt_refs.update(_feedback_ref(row) for row in raw.get("feedback", ()))
        locators = [ref for ref in raw.get("sources", ()) if ref not in receipt_refs]
        return _build_projection({**source, "evidence": case, "evidenceRefs": locators, "useOutcomes": uses},
                                 scope=scope, source_type=source_type, text_field="evidence", kind="investigation_record")

    if status in _UNSAFE_SOURCE_STATUSES:
        return None
    if source_type == "project_chat":
        if scope.kind != "project" or status != "completed":
            return None
        return _build_projection(source, scope=scope, source_type=source_type, text_field="text", kind="fact")

    if source_type == "user_chat":
        if str(source.get("role") or "").strip().casefold() != "user" or status != "completed":
            return None
        kind = str(source.get("signalKind") or "").strip().casefold().replace("-", "_")
        if kind not in _ALLOWED_SIGNAL_KINDS:
            return None
        if scope.kind == "user":
            requested_scope = str(source.get("memoryScope") or source.get("scope") or "").strip().casefold()
            if requested_scope != "user":
                return None
        return _build_projection(source, scope=scope, source_type=source_type, text_field="text", kind=kind)

    if source_type == "adopted_task":
        if scope.kind != "project" or status != "completed":
            return None
        decision = str(source.get("mergeDecision") or source.get("decision") or "").strip().casefold()
        if decision != "adopted" or not str(source.get("parentChatId") or "").strip():
            return None
        return _build_projection(source, scope=scope, source_type=source_type, text_field="summary", kind="decision")

    if source_type == "validated_project_result":
        if scope.kind != "project" or source.get("applied") is not True or source.get("validated") is not True:
            return None
        return _build_projection(source, scope=scope, source_type=source_type, text_field="summary", kind="fact")

    # Unknown source types are not forward-compatible by default. New source
    # adapters require a deliberate allowlist change and regression coverage.
    return None


def admit_memory_sources(
    sources: Iterable[Mapping[str, Any]],
    *,
    scope: MemoryScope,
) -> tuple[list[SourceProjection], dict[str, int]]:
    admitted: list[SourceProjection] = []
    excluded = 0
    invalid = 0
    for source in sources:
        try:
            projection = admit_memory_source(source, scope=scope)
        except SourceAdmissionError:
            invalid += 1
            continue
        if projection is None:
            excluded += 1
        else:
            admitted.append(projection)
    return admitted, {"admitted": len(admitted), "excluded": excluded, "invalid": invalid}


__all__ = [
    "MAX_SOURCE_TEXT_CHARS",
    "MemoryScope",
    "SOURCE_PROJECTION_SCHEMA",
    "ScopeResolutionError",
    "SourceAdmissionError",
    "SourceProjection",
    "admit_memory_source",
    "admit_memory_sources",
    "normalize_project_root",
    "project_scope_key",
    "redact_memory_text",
    "resolve_memory_scope",
]
