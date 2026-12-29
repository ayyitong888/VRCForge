"""Audit append operation using the Gateway-owned independent audit lock."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from backend.common.atomic_io import flush_and_fsync
from backend.common.redaction import redact_sensitive
from backend.common.values import ensure_dict, utc_now_iso
from backend.diagnostics.dispatch_timing import approval_timing
from credential_redaction import redact_credential_text
from atomic_file_replace import iter_jsonl_generations


def apply_run_fields(approval, approval_id, target_tool, call_trace, permission_context):
    """Attach the apply clock only to the local run ledger, alongside its existing identity."""
    return {
        **call_trace,
        "timing": approval_timing(),
        "approvalId": approval_id,
        "approvalIds": [approval_id],
        **permission_context,
        "targetTool": target_tool,
        "agent": approval.get("agentName") or "",
        "projectRoot": ensure_dict(approval.get("arguments")).get("projectRoot") or "",
    }


def iter_applied_events(path: Path, *identities: str):
    """Prefilter large rows before decoding. Callers must verify the parsed identity."""
    owner_tokens = [
        {json.dumps(value, ensure_ascii=ascii_only).encode("utf-8") for ascii_only in (False, True)}
        for value in identities
    ]
    for generation in iter_jsonl_generations(path):
        try:
            handle = generation.open("rb")
        except FileNotFoundError:
            continue
        with handle:
            for line in handle:
                if not all(
                    any(token in line for token in tokens) for tokens in owner_tokens
                ):
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict) or event.get("event") != "approval_applied":
                    continue
                yield event


class AuditService:
    """Gateway audit owner; the lock and file authority are injected once."""

    def __init__(self, *, lock: Any, path: Path, rotate: Callable[[Path], Any]) -> None:
        self._lock = lock
        self.path = path
        self._rotate = rotate

    def data_path(self, *parts: str) -> Path:
        """Locate an audit artifact under the currently configured storage root."""
        return self.path.parent.joinpath(*parts)

    def append(self, entry: dict[str, Any]) -> None:
        safe_entry = ({
            "timestamp": utc_now_iso(),
            **entry,
        })
        approval = ensure_dict(safe_entry.get("approval"))
        shell_approval = approval.get("targetTool") == "vrcforge_shell_execute"
        if shell_approval:
            safe_entry["approval"] = redact_sensitive(approval)
        # 子代理 worker 线程与请求线程会并发追加审计行；
        # 加锁保证每行 JSONL 原子落盘，不互相穿插。
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._rotate(self.path)
            with self.path.open("a", encoding="utf-8") as log_file:
                log_file.write(json.dumps(safe_entry, ensure_ascii=False, sort_keys=True) + "\n")
                if "nativeResult" in safe_entry or (shell_approval and entry.get("event") in {"approval_shell_session_bound", "approval_applied"}):
                    flush_and_fsync(log_file)

    def append_tool_call(self, entry: dict[str, Any]) -> str:
        try:
            self.append(entry)
        except OSError as exc:
            return redact_credential_text(str(exc))
        return ""

    def recent_audit_logs(self, limit: int = 100) -> list[dict[str, Any]]:
        # Inspect the newest bounded window in each generation. Large approval
        # records can otherwise require reading an entire rotated ledger.
        bounded = max(1, min(limit, 500))
        window_bytes = 4 * 1024 * 1024
        entries: list[dict[str, Any]] = []
        for path in iter_jsonl_generations(self.path):
            if len(entries) >= bounded or not path.exists():
                continue
            size = path.stat().st_size
            with path.open("rb") as handle:
                handle.seek(max(0, size - window_bytes))
                chunk = handle.read().decode("utf-8", "replace")
            lines = chunk.splitlines()
            if size > window_bytes and lines:
                lines = lines[1:]
            for line in reversed(lines):
                try:
                    entries.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
                if len(entries) >= bounded:
                    break
        entries.reverse()
        return entries
