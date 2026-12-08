"""Digest-bound project chat store recovery."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

from backend.sessions import project_index, transcripts
from session_store_integrity import (
    SESSION_STORE_INTEGRITY_SCHEMA,
    SessionStoreTarget,
    repair_session_store,
    scan_session_store,
    verify_session_store_repair,
)


def project_chat_repair_target(project_root: Path) -> SessionStoreTarget:
    """One store identity shared by repair diagnosis and approved execution."""
    path = project_root / ".vrcforge" / "chat-transcripts.json"
    project_key = project_index.normalize_chat_project_key(str(project_root))
    suffix = hashlib.sha256(project_key.encode("utf-8", errors="replace")).hexdigest()[:16]
    return SessionStoreTarget(
        f"session.chat.project.{suffix}",
        path,
        "project_owned",
        "json",
        required_list_field="chats",
        required_list_item_kind="chat",
        document_version_field="version",
        known_document_versions=transcripts.CHAT_DOCUMENT_VERSIONS,
        guard_root=project_root,
        max_bytes=transcripts.CHAT_TRANSCRIPTS_MAX_BYTES,
        max_list_items=transcripts.CHAT_TRANSCRIPTS_MAX_CHATS,
    )


def repair_project_chat_store_sync(params: dict[str, Any]) -> dict[str, Any]:
    """Execute one approved, digest-bound project chat recovery."""

    params = params or {}
    project_value = str(
        params.get("projectPath") or params.get("project_path") or params.get("projectRoot") or params.get("project_root") or ""
    ).strip()
    project_root = project_index.resolve_chat_project_root(project_value)
    if project_root is None:
        return {"ok": False, "status": "conflict", "reason": "invalid_project_root", "changed": False}
    path = project_index.project_chat_transcripts_path(str(project_root))
    if path is None:
        return {"ok": False, "status": "conflict", "reason": "invalid_project_root", "changed": False}
    target = project_chat_repair_target(project_root)
    if str(params.get("storeId") or "").strip() != target.store_id:
        return {"ok": False, "status": "conflict", "reason": "store_binding_changed", "changed": False}
    expected_digest = str(params.get("expectedDigest") or params.get("expected_digest") or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", expected_digest):
        return {"ok": False, "status": "conflict", "reason": "invalid_snapshot", "changed": False}
    with transcripts.CHAT_TRANSCRIPTS_LOCK:
        current = scan_session_store(target)
        if current.get("status") != "needs_repair" or current.get("digest") != expected_digest:
            prior_scan = {
                "schema": SESSION_STORE_INTEGRITY_SCHEMA,
                "storeId": target.store_id,
                "basename": target.path.name,
                "scope": target.scope,
                "format": target.format,
                "exists": True,
                "digest": expected_digest,
            }
            prior_result = repair_session_store(target, prior_scan, project_write_authorized=True)
            if prior_result.get("status") == "already_repaired":
                result = prior_result
            else:
                return {"ok": False, "status": "conflict", "reason": "snapshot_changed", "changed": False}
        else:
            result = repair_session_store(target, current, project_write_authorized=True)
    verification = verify_session_store_repair(target, expected_digest)
    verified = verification.get("state") == "passed"
    result["verification"] = verification
    result["verified"] = verified
    result["readback"] = verification
    if verified:
        result["committed"] = True
        result["commitState"] = "complete" if result.get("changed") else "no_change"
        result["mutationStarted"] = bool(result.get("changed"))
        result["mutationApplied"] = bool(result.get("changed"))
    result["readbackState"] = "verified" if verified else "failed"
    result["toolExecutionStatus"] = "completed" if verified else "failed"
    if not verified:
        result["ok"] = False
    return {
        **result,
        "ok": verified,
    }
