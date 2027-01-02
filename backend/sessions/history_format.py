"""Stable identities and validation shared by the history store and compaction."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import ntpath
import posixpath
import re
from typing import Any, Mapping

from agent_handoff_graph import map_handoff_graph_text, parse_handoff_graph, serialize_handoff_graph


RECEIPT_ID_PATTERN = r"^[A-Za-z0-9_.:-]{1,256}$"
NATIVE_TRANSACTION_PREFIX = "Historical tool transaction (data): "
COMPACTION_RECOVERY_SCHEMA = "vrcforge.context_compaction_recovery.v1"


def validate_provider_blocks(message: dict) -> None:
    """Preserve structured, route-private provider receipts for the next request."""
    for field in ("gemini_parts", "anthropic_content", "reasoning_details", "server_tool_calls", "annotations"):
        if field in message and (not isinstance(message[field], list) or any(not isinstance(item, dict) for item in message[field])):
            raise ValueError("native provider blocks must be object lists")
    if "grounding_metadata" in message and not isinstance(message["grounding_metadata"], dict):
        raise ValueError("native grounding metadata must be an object")
    if "pause_turn" in message and (message["pause_turn"] is not True or not message.get("anthropic_content")
                                    or message.get("tool_calls")):
        raise ValueError("native server tool continuation must carry the paused assistant blocks")


class NativeSnapshotChanged(ValueError):
    """The source history or its binding changed during compaction."""


class NativeSelectionChanged(ValueError):
    """The request was built before a concurrent tool selection update."""


@dataclass
class _RedactionReport:
    paths: int = 0
    secrets: int = 0
    avatar_blueprint_ids: int = 0

    @property
    def total(self) -> int:
        return self.paths + self.secrets + self.avatar_blueprint_ids

    def as_dict(self) -> dict[str, int]:
        return {
            "paths": self.paths,
            "secrets": self.secrets,
            "avatarBlueprintIds": self.avatar_blueprint_ids,
            "total": self.total,
        }


def _normalized_handoff_path(value: str) -> str:
    if ntpath.isabs(value) and ntpath.splitdrive(value)[0]:
        return ntpath.normcase(ntpath.normpath(value)).replace("\\", "/").rstrip("/")
    return posixpath.normpath(value).rstrip("/") if value.startswith("/") else ""


@dataclass
class _Redactor:
    report: _RedactionReport = field(default_factory=_RedactionReport)
    authorized_paths: frozenset[str] = frozenset()
    project_root: str = ""

    _pem_pattern = re.compile(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
        re.IGNORECASE | re.DOTALL,
    )
    _bearer_pattern = re.compile(r"\bBearer\s+[^\s,;]+", re.IGNORECASE)
    _assignment_pattern = re.compile(
        r"(?i)\b((?:[a-z0-9]+[_-])*(?:api[_-]?key|secret[_-]?access[_-]?key|access[_-]?token|"
        r"auth[_-]?token|refresh[_-]?token|token|authorization|client[_-]?secret|password|passwd|"
        r"secret|private[_-]?key))"
        r"([\"']?)\s*([:=])\s*(?:\"[^\"]*\"|'[^']*'|[^\s,;\"']+)"
    )
    _known_token_pattern = re.compile(
        r"(?<![\w-])(?:(?:sk-(?:proj-)?|gh[pousr]_|github_pat_|hf_|xox[baprs]-)[A-Za-z0-9_-]{4,}|"
        r"AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{20,})",
        re.IGNORECASE,
    )
    _jwt_pattern = re.compile(r"(?<![\w-])eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
    _avatar_pattern = re.compile(r"\bavtr_[A-Za-z0-9_-]{3,}\b", re.IGNORECASE)
    _quoted_path_pattern = re.compile(
        r"(?P<quote>[\"'`])(?P<path>(?:[A-Za-z]:[\\/]|/(?:Users|home|root|mnt|opt|var|tmp)/)[^\r\n\"'`]+)(?P=quote)",
        re.IGNORECASE,
    )
    _delimited_path_pattern = re.compile(
        r"(?<![A-Za-z0-9_:])(?P<path>(?:"
        r"[A-Za-z]:[\\/]|\\\\|"
        r"/(?:Users|home|root|mnt|opt|var|tmp|workspace|srv|data|etc|usr|run|app|code)/"
        r")(?:[^:*?\"<>|，。；：！？（）【】、\u3000\r\n/\\]+(?<![ \t])[\\/])*"
        r"(?:[^:*?\"<>|，。；：！？（）【】、\u3000\r\n/\\]+?\.[A-Za-z0-9]{1,12}"
        r"|[^\s:*?\"<>|，。；：！？（）【】、/\\]+))"
        r"(?=\s+(?:(?:[A-Za-z]:[\\/]|/(?:Users|home|root|mnt|opt|var|tmp|workspace|srv|data|etc|usr|run|app|code)/)"
        r"|\[REDACTED_SECRET\]|\{\{avatar:|(?:and|with|then|from|to|for|using|plus|but)\b)"
        r"|\s*[|,;()，。；：！？（）【】、\u3000\r\n]|$)",
        re.IGNORECASE,
    )
    _spaced_home_pattern = re.compile(
        r"(?<![A-Za-z0-9_])(?:"
        r"[A-Za-z]:[\\/](?:Users|Documents and Settings)[\\/][^\\/\r\n]*\s+[^\\/\r\n]*(?=[\\/])|"
        r"/(?:Users|home)/[^/\r\n]*\s+[^/\r\n]*(?=/)"
        r")",
        re.IGNORECASE,
    )
    _windows_path_pattern = re.compile(
        r"(?<![A-Za-z0-9_])(?:[A-Za-z]:[\\/]|\\\\)[^\s\"'<>|,;()\[\]，。；：！？（）【】、]+"
    )
    _posix_path_pattern = re.compile(
        r"(?<![A-Za-z0-9_:])/(?:Users|home|root|mnt|opt|var|tmp|workspace|srv|data|etc|usr|run|app|code)/"
        r"[^\s\"'<>|,;()\[\]，。；：！？（）【】、]+",
        re.IGNORECASE,
    )
    _path_pattern = re.compile(
        "|".join((
            _quoted_path_pattern.pattern.replace("?P<path>", "?P<quoted_path>"),
            _delimited_path_pattern.pattern, _spaced_home_pattern.pattern,
            _windows_path_pattern.pattern, _posix_path_pattern.pattern,
        )),
        re.IGNORECASE,
    )

    @staticmethod
    def _stable_hash(kind: str, value: str) -> str:
        normalized = value.replace("\\", "/").rstrip("/")
        if re.match(r"^[A-Za-z]:/", normalized) or normalized.startswith("//"):
            normalized = normalized.casefold()
        return hashlib.sha256(f"vrcforge:{kind}:{normalized}".encode("utf-8")).hexdigest()[:12]

    @staticmethod
    def _is_project_path(value: str) -> bool:
        normalized = value.replace("\\", "/").casefold()
        return any(
            marker in normalized
            for marker in (
                "/assets/",
                "/packages/",
                "/projectsettings/",
                "/library/",
                ".unity",
            )
        )

    @staticmethod
    def _project_root(value: str) -> str:
        normalized = value.replace("\\", "/").rstrip("/")
        folded = normalized.casefold()
        marker_indexes = [
            folded.find(marker)
            for marker in ("/assets/", "/packages/", "/projectsettings/", "/library/")
            if folded.find(marker) >= 0
        ]
        if marker_indexes:
            return normalized[: min(marker_indexes)]
        if folded.endswith(".unity") and "/" in normalized:
            return normalized.rsplit("/", 1)[0]
        return normalized

    def _replace_path(self, match: re.Match[str]) -> str:
        groups = match.groupdict()
        value = groups.get("quoted_path") or groups.get("path") or match.group(0)
        if self._path_is_authorized(value):
            return match.group(0)
        kind = "project" if self._is_project_path(value) else "path"
        hash_basis = self._project_root(value) if kind == "project" else value
        self.report.paths += 1
        return "{{" + kind + ":" + self._stable_hash(kind, hash_basis) + "}}"

    def _path_is_authorized(self, value: str) -> bool:
        normalized = _normalized_handoff_path(value)
        if normalized in self.authorized_paths:
            return True
        return bool(self.project_root and (normalized == self.project_root
                                          or normalized.startswith(self.project_root + "/")))

    def _replace_secret(self, match: re.Match[str]) -> str:
        self.report.secrets += 1
        return "[REDACTED_SECRET]"

    def _replace_assignment(self, match: re.Match[str]) -> str:
        self.report.secrets += 1
        return f"{match.group(1)}{match.group(2)}{match.group(3)}[REDACTED_SECRET]"

    def _replace_avatar(self, match: re.Match[str]) -> str:
        self.report.avatar_blueprint_ids += 1
        digest = self._stable_hash("avatar", match.group(0))
        return "{{avatar:" + digest + "}}"

    def redact(self, value: str, *, preserve_user_paths: bool = False) -> str:
        text = str(value or "")
        text = self._pem_pattern.sub(self._replace_secret, text)
        text = self._bearer_pattern.sub(self._replace_secret, text)
        text = self._assignment_pattern.sub(self._replace_assignment, text)
        text = self._known_token_pattern.sub(self._replace_secret, text)
        text = self._jwt_pattern.sub(self._replace_secret, text)
        text = self._avatar_pattern.sub(self._replace_avatar, text)
        if preserve_user_paths:
            return text
        return self._path_pattern.sub(self._replace_path, text)

    def redact_json(self, value: Any, depth: int = 0) -> Any:
        if isinstance(value, dict):
            result = {}
            for key, child in value.items():
                name = self.redact(key)
                if self._assignment_pattern.fullmatch(f"{key}:value") and child != "[REDACTED_SECRET]":
                    self.report.secrets += 1
                    result[name] = "[REDACTED_SECRET]"
                else:
                    result[name] = self.redact_json(child, depth + 1)
            return result
        if isinstance(value, list):
            return [self.redact_json(child, depth + 1) for child in value]
        if not isinstance(value, str):
            return value
        if depth < 16 and value.lstrip().startswith(("{", "[")):
            try:
                child = json.loads(value)
            except ValueError:
                pass
            else:
                projected = self.redact_json(child, depth + 1)
                return value if child == projected else json.dumps(projected, ensure_ascii=False)
        return self.redact(value)


def _redact_handoff_payload(text: str, redactor: _Redactor) -> str:
    graph = parse_handoff_graph(text)
    if graph is None:
        return redactor.redact(text)
    projected = map_handoff_graph_text(graph, redactor.redact, transform_properties=redactor.redact_json)
    return text if projected == graph else serialize_handoff_graph(projected)


def _canonical_digest(value: Any) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def normalize_compaction_recovery(value: Any) -> dict[str, Any]:
    """Validate the complete historical source and its exact digest.

    Recovery is historical model context, so this boundary accepts only the
    fields emitted by :func:`compact_context`. Source text is copied as
    stored, including in archives created by older versions.
    """

    if not isinstance(value, Mapping):
        raise ValueError("compaction recovery must be an object")
    required = {
        "schema",
        "authority",
        "sourceEntries",
        "sourceDigest",
        "summary",
        "summaryDigest",
        "summarySource",
    }
    if set(value) != required:
        raise ValueError("compaction recovery fields are invalid")
    if value.get("schema") != COMPACTION_RECOVERY_SCHEMA:
        raise ValueError("compaction recovery schema is invalid")
    if value.get("authority") != "historical_context_data":
        raise ValueError("compaction recovery authority is invalid")
    summary_source = value.get("summarySource")
    if not isinstance(summary_source, str) or summary_source not in {"provider", "fallback"}:
        raise ValueError("compaction recovery summarySource is invalid")

    raw_entries = value.get("sourceEntries")
    if not isinstance(raw_entries, list) or not raw_entries:
        raise ValueError("compaction recovery sourceEntries must be a non-empty list")
    entries: list[dict[str, str]] = []
    for raw_entry in raw_entries:
        if not isinstance(raw_entry, Mapping) or set(raw_entry) - {"role", "text", "receiptId"}:
            raise ValueError("compaction recovery source entry fields are invalid")
        role = raw_entry.get("role")
        text = raw_entry.get("text")
        if not isinstance(role, str) or role not in {"user", "assistant", "system", "tool", "runtime"}:
            raise ValueError("compaction recovery source role is invalid")
        if not isinstance(text, str) or not text:
            raise ValueError("compaction recovery source text is invalid")
        entry = {"role": role, "text": text}
        if "receiptId" in raw_entry:
            receipt_id = raw_entry["receiptId"]
            if role != "tool" or not isinstance(receipt_id, str) or not re.fullmatch(RECEIPT_ID_PATTERN, receipt_id):
                raise ValueError("compaction recovery tool receipt ID is invalid")
            entry["receiptId"] = receipt_id
        entries.append(entry)

    summary = value.get("summary")
    if not isinstance(summary, str) or not summary:
        raise ValueError("compaction recovery summary is invalid")
    safe_summary = _redact_handoff_payload(summary, _Redactor())

    source_digest = value.get("sourceDigest")
    summary_digest = value.get("summaryDigest")
    if not isinstance(source_digest, str) or source_digest != _canonical_digest(entries):
        raise ValueError("compaction recovery sourceDigest does not match sourceEntries")
    if not isinstance(summary_digest, str) or summary_digest != hashlib.sha256(
        safe_summary.encode("utf-8")
    ).hexdigest():
        raise ValueError("compaction recovery summaryDigest does not match summary")

    return {
        "schema": COMPACTION_RECOVERY_SCHEMA,
        "authority": "historical_context_data",
        "sourceEntries": entries,
        "sourceDigest": source_digest,
        "summary": safe_summary,
        "summaryDigest": summary_digest,
        "summarySource": summary_source,
    }


class NativeHistoryPersistenceError(OSError):
    """A local durable-history failure, never a Provider transport failure."""


def native_window_fields(snapshot: Mapping) -> dict:
    normalized = {}
    if "compactionPressureLimit" in snapshot:
        limit = snapshot["compactionPressureLimit"]
        if type(limit) is not int or limit < 0:
            raise ValueError("Native compaction pressure window is invalid")
        normalized["compactionPressureLimit"] = limit
    epoch = snapshot.get("compactionEpoch", 0)
    if type(epoch) is not int or epoch < 0:
        raise ValueError("Native compaction epoch is invalid")
    if epoch:
        normalized["compactionEpoch"] = epoch
    if ledger := snapshot.get("knowledgeLedger"):
        normalized["knowledgeLedger"] = ledger
    if measurement := native_input_measurement(snapshot):
        normalized["inputMeasurement"] = measurement.copy()
    return normalized


def record_native_input(snapshot: dict, guard: Mapping | None) -> None:
    """Keep just the latest measured request alongside its admitted assistant message."""
    if not guard or not guard.get("observedInputTokens") or not guard.get("providerRoute"):
        return
    snapshot["inputMeasurement"] = {
        "binding": snapshot["binding"], "compactionEpoch": snapshot.get("compactionEpoch", 0),
        "historyLength": len(snapshot["messages"]),
        **({"shortenedToolResults": guard["shortenedToolResults"]} if guard.get("shortenedToolResults") else {}),
        **{key: guard[key] for key in (
            "sessionId", "providerRoute", "observedProvider", "observedModel", "contextLimit",
            "observedInputTokens", "requestTokens", "visualBlockTokens", "messageCount",
        )},
    }


def native_input_measurement(snapshot: Mapping) -> dict | None:
    measurement = snapshot.get("inputMeasurement")
    if not isinstance(measurement, dict):
        return None
    length = measurement.get("historyLength")
    if (measurement.get("binding") != snapshot["binding"]
            or measurement.get("compactionEpoch") != snapshot.get("compactionEpoch", 0)
            or type(length) is not int or not 0 < length <= len(snapshot["messages"])
            or snapshot["messages"][length - 1].get("role") != "assistant"):
        return None
    return measurement


def recovery_identity(entry: Mapping[str, Any]) -> tuple[str, str, str]:
    """Return the stable logical identity of one compaction recovery."""
    return (entry["sourceDigest"], entry["summaryDigest"], entry["summarySource"])


def merge_native_recoveries(existing: list[dict[str, Any]], incoming: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not isinstance(incoming, list):
        raise ValueError("native compaction recovery must be a list")
    records = {recovery_identity(value): value for value in existing}
    for value in incoming:
        accepted = normalize_compaction_recovery(value)
        records.setdefault(recovery_identity(accepted), accepted)
    return list(records.values())
