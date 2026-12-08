"""Redaction, local feedback previews and atomic support archive writes."""
from __future__ import annotations

import json
import os
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from backend.diagnostics.logs import DashboardLogs
from diagnostic_logging import format_log_line as format_diagnostic_log_line, parse_log_line as parse_diagnostic_log_line
from diagnostic_privacy import DiagnosticPrivacy
from support_feedback import build_support_feedback_preview, preview_latest_support_bundle

def read_jsonl_tail(path: Path, limit: int = 200) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    entries: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()[-max(1, min(limit, 500)):]
    except OSError:
        return []
    for line in lines:
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        entries.append(payload if isinstance(payload, dict) else {"value": payload})
    return entries


def read_text_tail(path: Path, limit: int = 200) -> list[str]:
    if not path.exists():
        return []
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()[-max(1, min(limit, 500)):]
    except OSError:
        return []


@dataclass
class SupportArchive:
    directory: Path
    privacy: DiagnosticPrivacy
    logs: DashboardLogs

    def redact_support_payload(self, value: Any, include_full_paths: bool = False) -> Any:
        # includeFullPaths is accepted for wire compatibility only. Support bundles
        # always remain safe to share and never reverse pre-persistence redaction.
        return self.privacy.redact(value, context=self.logs.identity_context())

    def write_support_bundle_member(self, bundle: zipfile.ZipFile, name: str, payload: Any, include_full_paths: bool = False) -> None:
        try:
            redacted = self.redact_support_payload(payload, include_full_paths=include_full_paths)
        except Exception:  # noqa: BLE001 - omit private content when redaction storage is unavailable.
            redacted = {"omitted": True, "reason": "redaction_unavailable"}
        bundle.writestr(name, json.dumps(redacted, ensure_ascii=False, indent=2, sort_keys=True))

    def write_support_bundle_text_member(self, bundle: zipfile.ZipFile, name: str, lines: list[str]) -> None:
        safe_lines: list[str] = []
        for line in lines:
            try:
                parsed = parse_diagnostic_log_line(line)
                if parsed is None:
                    continue
                redacted = self.privacy.redact(parsed, context=self.logs.identity_context())
                if not isinstance(redacted, dict):
                    continue
                safe_lines.append(format_diagnostic_log_line(redacted))
            except Exception:  # noqa: BLE001 - never fall back to an unredacted diagnostic line.
                continue
        bundle.writestr(name, ("\n".join(safe_lines) + "\n") if safe_lines else "")

    def preview_feedback(self, request: dict[str, Any]) -> dict[str, Any]:
        return build_support_feedback_preview(request, redact=self.redact_support_payload)

    def preview_bundle(self) -> dict[str, Any]:
        return preview_latest_support_bundle(self.directory, redact=self.redact_support_payload)

    def write_archive(
        self, bundle_path: Path, members: dict[str, Any], include_full_paths: bool,
    ) -> None:
        descriptor, temporary_name = tempfile.mkstemp(prefix=".vrcforge-support-", suffix=".tmp", dir=self.directory)
        os.close(descriptor)
        temporary_path = Path(temporary_name)
        try:
            with zipfile.ZipFile(temporary_path, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
                for name, payload in members.items():
                    if name == "diagnostic-log.txt":
                        self.write_support_bundle_text_member(bundle, name, payload)
                    else:
                        self.write_support_bundle_member(bundle, name, payload, include_full_paths)
            os.replace(temporary_path, bundle_path)
        except BaseException:
            temporary_path.unlink(missing_ok=True)
            raise
