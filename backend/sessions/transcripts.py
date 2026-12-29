"""Read and atomically save app and per-project chat transcripts."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Callable
from pathlib import Path
from threading import RLock
from typing import Any

from fastapi import HTTPException

from backend.common import atomic_io
from backend.sessions import attachments, history, project_index
from backend.sessions.project_index import CHAT_TRANSCRIPTS_MAX_BYTES
from chat_display_projection import display_chat_item, project_chat_page
from chat_snapshot_transport import chat_content_digest, chat_digests, chat_metadata_shapes
from chat_transcript_archive import (
    DOCUMENT_VERSIONS as CHAT_DOCUMENT_VERSIONS,
    REF_FIELD as CHAT_ARCHIVE_REF_FIELD,
    blob_path as chat_archive_blob_path,
    decode_chats as decode_archived_chats,
    decode_chats_with_reuse as decode_archived_chats_with_reuse,
    encode_chats as encode_archived_chats,
    is_archived_item as is_archived_transcript_item,
    prune_unreferenced_blobs as prune_chat_archive_blobs,
    read_transcript_item,
)
from dashboard_api_models import ChatTranscriptsRequest, SingleChatTranscriptRequest
from memory_consolidation_sources import MemoryScope, project_scope_key
from session_store_integrity import (
    SessionStoreTarget,
    is_valid_chat_record,
    load_strict_json,
    path_has_link_like_segment,
    repair_session_store,
    scan_session_store,
)

CHAT_TRANSCRIPTS_MAX_CHATS = 100
CHAT_TRANSCRIPTS_LOCK = RLock()
CHAT_SAVE_RECEIPTS: dict[tuple[str, str], dict[str, Any]] = {}
CHAT_SAVE_RECEIPT_LIMIT = 32
CHAT_COPY_SCOPES: dict[tuple[Path, str], tuple[list[str], bool]] = {}
_emit_storage_error: Callable[..., object]
_emit_storage_warning: Callable[..., None]


def bind_storage_logs(
    *, emit_error: Callable[..., object], emit_warning: Callable[..., None],
) -> None:
    global _emit_storage_error, _emit_storage_warning
    _emit_storage_error = emit_error
    _emit_storage_warning = emit_warning


def snapshot_chat_storage_files(paths: list[Path]) -> tuple[dict[Path, bytes | None], dict[Path, bool]]:
    """Capture exact bytes before a multi-file chat transaction starts."""

    snapshots: dict[Path, bytes | None] = {}
    parent_existence: dict[Path, bool] = {}
    for path in dict.fromkeys(paths):
        parent_existence[path.parent] = path.parent.exists()
        try:
            snapshots[path] = path.read_bytes()
        except FileNotFoundError:
            snapshots[path] = None
    return snapshots, parent_existence


def restore_chat_storage_files(
    snapshots: dict[Path, bytes | None],
    parent_existence: dict[Path, bool],
) -> bool:
    """Best-effort exact rollback; return false if any restoration step fails."""

    restored = True
    for path, original in snapshots.items():
        if original is None:
            continue
        try:
            atomic_io.atomic_write_bytes(path, original)
        except OSError:
            restored = False
    for path, original in snapshots.items():
        if original is not None:
            continue
        try:
            path.unlink(missing_ok=True)
        except OSError:
            restored = False
    for parent, existed in parent_existence.items():
        if existed or parent.name != ".vrcforge":
            continue
        try:
            if parent.exists() and not any(parent.iterdir()):
                parent.rmdir()
        except OSError:
            restored = False
    return restored


def chat_store_target(path: Path, *, scope: str, project_path: str = "") -> SessionStoreTarget:
    if scope == "project":
        project_root = project_index.resolve_chat_project_root(project_path) or path.parent.parent
        project_key = project_index._chat_path_key(str(project_root))
        suffix = hashlib.sha256(project_key.encode("utf-8", errors="replace")).hexdigest()[:16]
        return SessionStoreTarget(
            store_id=f"chat.project.{suffix}",
            path=path,
            scope="project_owned",
            format="json",
            required_list_field="chats",
            required_list_item_kind="chat",
            document_version_field="version",
            known_document_versions=CHAT_DOCUMENT_VERSIONS,
            guard_root=project_root,
            max_bytes=CHAT_TRANSCRIPTS_MAX_BYTES,
            max_list_items=CHAT_TRANSCRIPTS_MAX_CHATS,
        )
    return SessionStoreTarget(
        store_id="chat.app",
        path=path,
        scope="app_owned",
        format="json",
        required_list_field="chats",
        required_list_item_kind="chat",
        document_version_field="version",
        known_document_versions=CHAT_DOCUMENT_VERSIONS,
        guard_root=path.parent,
        max_bytes=CHAT_TRANSCRIPTS_MAX_BYTES,
        max_list_items=CHAT_TRANSCRIPTS_MAX_CHATS,
    )


def chat_project_index_target() -> SessionStoreTarget:
    return SessionStoreTarget(
        store_id="chat.project-index",
        path=project_index.chat_project_index_path(),
        scope="app_owned",
        format="json",
        required_list_field="projectPaths",
        required_list_item_kind="nonempty_string",
        document_version_field="version",
        known_document_versions=(1,),
        guard_root=project_index.chat_project_index_path().parent,
        max_bytes=CHAT_TRANSCRIPTS_MAX_BYTES,
        max_list_items=project_index.CHAT_REQUESTED_PROJECT_PATH_LIMIT,
    )


def chat_recovery_marker(scan: dict[str, Any], *, scope: str) -> dict[str, Any]:
    return {
        "storeId": str(scan.get("storeId") or ""),
        "scope": scope,
        "status": str(scan.get("status") or "error"),
        "reason": str(scan.get("reason") or "read_error"),
        "requiresApproval": bool(scan.get("requiresApproval")),
        "invalidCount": int(scan.get("invalidCount") or 0),
        "quarantinedCount": int(scan.get("quarantinedCount") or 0),
    }


def chat_recovered_marker(result: dict[str, Any], *, scope: str) -> dict[str, Any]:
    invalid_count = int(result.get("invalidCount") or 0)
    return {
        "storeId": str(result.get("storeId") or ""),
        "scope": scope,
        "status": "recovered",
        "reason": str(result.get("reason") or "recovered"),
        "requiresApproval": False,
        "invalidCount": invalid_count,
        "quarantinedCount": invalid_count,
    }


def load_chat_transcript_file(
    target: SessionStoreTarget,
    *,
    scope: str,
    self_heal_app_owned: bool = False,
    history_view: bool = False,
    _transaction: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any] | None]:
    """Load one chat source without allowing it to poison healthy sources."""

    scan = scan_session_store(target)
    recovery_notice: dict[str, Any] | None = None
    if self_heal_app_owned and target.scope == "app_owned" and scan.get("status") == "needs_repair":
        repaired = repair_session_store(target, scan)
        if repaired.get("status") in {"repaired", "quarantined"}:
            recovery_notice = chat_recovered_marker(repaired, scope=scope)
            scan = scan_session_store(target)
    source = {
        "storeId": scan.get("storeId"),
        "scope": scope,
        "exists": scan.get("exists"),
        "digest": scan.get("digest"),
        "status": scan.get("status"),
    }
    transaction_key = str(target.path.resolve(strict=False)).casefold()
    cached = _transaction.get(transaction_key) if _transaction is not None else None
    if (cached is not None and scan.get("status") in {"ok", "missing"}
            and bool(cached.get("source", {}).get("exists")) == bool(source.get("exists"))
            and hmac.compare_digest(str(cached.get("source", {}).get("digest") or ""), str(source.get("digest") or ""))):
        return cached["chats"], source, recovery_notice
    if scan.get("status") == "missing":
        return [], source, recovery_notice
    if scan.get("status") != "ok":
        return [], source, chat_recovery_marker(scan, scope=scope)
    try:
        payload = load_strict_json(target.path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        marker = {**scan, "status": "needs_repair", "reason": "snapshot_changed"}
        source["status"] = "needs_repair"
        return [], source, chat_recovery_marker(marker, scope=scope)
    if not isinstance(payload, dict) or not isinstance(payload.get("chats"), list):
        marker = {**scan, "status": "unsupported", "reason": "invalid_record_shape"}
        source["status"] = "unsupported"
        return [], source, chat_recovery_marker(marker, scope=scope)
    try:
        if history_view:
            complete_chats, archive_reuse = decode_archived_chats_with_reuse(payload["chats"], target.path, unavailable={})
        elif _transaction is not None:
            complete_chats, archive_reuse = decode_archived_chats_with_reuse(payload["chats"], target.path)
        else:
            complete_chats = decode_archived_chats(payload["chats"], target.path)
            archive_reuse = None
        if any(not is_valid_chat_record(chat) for chat in complete_chats):
            raise ValueError("Invalid archived chat record")
    except (OSError, ValueError):
        marker = {**scan, "status": "needs_repair", "reason": "chat_archive_unavailable"}
        source["status"] = "needs_repair"
        return [], source, chat_recovery_marker(marker, scope=scope)
    chats = [
        sanitized
        for item in complete_chats
        if isinstance(item, dict)
        for sanitized in [sanitize_chat_transcript(item)]
        if not is_empty_chat_transcript(sanitized)
    ]
    if _transaction is not None:
        _transaction[transaction_key] = {
            "source": dict(source),
            "chats": chats,
            "archiveReuse": archive_reuse,
        }
    return chats, source, recovery_notice


def _scan_chat_project_index(
    *, self_heal_app_owned: bool = False,
) -> tuple[dict[str, Any], dict[str, Any] | None, list[str]]:
    target = chat_project_index_target()
    project_paths: list[str] = []

    def collect_paths(payload: dict[str, Any]) -> None:
        project_paths.extend(payload["projectPaths"])

    scan = scan_session_store(target, on_valid_json=collect_paths)
    recovery_notice: dict[str, Any] | None = None
    if self_heal_app_owned and scan.get("status") == "needs_repair":
        repaired = repair_session_store(target, scan)
        if repaired.get("status") in {"repaired", "quarantined"}:
            recovery_notice = chat_recovered_marker(repaired, scope="app-index")
            scan = scan_session_store(target, on_valid_json=collect_paths)
    source = {
        "storeId": scan.get("storeId"),
        "scope": "app-index",
        "exists": scan.get("exists"),
        "digest": scan.get("digest"),
        "status": scan.get("status"),
    }
    if scan.get("status") not in {"ok", "missing"}:
        return source, chat_recovery_marker(scan, scope="app-index"), []
    return source, recovery_notice, project_paths


def inspect_chat_project_index(*, self_heal_app_owned: bool = False) -> tuple[dict[str, Any], dict[str, Any] | None]:
    source, recovery, _ = _scan_chat_project_index(self_heal_app_owned=self_heal_app_owned)
    return source, recovery


def chat_record_fingerprint(chat: dict[str, Any]) -> str:
    return chat_content_digest(chat)


def _read_packed_chat_source(
    target: SessionStoreTarget, scope: str, project_path: str = "", *, self_heal: bool = False,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]:
    document: dict[str, Any] = {}

    def collect_document(payload: Any) -> None:
        nonlocal document
        document = payload

    scan = scan_session_store(target, on_valid_json=collect_document)
    recovery = None
    if self_heal and scan["status"] == "needs_repair":
        with CHAT_TRANSCRIPTS_LOCK:
            scan = scan_session_store(target, on_valid_json=collect_document)
            if scan["status"] == "needs_repair":
                repaired = repair_session_store(target, scan)
                if repaired.get("status") in {"repaired", "quarantined"}:
                    recovery = chat_recovered_marker(repaired, scope=scope)
                    scan = scan_session_store(target, on_valid_json=collect_document)
    source = {"storeId": scan["storeId"], "scope": scope, "exists": scan["exists"],
              "digest": scan["digest"], "status": scan["status"]}
    if project_path:
        source["projectPath"] = project_path
    if scan["status"] not in {"ok", "missing"}:
        recovery = chat_recovery_marker(scan, scope=scope)
    return document, source, recovery


def _chat_scope_target(project_path: str) -> tuple[SessionStoreTarget, str, str]:
    if not project_path.strip():
        return chat_store_target(project_index.chat_transcripts_path(), scope="app"), "app", ""
    root, state = project_index._chat_project_root_status(project_path)
    if state in {"missing", "unmounted"}:
        raise HTTPException(status_code=409, detail={"code": "chat_store_project_unavailable", "reason": f"project_{state}"})
    if root is None or path_has_link_like_segment(path := root / ".vrcforge" / "chat-transcripts.json", root):
        raise HTTPException(status_code=409, detail={"code": "chat_store_project_unsafe", "reason": "symlink_refused"})
    return chat_store_target(path, scope="project", project_path=str(root)), "project", str(root)


def _unavailable_chat_source(project_path: str, indexed: bool, error: HTTPException) -> dict[str, Any]:
    store_id = f"chat.unavailable.{hashlib.sha256(project_path.encode('utf-8', errors='replace')).hexdigest()[:16]}"
    return {"storeId": store_id, "scope": "project", "projectPath": project_path,
            "exists": False, "digest": "", "status": "unsupported", "reason": error.detail["reason"],
            "unavailable": True, "indexed": indexed}


def _owned_chat(record: dict[str, Any], project_path: str) -> dict[str, Any]:
    chat = sanitize_chat_transcript(record)
    return {**chat, "projectPath": project_path} if project_path else chat


def _chat_source_blocked(recovery: dict[str, Any] | None) -> None:
    if recovery and recovery["status"] != "recovered":
        raise HTTPException(status_code=409, detail={"code": "chat_store_recovery_required", "recovery": recovery})


def _archived_display_item(chat_id: str, item_id: str, project_path: str, *, source_cache=None) -> dict[str, Any]:
    with CHAT_TRANSCRIPTS_LOCK:
        # A fork may inherit many rows from one chat. Keep only its packed
        # archive index for the duration of this save, decoding each item once.
        key = (chat_id, project_path)
        cached = source_cache.get(key) if source_cache is not None else None
        if cached is None:
            missing_key = ""
            try:
                target, scope, root = _chat_scope_target(project_path)
            except HTTPException as exc:
                if exc.detail.get("reason") != "project_missing":
                    raise
                missing_key = project_index._chat_path_key(project_path)
                target, scope, root = _chat_scope_target("")
            document, _, recovery = _read_packed_chat_source(target, scope, root, self_heal=scope == "app")
            _chat_source_blocked(recovery)
            chat = next((row for row in document["chats"] if row["id"] == chat_id and (
                not missing_key or project_index._chat_path_key(str(row.get("projectPath") or "")) == missing_key)), None)
            cached = target.path, {row["id"]: row for row in chat["items"]} if chat else {}
            if source_cache is not None:
                source_cache[key] = cached
        store_path, items = cached
        item = items.get(item_id)
        if item is None or item.get("type") not in ("agent", "result", "compact"):
            raise HTTPException(status_code=404, detail="Chat tool record was not found.")
        if CHAT_ARCHIVE_REF_FIELD in item:
            try:
                item = read_transcript_item(item, store_path)
            except (OSError, ValueError) as exc:
                raise HTTPException(status_code=409, detail="Chat tool archive is unavailable.") from exc
        return item


def _read_chat_compaction_recovery(
    chat_id: str, project_path: str, recovery_refs: list[dict[str, Any]] | None = None,
    carried: list[dict[str, Any]] | None = None, session_id: str | None = None,
    native_refs: list[dict[str, str]] | None = None,
    *, client_turn_id: str | None = None, replacement: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Resolve known turn dependencies. Legacy transcript discovery runs on chat load."""
    missing_project_key = ""
    try:
        target, scope, root = _chat_scope_target(project_path)
    except HTTPException as exc:
        if exc.detail.get("reason") not in {"project_missing", "project_unmounted"}:
            raise
        missing_project_key = project_index._chat_path_key(project_path)
        target, scope, root = _chat_scope_target("")
    document, _source, recovery = _read_packed_chat_source(target, scope, root)
    _chat_source_blocked(recovery)
    packed = next((chat for chat in document.get("chats", []) if chat["id"] == chat_id
                   and (not missing_project_key or project_index._chat_path_key(str(chat.get("projectPath") or "")) == missing_project_key)), {})
    undo = document.get("branchUndo", {}).get(chat_id, {})
    if client_turn_id and replacement is not None and undo.get("turn") == client_turn_id:
        def last_user(items):
            row = next((item for item in reversed(items) if item.get("type") == "user"), {})
            if is_archived_transcript_item(row):
                row = read_transcript_item(row, target.path, include_model_context=False)
            return row.get("clientTurnId")

        if not session_id or packed.get("sessionId") != session_id or last_user(packed["items"]) != client_turn_id:
            raise HTTPException(status_code=409, detail={"code": "chat_patch_base_changed"})
        if previous := last_user(undo["items"]):
            replacement["replacesClientTurnId"] = previous
    return history._recover_chat_compaction(
        chat_id, project_path, packed, target.path, recovery_refs=recovery_refs,
        carried=carried, session_id=session_id, native_refs=native_refs,
    )


def _hydrated_chat_fingerprint(chat: dict[str, Any], target: SessionStoreTarget, source: dict[str, Any]) -> str:
    from chat_transcript_pages import hydrate_chat

    try:
        return chat_record_fingerprint(hydrate_chat(chat, target.path))
    except (OSError, ValueError) as exc:
        marker = chat_recovery_marker({**source, "status": "needs_repair", "reason": "chat_archive_unavailable"}, scope=source["scope"])
        raise HTTPException(status_code=409, detail={"code": "chat_store_recovery_required", "recovery": marker}) from exc


def read_full_snapshot(requested_project_paths: list[str]) -> dict[str, Any]:
    with CHAT_TRANSCRIPTS_LOCK:
        app_path = project_index.chat_transcripts_path()
        app_target = chat_store_target(app_path, scope="app")
        chats, app_source, app_recovery = load_chat_transcript_file(
            app_target,
            scope="app",
            self_heal_app_owned=True, history_view=True,
        )
        sources: list[dict[str, Any]] = [{**app_source, "path": str(app_path)}]
        recoveries: list[dict[str, Any]] = [app_recovery] if app_recovery else []
        index_source, index_recovery, indexed_project_paths = _scan_chat_project_index(self_heal_app_owned=True)
        sources.append({**index_source, "path": str(project_index.chat_project_index_path())})
        if index_recovery:
            recoveries.append(index_recovery)
        seen_chat_fingerprints = {
            str(item.get("id") or ""): chat_record_fingerprint(item)
            for item in chats
            if str(item.get("id") or "")
        }
        conflicting_chat_ids: set[str] = set()
        for requested_project_path in requested_project_paths:
            project_index.remember_chat_project_path(requested_project_path)
        indexed_project_values = {project_index._chat_path_key(value) for value in indexed_project_paths}
        project_sources = list(dict.fromkeys([*indexed_project_paths, *requested_project_paths]))
        for project_path in project_sources:
            if not project_path.strip():
                continue
            try:
                target, scope, source_project_path = _chat_scope_target(project_path)
            except HTTPException as exc:
                unavailable = _unavailable_chat_source(project_path, project_index._chat_path_key(project_path) in indexed_project_values, exc)
                sources.append({**unavailable, "count": 0})
                if unavailable["reason"] == "symlink_refused":
                    recoveries.append(chat_recovery_marker(unavailable, scope="project"))
                continue
            project_chats, project_source, project_recovery = load_chat_transcript_file(target, scope=scope, history_view=True)
            added = 0
            for chat in project_chats:
                chat_id = str(chat.get("id") or "")
                # A project-owned file is authoritative for its own scope. An
                # embedded path is untrusted data and must never move a chat to
                # another project on the next whole-store save.
                chat = {**chat, "projectPath": source_project_path}
                fingerprint = chat_record_fingerprint(chat)
                previous_fingerprint = seen_chat_fingerprints.get(chat_id) if chat_id else None
                if previous_fingerprint is not None:
                    if previous_fingerprint != fingerprint and chat_id not in conflicting_chat_ids:
                        conflicting_chat_ids.add(chat_id)
                        recoveries.append(
                            {
                                "storeId": f"chat.merge.{hashlib.sha256(chat_id.encode('utf-8')).hexdigest()[:16]}",
                                "scope": "merge",
                                "status": "unsupported",
                                "reason": "duplicate_chat_id_conflict",
                                "requiresApproval": False,
                                "invalidCount": 1,
                                "quarantinedCount": 0,
                            }
                        )
                    continue
                chats.append(chat)
                if chat_id:
                    seen_chat_fingerprints[chat_id] = fingerprint
                added += 1
            sources.append(
                {
                    **project_source,
                    "projectPath": project_path,
                    "path": str(target.path),
                    "count": added,
                }
            )
            if project_recovery:
                recoveries.append(project_recovery)
        return {
            "ok": True,
            "path": str(app_path),
            "exists": app_path.exists(),
            "chats": chats,
            "chatDigests": chat_digests(chats),
            "chatMetadataShapes": chat_metadata_shapes(chats),
            "count": len(chats),
            "sources": sources,
            "recoveries": recoveries,
            "writeBlocked": any(item.get("status") != "recovered" for item in recoveries),
        }


def read_chat_catalog(requested_project_paths: list[str]) -> dict[str, Any]:
    from chat_transcript_pages import sidebar_entry

    index, index_source, index_recovery = _read_packed_chat_source(chat_project_index_target(), "app-index", self_heal=True)
    indexed_paths = index.get("projectPaths", [])
    indexed_keys = {project_index._chat_path_key(path) for path in indexed_paths}
    targets = [_chat_scope_target("")]
    sources = [index_source]
    recoveries = [index_recovery] if index_recovery else []
    seen_targets = {targets[0][0].store_id}
    for project_path in dict.fromkeys([*indexed_paths, *requested_project_paths]):
        if not project_path.strip():
            continue
        try:
            target = _chat_scope_target(project_path)
        except HTTPException as exc:
            unavailable = _unavailable_chat_source(project_path, project_index._chat_path_key(project_path) in indexed_keys, exc)
            sources.append(unavailable)
            if unavailable["reason"] == "symlink_refused":
                recoveries.append(chat_recovery_marker(unavailable, scope="project"))
            continue
        if target[0].store_id not in seen_targets:
            targets.append(target)
            seen_targets.add(target[0].store_id)
    for project_path in requested_project_paths:
        project_index.remember_chat_project_path(project_path)

    records: dict[str, tuple[dict[str, Any], SessionStoreTarget, dict[str, Any]]] = {}
    entries: list[dict[str, Any]] = []
    pending_ids: list[str] = []
    duplicate_ids: set[str] = set()
    chat_locations: dict[str, list[tuple[Path, str]]] = {}
    for target, scope, root in targets:
        document, source, recovery = _read_packed_chat_source(target, scope, root, self_heal=scope == "app")
        sources.append(source)
        if recovery:
            recoveries.append(recovery)
        for record in document.get("chats", []):
            chat = _owned_chat(record, root)
            if is_empty_chat_transcript(chat):
                continue
            chat_id = chat["id"]
            chat_locations.setdefault(chat_id, []).append((target.path, root))
            if chat_id in records:
                previous, previous_target, previous_source = records[chat_id]
                try:
                    equivalent = previous == chat or (
                        _hydrated_chat_fingerprint(previous, previous_target, previous_source)
                        == _hydrated_chat_fingerprint(chat, target, source)
                    )
                except HTTPException as exc:
                    recoveries.append(exc.detail["recovery"])
                    continue
                if not equivalent and chat_id not in duplicate_ids:
                    duplicate_ids.add(chat_id)
                    store_id = f"chat.merge.{hashlib.sha256(chat_id.encode('utf-8', errors='replace')).hexdigest()[:16]}"
                    recoveries.append(chat_recovery_marker({"storeId": store_id, "status": "unsupported",
                                                           "reason": "duplicate_chat_id_conflict", "invalidCount": 1}, scope="merge"))
                continue
            records[chat_id] = (chat, target, source)
            entries.append({**sidebar_entry(chat), "sourceProjectPath": root, "sourceStoreId": target.store_id})
            if any(item.get("type") == "user" and item.get("clientTurnId") and isinstance(item.get("queueEnvelope"), dict)
                   and item.get("queueStatus") in ("queued", "waiting_for_resources", "paused", "steering")
                   for item in chat["items"]):
                pending_ids.append(chat_id)

    unmounted = any(source.get("reason") == "project_unmounted" for source in sources)
    CHAT_COPY_SCOPES.clear()
    for chat_id, locations in chat_locations.items():
        for path, _ in locations:
            CHAT_COPY_SCOPES[path, chat_id] = ([root for other, root in locations if other != path], unmounted)
    return {"ok": True, "entries": entries, "sources": sources, "pendingChatIds": pending_ids,
            "recoveries": recoveries, "writeBlocked": any(item["status"] != "recovered" for item in recoveries)}


def _save_discovered_chat_refs(document, record, update, target, source):
    if update == record:
        return record, source
    with CHAT_TRANSCRIPTS_LOCK:
        current = scan_session_store(target)
        try:
            _assert_chat_source_revision(current, {target.store_id: source})
        except HTTPException as exc:
            if (exc.status_code == 409 and isinstance(exc.detail, dict)
                    and exc.detail.get("code") == "chat_store_snapshot_changed"):
                return record, source
            raise
        updated = {**document, "chats": [update if row is record else row for row in document["chats"]]}
        data = json.dumps(updated, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(data) > CHAT_TRANSCRIPTS_MAX_BYTES:
            return record, source
        try:
            atomic_io.atomic_write_bytes(target.path, data)
        except OSError as exc:
            _emit_storage_warning("warn", "chat_storage", "Could not save discovered recovery references.", {
                "exceptionType": type(exc).__name__,
                "errno": exc.errno,
                "winerror": getattr(exc, "winerror", None),
            })
            return record, source
        return update, {**source, "digest": hashlib.sha256(data).hexdigest()}


def read_single_chat(
    chat_id: str,
    project_path: str,
    *,
    before: str | None,
    full: bool,
    owner: bool = False,
    context: bool = False,
    owner_items: tuple[str, ...] = (),
) -> dict[str, Any]:
    from chat_transcript_pages import last_actionable_items, navigation_turns, packed_chat_page
    from chat_snapshot_transport import chat_metadata_shapes

    missing_project_key = ""
    try:
        target, scope, root = _chat_scope_target(project_path)
    except HTTPException as exc:
        if exc.detail.get("reason") != "project_missing":
            raise
        missing_project_key = project_index._chat_path_key(project_path)
        target, scope, root = _chat_scope_target("")
    document, source, recovery = _read_packed_chat_source(target, scope, root, self_heal=scope == "app")
    _chat_source_blocked(recovery)
    record = next((chat for chat in document.get("chats", []) if chat["id"] == chat_id
                   and (not missing_project_key or project_index._chat_path_key(str(chat.get("projectPath") or "")) == missing_project_key)), None)
    if record is None or is_empty_chat_transcript(chat := _owned_chat(record, root)):
        raise HTTPException(status_code=404, detail={"code": "chat_not_found"})
    end = len(chat["items"])
    start = 0
    direction = "before"
    if before is not None:
        try:
            cursor = json.loads(before)
        except (ValueError, RecursionError):
            cursor = None
        if (full or not isinstance(cursor, list) or len(cursor) not in (2, 3) or cursor[0] != chat_id
                or not isinstance(cursor[1], str) or (len(cursor) == 3 and cursor[2] not in ("after", "around"))):
            raise HTTPException(status_code=422, detail={"code": "chat_page_cursor_invalid"})
        anchors = [index for index, item in enumerate(chat["items"]) if item["id"] == cursor[1]]
        if len(anchors) != 1:
            raise HTTPException(status_code=409, detail={"code": "chat_store_snapshot_changed", "storeId": target.store_id})
        direction = cursor[2] if len(cursor) == 3 else "before"
        if direction == "before":
            end = anchors[0]
        else:
            start = anchors[0] + (direction == "after")
    display_projected = not full and not owner and not context
    if full:
        page = chat
    elif direction == "before":
        page, start = packed_chat_page(chat, end, projected=display_projected)
    else:
        page, end = packed_chat_page(chat, start, forward=True, projected=display_projected)
    refs = record.get("compactionRecoveryRefs")
    discovering = (full or owner) and not missing_project_key and (
        record.get("compactionRecoveryRefsIncomplete")
        or (not isinstance(refs, list) and any(CHAT_ARCHIVE_REF_FIELD in item for item in record["items"]))
        or (isinstance(refs, list) and any(isinstance(ref, dict) and not ref.get("recoveryKeys") for ref in refs))
    )
    unavailable = {}
    already_projected = False
    try:
        archived = any(CHAT_ARCHIVE_REF_FIELD in item for item in (chat if owner else page)["items"])
        if display_projected and archived:
            # Decode and project one archived item at a time so multi-megabyte shards never accumulate in memory.
            projected_items = []
            for item in page["items"]:
                [decoded], _ = decode_archived_chats_with_reuse(
                    [{**page, "items": [item]}], target.path, unavailable=unavailable, include_model_context=False,
                )
                if not is_valid_chat_record(decoded):
                    raise ValueError("Invalid archived chat")
                projected_items.append(display_chat_item(decoded["items"][0], page, context=False))
            page = sanitize_chat_transcript({**page, "items": projected_items})
            already_projected = True
        else:
            # Owner CAS hashes the decoded record. Decode once and select the tail
            # locally; an ordinary display page only decodes the selected shards.
            [raw], _ = decode_archived_chats_with_reuse(
                [chat if owner else page], target.path, unavailable=unavailable,
                include_model_context=full or owner or context,
            )
            if not is_valid_chat_record(raw):
                raise ValueError("Invalid archived chat")
            if archived:
                # Packed responses have no turn identity until the selected shards are decoded.
                raw = sanitize_chat_transcript(raw)
            if owner and not full:
                included = {item["id"] for item in page["items"]} | set(owner_items)
                page["items"] = [item for item in raw["items"] if item["id"] in included or (
                    item.get("type") == "user" and item.get("clientTurnId") and isinstance(item.get("queueEnvelope"), dict)
                    and item.get("queueStatus") in ("queued", "waiting_for_resources", "paused", "steering"))]
                if raw.get("attachmentPayloads"):
                    hashes = {attachment.get("payloadHash") for item in page["items"]
                              if item.get("type") in ("user", "question_answer") for attachment in item.get("attachments", [])}
                    page["attachmentPayloads"] = {key: value for key, value in raw["attachmentPayloads"].items() if key in hashes}
            else:
                page = raw
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=409, detail={"code": "chat_archive_unavailable", "chatId": chat_id}) from exc
    if discovering:
        update = history._chat_with_recovery_index(record, raw, unavailable, record)
        update, source = _save_discovered_chat_refs(document, record, update, target, source)
        for field in ("compactionRecoveryRefs", "compactionRecoveryRefsIncomplete"):
            if field in update:
                page[field] = update[field]
                raw[field] = update[field]
            else:
                page.pop(field, None)
                raw.pop(field, None)
    next_before = json.dumps([chat_id, chat["items"][start]["id"]], separators=(",", ":")) if start > 0 else None
    next_after = json.dumps([chat_id, chat["items"][end - 1]["id"], "after"], separators=(",", ":")) if 0 < end < len(chat["items"]) else None
    response = {"ok": True, "chats": [page], "sourceRevision": source, "hasOlder": start > 0,
                "nextBefore": next_before, "nextAfter": next_after, "lastActionable": last_actionable_items(chat)}
    if not full and not owner and (not before or direction == "around"):
        response["navigationTurns"] = navigation_turns(chat["items"])
    if owner and not full:
        if "compactedAttachmentRefs" in raw:
            page["compactedAttachmentRefs"] = raw["compactedAttachmentRefs"]
        response.update(itemOrder=[item["id"] for item in raw["items"]],
                        chatDigests=chat_digests([raw]), chatMetadataShapes=chat_metadata_shapes([raw]))
    elif full:
        response.update(chatDigests=chat_digests([page]), chatMetadataShapes=chat_metadata_shapes([page]))
    if full and context:
        page = history._restore_public_chat_history(page)
    if not already_projected and (not full or context):
        response["chats"] = [project_chat_page(page, context=context)]
    return response


def _chat_source_revision_map(request: ChatTranscriptsRequest | SingleChatTranscriptRequest) -> dict[str, dict[str, Any]]:
    revisions: dict[str, dict[str, Any]] = {}
    for item in request.source_revisions:
        if not isinstance(item, dict):
            continue
        store_id = str(item.get("storeId") or "").strip()
        if store_id:
            revisions[store_id] = item
    return revisions


def _assert_chat_source_writable(
    target: SessionStoreTarget,
    *,
    scope: str,
    revisions: dict[str, dict[str, Any]],
    _transaction: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if target.store_id == "chat.project-index":
        source, recovery = inspect_chat_project_index()
    else:
        transaction_key = str(target.path.resolve(strict=False)).casefold()
        cached = _transaction.get(transaction_key) if _transaction is not None else None
        if cached is None:
            _ignored, source, recovery = load_chat_transcript_file(target, scope=scope)
        else:
            scan = scan_session_store(target)
            source = {
                "storeId": scan.get("storeId"),
                "scope": scope,
                "exists": scan.get("exists"),
                "digest": scan.get("digest"),
                "status": scan.get("status"),
            }
            recovery = None if scan.get("status") in {"ok", "missing"} else chat_recovery_marker(scan, scope=scope)
            cached_source = cached.get("source", {})
            if (bool(cached_source.get("exists")) != bool(source.get("exists"))
                    or not hmac.compare_digest(str(cached_source.get("digest") or ""), str(source.get("digest") or ""))):
                raise HTTPException(status_code=409, detail={"code": "chat_store_snapshot_changed", "storeId": target.store_id})
    _chat_source_blocked(recovery)
    _assert_chat_source_revision(source, revisions)
    return source


def _assert_chat_source_revision(source: dict[str, Any], revisions: dict[str, dict[str, Any]]) -> None:
    store_id = source["storeId"]
    expected = revisions.get(store_id)
    if expected is None:
        if bool(source.get("exists")):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "chat_store_snapshot_changed",
                    "storeId": store_id,
                },
            )
    else:
        expected_exists = bool(expected.get("exists"))
        expected_digest = str(expected.get("digest") or "")
        current_exists = bool(source.get("exists"))
        current_digest = str(source.get("digest") or "")
        if expected_exists != current_exists or not hmac.compare_digest(expected_digest, current_digest):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "chat_store_snapshot_changed",
                    "storeId": store_id,
                },
            )


def _assert_no_current_chat_source_id_conflicts(
    app_path: Path,
    project_sources: list[tuple[Path, str]],
    *,
    unavailable_app_projects: dict[str, str],
    _transaction: dict[str, Any] | None = None,
) -> None:
    """Fail before any write when durable sources disagree on one chat id."""

    seen: dict[str, str] = {}

    def admit(chat: dict[str, Any]) -> None:
        chat_id = str(chat.get("id") or "")
        if not chat_id:
            return
        fingerprint = chat_record_fingerprint(chat)
        previous = seen.get(chat_id)
        if previous is not None and previous != fingerprint:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "chat_store_duplicate_id_conflict",
                    "storeId": f"chat.merge.{hashlib.sha256(chat_id.encode('utf-8')).hexdigest()[:16]}",
                },
            )
        seen[chat_id] = fingerprint

    app_target = chat_store_target(app_path, scope="app")
    app_cached = _transaction.get(str(app_target.path.resolve(strict=False)).casefold()) if _transaction is not None else None
    if app_cached is not None:
        app_chats, app_recovery = app_cached["chats"], None
    else:
        app_chats, _source, app_recovery = load_chat_transcript_file(app_target, scope="app")
    if app_recovery:
        raise HTTPException(status_code=409, detail={"code": "chat_store_recovery_required", "recovery": app_recovery})
    if unavailable_app_projects:
        owned_paths = {chat["id"]: project_index._chat_path_key(str(chat.get("projectPath") or "")) for chat in app_chats}
        if any(owned_paths.get(chat_id) != key for chat_id, key in unavailable_app_projects.items()):
            raise HTTPException(status_code=409, detail={"code": "chat_store_project_unavailable"})
    for chat in app_chats:
        admit(chat)

    unique_projects: dict[str, tuple[Path, str]] = {}
    for path, project_path in project_sources:
        key = project_index.normalize_chat_project_key(project_path) or str(path).casefold()
        unique_projects[key] = (path, project_path)
    for path, project_path in unique_projects.values():
        target = chat_store_target(path, scope="project", project_path=project_path)
        project_cached = _transaction.get(str(target.path.resolve(strict=False)).casefold()) if _transaction is not None else None
        if project_cached is not None:
            project_chats, project_recovery = project_cached["chats"], None
        else:
            project_chats, _source, project_recovery = load_chat_transcript_file(target, scope="project")
        if project_recovery:
            raise HTTPException(status_code=409, detail={"code": "chat_store_recovery_required", "recovery": project_recovery})
        source_project_path = str(project_index.resolve_chat_project_root(project_path) or project_path)
        for chat in project_chats:
            admit({**chat, "projectPath": source_project_path})


def write_single_chat_storage(request: SingleChatTranscriptRequest) -> tuple[dict[str, Any], dict[str, Any] | None, str]:
    from chat_snapshot_transport import chat_metadata_shapes
    from chat_storage_delta import ChatStoragePatchError, materialize_chat_patch

    if sum((request.chat is not None, request.chat_patch is not None, request.delete)) != 1:
        raise HTTPException(status_code=422, detail={"code": "chat_single_operation_required"})
    revisions = _chat_source_revision_map(request)
    chat_id = request.chat_id
    with CHAT_TRANSCRIPTS_LOCK:
        missing_project_key = ""
        try:
            origin_target, origin_scope, origin_root = _chat_scope_target(request.project_path)
        except HTTPException as exc:
            if not request.delete or exc.detail.get("reason") != "project_missing":
                raise
            missing_project_key = project_index._chat_path_key(request.project_path)
            origin_target, origin_scope, origin_root = _chat_scope_target("")
        origin_document, origin_source, origin_recovery = _read_packed_chat_source(origin_target, origin_scope, origin_root)
        _chat_source_blocked(origin_recovery)
        origin_records = origin_document.get("chats", [])
        old_record = next((chat for chat in origin_records if chat["id"] == chat_id), None)
        # Retain only a destructive edit's removed suffix in this transaction's
        # store. A failed model dispatch can then restore even a legacy tool
        # that has no ledger entry. These rows never enter the display API.
        prior_undo = origin_document.get("branchUndo", {}).get(chat_id)
        undo = prior_undo
        if missing_project_key and old_record is not None and project_index._chat_path_key(str(old_record.get("projectPath") or "")) != missing_project_key:
            raise HTTPException(status_code=409, detail={"code": "chat_store_snapshot_changed", "storeId": origin_target.store_id})
        previous_chat = _owned_chat(old_record, origin_root) if old_record is not None else None
        reuse = None
        unavailable = {}
        if request.chat is not None:
            if old_record is not None:
                raise HTTPException(status_code=409, detail={"code": "chat_already_exists"})
            updated = request.chat
        else:
            if previous_chat is not None:
                _assert_chat_source_revision(origin_source, revisions)
            elif not missing_project_key:
                _assert_chat_source_revision(origin_source, revisions)
                raise HTTPException(status_code=404, detail={"code": "chat_not_found"})
            updated = None
            if request.chat_patch is not None:
                try:
                    records, reuse = decode_archived_chats_with_reuse([previous_chat], origin_target.path, unavailable=unavailable)
                    if not is_valid_chat_record(records[0]):
                        raise ValueError("Invalid archived chat")
                except (OSError, ValueError) as exc:
                    marker = chat_recovery_marker({**origin_source, "status": "needs_repair", "reason": "chat_archive_unavailable"}, scope=origin_scope)
                    raise HTTPException(status_code=409, detail={"code": "chat_store_recovery_required", "recovery": marker}) from exc
                try:
                    updated = materialize_chat_patch(
                        sanitize_chat_transcript(records[0]), request.chat_patch.model_dump(by_alias=True), current_is_owned=True,
                        display_patch=request.display_patch,
                    )
                    if request.restore_branch and undo and undo["turn"] == request.branch_edit_id:
                        [original], _ = decode_archived_chats_with_reuse([{"id": chat_id, "items": undo["items"]}], origin_target.path)
                        original_rows = {row["id"]: row for row in original["items"]}
                        updated["items"] = [original_rows.get(row["id"], row) for row in updated["items"]]
                        if undo.get("attachmentPayloads"):
                            updated["attachmentPayloads"] = {**undo["attachmentPayloads"], **updated.get("attachmentPayloads", {})}
                        undo = None
                    elif request.branch_edit_id and not request.restore_branch:
                        keep = set(request.chat_patch.item_order)
                        removed = [row for row in old_record["items"] if row["id"] not in keep]
                        if removed:
                            undo = {"turn": request.branch_edit_id, "items": removed}
                            missing_payloads = {key: value for key, value in records[0].get("attachmentPayloads", {}).items()
                                                if key not in updated.get("attachmentPayloads", {})}
                            if missing_payloads:
                                undo["attachmentPayloads"] = missing_payloads
                    if undo and any(
                        row.get("type") == "agent" and row.get("response", {}).get("clientTurnId") == undo["turn"]
                        or row.get("type") == "error" and row.get("id") == f"request-failed-{undo['turn']}"
                        for row in request.chat_patch.new_items.values()
                    ):
                        undo = None
                except ChatStoragePatchError as exc:
                    raise HTTPException(status_code=exc.status_code, detail={
                        "code": "chat_patch_base_changed" if exc.status_code == 409 else "chat_patch_invalid", "message": str(exc),
                    }) from exc

        destination_target, destination_scope, destination_root = origin_target, origin_scope, origin_root
        if updated is not None:
            updated = history._restore_new_display_turns(sanitize_chat_transcript(updated), _archived_display_item)
            if updated.get("id") != chat_id or not is_valid_chat_record(updated):
                raise HTTPException(status_code=422, detail={"code": "chat_record_invalid"})
            if is_empty_chat_transcript(updated):
                raise HTTPException(status_code=422, detail={"code": "chat_record_empty"})
            destination_target, destination_scope, destination_root = _chat_scope_target(updated.get("projectPath", ""))

        # Catalog discovery already identifies every known copy of an existing chat.
        # Use those exact sources on a same-scope patch, retaining the duplicate CAS.
        copies = {origin_target.path: (origin_document, origin_source, old_record)} if old_record is not None else {}
        seen = {origin_target.store_id}
        known_copies = CHAT_COPY_SCOPES.get((origin_target.path, chat_id)) if (
            request.chat_patch is not None and old_record is not None and destination_target.store_id == origin_target.store_id
        ) else None
        if known_copies is None:
            unmounted_project = False
            project_paths = ["", *project_index.load_chat_project_index_paths(), *project_index.requested_chat_project_paths(),
                             *(str(source.get("projectPath") or "") for source in revisions.values())]
        else:
            project_paths, unmounted_project = known_copies
        for project_path in project_paths:
            try:
                target, scope, root = _chat_scope_target(project_path)
            except HTTPException as exc:
                reason = exc.detail.get("reason")
                if reason == "project_unmounted":
                    unmounted_project = True
                if reason in {"project_missing", "project_unmounted"}:
                    continue
                raise
            if target.store_id in seen:
                continue
            seen.add(target.store_id)
            document, source, recovery = _read_packed_chat_source(target, scope, root)
            duplicate = next((record for record in document.get("chats", []) if record["id"] == chat_id), None)
            if duplicate is None:
                continue
            if request.chat is not None:
                raise HTTPException(status_code=409, detail={"code": "chat_already_exists"})
            _chat_source_blocked(recovery)
            _assert_chat_source_revision(source, revisions)
            if previous_chat is None:
                raise HTTPException(status_code=409, detail={"code": "chat_store_snapshot_changed", "storeId": target.store_id})
            candidate = _owned_chat(duplicate, root)
            if candidate != previous_chat and (
                _hydrated_chat_fingerprint(candidate, target, source)
                != _hydrated_chat_fingerprint(previous_chat, origin_target, origin_source)
            ):
                raise HTTPException(status_code=409, detail={"code": "chat_store_duplicate_id_conflict"})
            copies[target.path] = (document, source, duplicate)

        destination_document, destination_source = origin_document, origin_source
        archive_writes: dict[Path, bytes] = {}
        packed = None
        if updated is not None:
            if destination_target.store_id != origin_target.store_id:
                destination_document, destination_source, destination_recovery = _read_packed_chat_source(
                    destination_target, destination_scope, destination_root,
                )
                _chat_source_blocked(destination_recovery)
                if destination_target.path not in copies and any(chat["id"] == chat_id for chat in destination_document.get("chats", [])):
                    raise HTTPException(status_code=409, detail={"code": "chat_already_exists"})
                reuse = None
            if request.chat is not None or destination_target.store_id != origin_target.store_id:
                _assert_chat_source_revision(destination_source, revisions)
            updated = history._restore_cold_recovery_items(_owned_chat(updated, destination_root), origin_target.path)
            try:
                [packed], blobs = encode_archived_chats([updated], reuse=reuse)
                if unavailable and destination_target.path != origin_target.path:
                    raise HTTPException(status_code=409, detail={"code": "chat_archive_unavailable", "chatId": chat_id})
                packed = history._chat_with_recovery_index(packed, updated, unavailable, previous_chat)
                for field in ("compactionRecoveryRefs", "compactionRecoveryRefsIncomplete"):
                    updated.pop(field, None)
                    if field in packed:
                        updated[field] = packed[field]
                archive_writes = {chat_archive_blob_path(destination_target.path, digest): blob["data"]
                                  for digest, blob in blobs.items()}
                if undo and origin_target.path != destination_target.path:
                    [original], _ = decode_archived_chats_with_reuse([{"id": chat_id, "items": undo["items"]}], origin_target.path)
                    [moved], moved_blobs = encode_archived_chats([original])
                    undo = {**undo, "items": moved["items"]}
                    archive_writes.update({chat_archive_blob_path(destination_target.path, key): blob["data"]
                                           for key, blob in moved_blobs.items()})
            except (TypeError, ValueError, RecursionError) as exc:
                raise HTTPException(status_code=422, detail={"code": "chat_record_invalid"}) from exc

        documents: dict[Path, tuple[dict[str, Any], dict[str, Any]]] = {}
        for path, (document, source, _) in copies.items():
            records = []
            for record in document["chats"]:
                if record["id"] != chat_id:
                    records.append(record)
                elif path == destination_target.path and packed is not None:
                    records.append(packed)
            documents[path] = ({**document, "chats": records}, source)
        if packed is not None and destination_target.path not in copies:
            records = [*destination_document.get("chats", []), packed]
            documents[destination_target.path] = ({**destination_document, "chats": records}, destination_source)

        for path, (document, _) in documents.items():
            undos = dict(document.get("branchUndo", {}))
            if path == destination_target.path and packed is not None and undo:
                undos[chat_id] = undo
            else:
                undos.pop(chat_id, None)
            if undos:
                document["branchUndo"] = undos
            else:
                document.pop("branchUndo", None)

        emptied_projects = {project_index._chat_path_key(source["projectPath"])
                            for document, source in documents.values()
                            if source["scope"] == "project" and not document["chats"]}
        if request.delete and not missing_project_key and origin_scope == "app" and previous_chat is not None:
            app_project_path = str(previous_chat.get("projectPath") or "")
            if app_project_path and project_index._chat_project_root_status(app_project_path)[1] == "missing":
                missing_project_key = project_index._chat_path_key(app_project_path)
        if missing_project_key:
            emptied_projects.add(missing_project_key)
        if (packed is not None and destination_root) or emptied_projects:
            index_target = chat_project_index_target()
            index_document, index_source, index_recovery = _read_packed_chat_source(index_target, "app-index")
            _chat_source_blocked(index_recovery)
            project_paths = index_document.get("projectPaths", [])
            next_paths = list(project_paths)
            if emptied_projects:
                next_paths = [path for path in next_paths if project_index._chat_path_key(path) not in emptied_projects]
            if packed is not None and destination_root:
                destination_key = project_index._chat_path_key(destination_root)
                if all(project_index._chat_path_key(path) != destination_key for path in next_paths):
                    next_paths.append(destination_root)
            if next_paths != project_paths:
                _assert_chat_source_revision(index_source, revisions)
                if len(next_paths) > index_target.max_list_items:
                    raise HTTPException(status_code=413, detail={"code": "chat_project_index_full"})
                documents[index_target.path] = ({**index_document, "version": 1, "projectPaths": next_paths}, index_source)

        serialized: dict[Path, bytes] = {}
        source_revisions: list[dict[str, Any]] = []
        try:
            for path, (document, source) in documents.items():
                if "chats" in document:
                    if len(document["chats"]) > CHAT_TRANSCRIPTS_MAX_CHATS:
                        raise HTTPException(status_code=413, detail={"code": "chat_store_record_limit"})
                    has_archived = any(is_archived_transcript_item(item) for record in document["chats"] for item in record["items"])
                    document["version"] = 2 if has_archived else document.get("version", 1)
                    if source["scope"] == "project":
                        document.setdefault("scope", "project")
                data = json.dumps(document, ensure_ascii=False, allow_nan=False).encode("utf-8")
                if len(data) > CHAT_TRANSCRIPTS_MAX_BYTES:
                    raise HTTPException(status_code=413, detail={"code": "chat_store_size_limit"})
                serialized[path] = data
                source_revisions.append({**source, "exists": True, "status": "ok", "digest": hashlib.sha256(data).hexdigest()})
        except (TypeError, ValueError, RecursionError) as exc:
            raise HTTPException(status_code=422, detail={"code": "chat_record_invalid"}) from exc

        snapshots: dict[Path, bytes | None] = {}
        parent_existence: dict[Path, bool] = {}
        try:
            snapshots, parent_existence = snapshot_chat_storage_files([*archive_writes, *serialized])
            for path, (_, source) in documents.items():
                previous = snapshots[path]
                current = {**source, "exists": previous is not None,
                           "digest": hashlib.sha256(previous).hexdigest() if previous is not None else ""}
                _assert_chat_source_revision(current, {source["storeId"]: source})
            for path, data in archive_writes.items():
                previous = snapshots[path]
                if previous is not None and previous != data:
                    raise OSError("Chat evidence archive integrity conflict")
                if previous is None:
                    atomic_io.atomic_write_bytes(path, data)
            for path, data in serialized.items():
                atomic_io.atomic_write_bytes(path, data)
        except OSError as exc:
            rolled_back = restore_chat_storage_files(snapshots, parent_existence)
            raise HTTPException(status_code=500, detail=(
                "Unable to write chat storage; all source files were restored." if rolled_back else
                "Unable to write chat storage and exact rollback could not be verified; run Doctor before retrying."
            )) from exc

        for path in copies:
            CHAT_COPY_SCOPES.pop((path, chat_id), None)
        if updated is not None:
            CHAT_COPY_SCOPES[destination_target.path, chat_id] = ([], unmounted_project)
        cleanup = {"deletedCount": 0, "leftBehindCount": 0}
        for path, (prior_document, _, removed) in copies.items():
            committed = documents[path][0]
            pruned = prune_chat_archive_blobs(path, [removed, *prior_document.get("branchUndo", {}).values()],
                                             [*committed["chats"], *committed.get("branchUndo", {}).values()])
            for key in cleanup:
                cleanup[key] += pruned[key]
        changed = [updated] if updated is not None else []
        display_items = []
        if updated is not None and (request.display_patch or request.chat is not None):
            changed_ids = (set(request.chat_patch.item_patches) | set(request.chat_patch.new_items)
                           if request.chat_patch is not None else None)
            for row in updated["items"]:
                if row.get("type") not in ("agent", "result") or (changed_ids is not None and row["id"] not in changed_ids):
                    continue
                display_items.extend(project_chat_page({**updated, "items": [row]})["items"])
        vault_retention: dict[str, Any] = {}
        if not unmounted_project:
            try:
                # Keep retention in commit order. An offline project could
                # still own a copy of this chat and reference its attachments.
                vault_chat_id = chat_id.strip()
                refs = attachments.collect_vault_attachment_refs(changed)
                if undo and updated is not None:
                    refs[chat_id].update(attachments.collect_vault_attachment_refs([{**undo, "id": chat_id}])[chat_id])
                vault_retention = attachments.chat_attachment_vault_store().retain_chat(vault_chat_id, refs.get(vault_chat_id, set()))
            except Exception:
                pass
        return ({"ok": True, "sourceRevisions": source_revisions, "chatDigests": chat_digests(changed),
                 "chatMetadataShapes": chat_metadata_shapes(changed),
                 **({"chatDisplayItems": display_items} if display_items else {}),
                 "chatRecoveryRefs": ({chat_id: list(updated.get("compactionRecoveryRefs", []))}
                                      if isinstance(updated, dict) and updated.get("compactionRecoveryRefs") else {}),
                 "archiveCleanup": cleanup,
                 "vaultRetention": vault_retention}, updated, destination_root)


def write_chat_transcripts_storage(
    request: ChatTranscriptsRequest,
    *,
    retain_vault: bool = False,
    _transaction: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[tuple[MemoryScope, str, list[dict[str, Any]]]]]:
    # Delta requests are materialized from raw server records while holding
    # the same lock as the existing whole-snapshot CAS writer.  The recursive
    # call below then reuses all existing source validation and atomic writes.
    from chat_snapshot_transport import chat_digests as _chat_digests, chat_metadata_shapes as _chat_metadata_shapes

    if request.chat_patches is not None:
        from chat_storage_delta import ChatStoragePatchError, materialize_chat_patches

        transaction = _transaction if _transaction is not None else {}
        with CHAT_TRANSCRIPTS_LOCK:
            app_path = project_index.chat_transcripts_path()
            app_target = chat_store_target(app_path, scope="app")
            app_chats, _app_source, app_recovery = load_chat_transcript_file(
                app_target,
                scope="app",
                self_heal_app_owned=False,
                _transaction=transaction,
            )
            if app_recovery:
                raise HTTPException(
                    status_code=409,
                    detail={"code": "chat_store_recovery_required", "recovery": app_recovery},
                )
            current_chats: list[dict[str, Any]] = [*app_chats]
            delta_project_targets: list[SessionStoreTarget] = []
            index_source, index_recovery, project_paths = _scan_chat_project_index()
            if index_recovery:
                raise HTTPException(
                    status_code=409,
                    detail={"code": "chat_store_recovery_required", "recovery": index_recovery},
                )
            for revision in request.source_revisions:
                if isinstance(revision, dict) and str(revision.get("scope") or "") == "project":
                    project_path = str(revision.get("projectPath") or "").strip()
                    if project_path:
                        project_paths.append(project_path)
            seen_projects: set[str] = set()
            for project_path in project_paths:
                try:
                    project_target, _, source_project_path = _chat_scope_target(project_path)
                except HTTPException as exc:
                    if exc.detail.get("reason") in {"project_missing", "project_unmounted"}:
                        continue
                    raise
                if project_target.store_id in seen_projects:
                    continue
                seen_projects.add(project_target.store_id)
                delta_project_targets.append(project_target)
                project_chats, _project_source, project_recovery = load_chat_transcript_file(
                    project_target,
                    scope="project",
                    self_heal_app_owned=False,
                    _transaction=transaction,
                )
                if project_recovery:
                    raise HTTPException(
                        status_code=409,
                        detail={"code": "chat_store_recovery_required", "recovery": project_recovery},
                    )
                current_chats.extend({**chat, "projectPath": source_project_path} for chat in project_chats)
            try:
                patch_payload = {
                    chat_id: patch.model_dump(by_alias=True)
                    for chat_id, patch in request.chat_patches.items()
                }
                materialized = materialize_chat_patches(current_chats, request.chats, patch_payload)
            except ChatStoragePatchError as exc:
                if exc.status_code == 422:
                    # Resolve stale source membership before calling the
                    # otherwise-valid delta envelope malformed. A chat may
                    # have been created or deleted after this client's read;
                    # the exact-coverage check cannot distinguish that from
                    # a bad patch until its existing source CAS is evaluated.
                    # Keep this failure-only so successful delta saves still
                    # pass through the existing CAS exactly once below.
                    revisions = _chat_source_revision_map(request)
                    _assert_chat_source_writable(
                        app_target,
                        scope="app",
                        revisions=revisions,
                        _transaction=transaction,
                    )
                    _assert_chat_source_writable(
                        chat_project_index_target(),
                        scope="app-index",
                        revisions=revisions,
                        _transaction=transaction,
                    )
                    for project_target in delta_project_targets:
                        _assert_chat_source_writable(
                            project_target,
                            scope="project",
                            revisions=revisions,
                            _transaction=transaction,
                        )
                raise HTTPException(
                    status_code=exc.status_code,
                    detail={
                        "code": "chat_patch_base_changed" if exc.status_code == 409 else "chat_patch_invalid",
                        "message": str(exc),
                    },
                ) from exc
            return write_chat_transcripts_storage(
                ChatTranscriptsRequest(chats=materialized, sourceRevisions=request.source_revisions),
                retain_vault=retain_vault,
                _transaction=transaction,
            )

    if len(request.chats) > CHAT_TRANSCRIPTS_MAX_CHATS:
        raise HTTPException(
            status_code=413,
            detail=f"Chat storage accepts at most {CHAT_TRANSCRIPTS_MAX_CHATS} chats; no data was written.",
        )
    invalid_chat_count = sum(1 for chat in request.chats if not is_valid_chat_record(chat))
    chat_ids = [str(chat.get("id") or "") for chat in request.chats]
    if invalid_chat_count or len(set(chat_ids)) != len(chat_ids):
        raise HTTPException(
            status_code=422,
            detail="Chat storage rejected malformed or duplicate chat records; no data was written.",
        )
    chats = [
        sanitized
        for chat in request.chats
        for sanitized in [sanitize_chat_transcript(chat)]
        if not is_empty_chat_transcript(sanitized)
    ]
    app_chats: list[dict[str, Any]] = []
    project_groups: dict[str, dict[str, Any]] = {}
    unavailable_app_projects: dict[str, str] = {}
    for chat in chats:
        project_path = str(chat.get("projectPath") or "").strip()
        if not project_path:
            app_chats.append(chat)
            continue
        try:
            target, _, root = _chat_scope_target(project_path)
        except HTTPException as exc:
            if exc.detail.get("reason") not in {"project_missing", "project_unmounted"}:
                raise
            unavailable_app_projects[chat["id"]] = project_index._chat_path_key(project_path)
            app_chats.append(chat)
            continue
        group = project_groups.setdefault(project_index._chat_path_key(root), {"path": target.path, "projectPath": root, "chats": []})
        group["chats"].append(chat)
    app_path = project_index.chat_transcripts_path()
    archive_writes: dict[Path, bytes] = {}
    archive_chats_by_store: dict[Path, list[dict[str, Any]]] = {}
    stored_chats_for_digest: list[dict[str, Any]] = []
    stored_recovery_refs: dict[str, dict[str, Any]] = {}

    def archive_document(records: list[dict[str, Any]], path: Path, **fields: Any) -> str:
        cache_key = str(path.resolve(strict=False)).casefold()
        cached = _transaction.get(cache_key) if _transaction is not None else None
        reuse = cached.get("archiveReuse") if cached is not None else None
        records = [history._restore_cold_recovery_items(record, path) for record in records]
        packed, blobs = encode_archived_chats(records, reuse=reuse)
        for source, packed_chat in zip(records, packed, strict=True):
            packed_chat.update(history._chat_with_recovery_index(packed_chat, source, {}, None))
            packed_chat.pop("compactionRecoveryRefsIncomplete", None)
            # The returned digest must describe the record exactly as it is read back.
            stored_recovery_refs[packed_chat["id"]] = {"compactionRecoveryRefs": packed_chat["compactionRecoveryRefs"]}
        for digest, blob in blobs.items():
            archive_writes[chat_archive_blob_path(path, digest)] = blob["data"]
        archive_chats_by_store[path] = packed
        has_archived_items = any(
            isinstance(item, dict) and is_archived_transcript_item(item)
            for chat in packed if isinstance(chat, dict)
            for items in [chat.get("items")]
            for item in (items if isinstance(items, list) else [])
        )
        return json.dumps({"version": 2 if blobs or has_archived_items else 1, **fields, "chats": packed},
                          ensure_ascii=False, allow_nan=False)

    try:
        serialized = archive_document(app_chats, app_path)
        if len(serialized.encode("utf-8")) > CHAT_TRANSCRIPTS_MAX_BYTES:
            raise HTTPException(status_code=413, detail="会话记录超过单个存储源的 16MB 上限，请删除旧会话后重试。")
        project_serialized: list[tuple[Path, str, int]] = []
        for group in project_groups.values():
            payload = archive_document(group["chats"], group["path"], scope="project")
            if len(payload.encode("utf-8")) > CHAT_TRANSCRIPTS_MAX_BYTES:
                raise HTTPException(status_code=413, detail="会话记录超过单个存储源的 16MB 上限，请删除旧会话后重试。")
            project_serialized.append((group["path"], payload, len(group["chats"])))
    except (TypeError, ValueError, RecursionError) as exc:
        raise HTTPException(
            status_code=422,
            detail="Chat storage rejected a non-JSON or excessively nested value; no data was written.",
        ) from exc
    with CHAT_TRANSCRIPTS_LOCK:
        revisions = _chat_source_revision_map(request)
        stale_project_sources: dict[str, tuple[str, Path]] = {}
        current_project_keys = set(project_groups.keys())
        index_source, index_recovery, indexed_project_paths = _scan_chat_project_index()
        _chat_source_blocked(index_recovery)
        _assert_chat_source_revision(index_source, revisions)
        candidate_project_paths = list(indexed_project_paths)
        indexed_project_keys = {project_index._chat_path_key(path) for path in indexed_project_paths}
        retained_unmounted_projects: dict[str, str] = {}
        unmounted_project = False
        for revision in revisions.values():
            if (
                revision.get("scope") == "project"
                and revision.get("status") == "ok"
                and revision.get("exists") is True
                and isinstance(revision.get("projectPath"), str)
            ):
                candidate_project_paths.append(str(revision["projectPath"]))
        for project_path in candidate_project_paths:
            try:
                target, _, root = _chat_scope_target(project_path)
            except HTTPException as exc:
                reason = exc.detail.get("reason")
                if reason == "project_unmounted":
                    unmounted_project = True
                    key = project_index._chat_path_key(project_path)
                    if key in indexed_project_keys:
                        retained_unmounted_projects.setdefault(key, project_path)
                if reason in {"project_missing", "project_unmounted"}:
                    continue
                raise
            project_key = project_index._chat_path_key(root)
            if project_key in current_project_keys:
                continue
            revision = revisions.get(target.store_id)
            if revision is not None and str(revision.get("projectPath") or ""):
                resolved_revision_root = project_index.resolve_chat_project_root(str(revision.get("projectPath") or ""))
                if resolved_revision_root is None or project_index.normalize_chat_project_key(str(resolved_revision_root)) != project_key:
                    continue
            stale_project_sources[project_key] = (project_path, target.path)
        stale_project_files = list(stale_project_sources.values())

        _assert_chat_source_writable(
            chat_store_target(app_path, scope="app"),
            scope="app",
            revisions=revisions,
            _transaction=_transaction,
        )
        for group in project_groups.values():
            _assert_chat_source_writable(
                chat_store_target(group["path"], scope="project", project_path=group["projectPath"]),
                scope="project",
                revisions=revisions,
                _transaction=_transaction,
            )
        for project_path, project_file in stale_project_files:
            _assert_chat_source_writable(
                chat_store_target(project_file, scope="project", project_path=project_path),
                scope="project",
                revisions=revisions,
                _transaction=_transaction,
            )

        _assert_no_current_chat_source_id_conflicts(
            app_path,
            [
                *[(group["path"], group["projectPath"]) for group in project_groups.values()],
                *[(project_file, project_path) for project_path, project_file in stale_project_files],
            ],
            unavailable_app_projects=unavailable_app_projects,
            _transaction=_transaction,
        )

        index_path = project_index.chat_project_index_path()
        mutation_paths = [
            *archive_writes,
            app_path,
            *[path for path, _payload, _count in project_serialized],
            *[path for _project_path, path in stale_project_files],
            index_path,
        ]
        storage_snapshot: dict[Path, bytes | None] = {}
        parent_existence: dict[Path, bool] = {}
        storage_phase = "snapshot"
        try:
            storage_snapshot, parent_existence = snapshot_chat_storage_files(mutation_paths)
            # Immutable blobs belong to this transcript source and its backups.
            # Save before references; the existing transaction rolls back both.
            for path, data in archive_writes.items():
                storage_phase = "archive_integrity_check"
                previous = storage_snapshot[path]
                if previous is not None and previous != data:
                    raise OSError("Chat evidence archive integrity conflict")
                if previous is None:
                    storage_phase = "archive_blob_write"
                    atomic_io.atomic_write_bytes(path, data)
            storage_phase = "app_transcript_write"
            atomic_io.atomic_write_text(app_path, serialized)
            for path, payload, _count in project_serialized:
                storage_phase = "project_transcript_write"
                atomic_io.atomic_write_text(path, payload)
            for _project_path, path in stale_project_files:
                if path.exists():
                    storage_phase = "stale_project_delete"
                    path.unlink()
            storage_phase = "project_index_write"
            atomic_io.atomic_write_json(
                index_path,
                {"version": 1, "projectPaths": [*[str(group["projectPath"]) for group in project_groups.values()],
                                                *retained_unmounted_projects.values()]},
            )
        except OSError as exc:
            _emit_storage_error(
                "error",
                "chat_storage",
                "Chat transcript storage write failed.",
                {
                    "stage": storage_phase,
                    "exceptionType": type(exc).__name__,
                    "errno": getattr(exc, "errno", None),
                    "winerror": getattr(exc, "winerror", None),
                },
                context=None,
                essential=True,
            )
            rollback_ok = restore_chat_storage_files(storage_snapshot, parent_existence)
            detail = (
                "Unable to write chat storage; all source files were restored."
                if rollback_ok
                else "Unable to write chat storage and exact rollback could not be verified; run Doctor before retrying."
            )
            raise HTTPException(status_code=500, detail=detail) from exc
        # Only after every transcript reference and project index has
        # committed, remove previously referenced blobs absent from the new
        # snapshot. Invalid documents or changed/unknown blobs are preserved.
        archive_cleanup = {"deletedCount": 0, "leftBehindCount": 0}
        transcript_paths = {
            app_path,
            *[path for path, _payload, _count in project_serialized],
            *[path for _project_path, path in stale_project_files],
        }
        for path in transcript_paths:
            original = storage_snapshot.get(path)
            if original is None:
                continue
            try:
                previous_document = load_strict_json(original.decode("utf-8-sig"))
                previous_chats = previous_document.get("chats") if isinstance(previous_document, dict) else None
                if not isinstance(previous_chats, list):
                    continue
                pruned = prune_chat_archive_blobs(
                    path,
                    previous_chats,
                    archive_chats_by_store.get(path, []),
                )
                for key in archive_cleanup:
                    archive_cleanup[key] += int(pruned.get(key) or 0)
            except (UnicodeDecodeError, ValueError, TypeError, OSError):
                continue
        for _project_path, path in stale_project_files:
            parent = path.parent
            try:
                if parent.name == ".vrcforge" and parent.exists() and not any(parent.iterdir()):
                    parent.rmdir()
            except OSError:
                pass

        source_revisions: list[dict[str, Any]] = []
        app_target = chat_store_target(app_path, scope="app")
        app_scan = scan_session_store(app_target)
        app_source = {"storeId": app_scan.get("storeId"), "scope": "app", "exists": app_scan.get("exists"), "digest": app_scan.get("digest"), "status": app_scan.get("status")}
        stored_chats_for_digest.extend({**chat, **stored_recovery_refs[chat["id"]]} for chat in app_chats)
        source_revisions.append(app_source)
        index_source, _index_recovery = inspect_chat_project_index()
        source_revisions.append(index_source)
        for group in project_groups.values():
            project_target = chat_store_target(group["path"], scope="project", project_path=group["projectPath"])
            project_scan = scan_session_store(project_target)
            source = {"storeId": project_scan.get("storeId"), "scope": "project", "exists": project_scan.get("exists"), "digest": project_scan.get("digest"), "status": project_scan.get("status")}
            source_project_path = str(project_index.resolve_chat_project_root(str(group["projectPath"])) or group["projectPath"])
            stored_chats_for_digest.extend(
                {**chat, **stored_recovery_refs[chat["id"]], "projectPath": source_project_path}
                for chat in group["chats"]
            )
            source_revisions.append(source)

        vault_retention: dict[str, Any] = {}
        if retain_vault and not unmounted_project:
            try:
                # The entire live-reference snapshot is required for safe pruning.
                vault_retention = attachments.chat_attachment_vault_store().retain(attachments.collect_vault_attachment_refs(chats))
            except Exception:
                pass
        CHAT_COPY_SCOPES.clear()

    project_paths = [{"path": str(path), "count": count} for path, _payload, count in project_serialized]
    automatic_groups = [(MemoryScope("user", "user"), "", app_chats)]
    automatic_groups.extend(
        (
            MemoryScope("project", project_scope_key(str(group["projectPath"]))),
            str(group["projectPath"]),
            list(group["chats"]),
        )
        for group in project_groups.values()
    )
    return (
        {
            "ok": True,
            "path": str(app_path),
            "count": len(chats),
            "appCount": len(app_chats),
            "projectPaths": project_paths,
            "sourceRevisions": source_revisions,
            "chatDigests": _chat_digests(stored_chats_for_digest),
            "chatMetadataShapes": _chat_metadata_shapes(stored_chats_for_digest),
            "archiveCleanup": archive_cleanup,
            **({"vaultRetention": vault_retention} if retain_vault else {}),
        },
        chats,
        automatic_groups,
    )


def _remember_chat_save_receipt(save_key: tuple[str, str], receipt: dict[str, Any]) -> None:
    CHAT_SAVE_RECEIPTS[save_key] = receipt
    if len(CHAT_SAVE_RECEIPTS) > CHAT_SAVE_RECEIPT_LIMIT:
        del CHAT_SAVE_RECEIPTS[next(iter(CHAT_SAVE_RECEIPTS))]


def commit_chat_transcripts(
    request: ChatTranscriptsRequest,
) -> tuple[dict[str, Any], list[tuple[MemoryScope, str, list[dict[str, Any]]]] | None, bool]:
    save_key = (request.chat_origin_id, request.chat_save_id) if request.chat_origin_id and request.chat_save_id else None
    with CHAT_TRANSCRIPTS_LOCK:
        if save_key is not None and save_key in CHAT_SAVE_RECEIPTS:
            return CHAT_SAVE_RECEIPTS[save_key], None, False
        receipt, _, automatic_groups = write_chat_transcripts_storage(request, retain_vault=True)
        if save_key is not None:
            _remember_chat_save_receipt(save_key, receipt)
        return receipt, automatic_groups, save_key is not None


def commit_single_chat(
    request: SingleChatTranscriptRequest,
) -> tuple[dict[str, Any], tuple[dict[str, Any] | None, str] | None, bool]:
    save_key = (request.chat_origin_id, request.chat_save_id) if request.chat_origin_id and request.chat_save_id else None
    with CHAT_TRANSCRIPTS_LOCK:
        if save_key is not None and save_key in CHAT_SAVE_RECEIPTS:
            return CHAT_SAVE_RECEIPTS[save_key], None, False
        receipt, chat, project_path = write_single_chat_storage(request)
        if save_key is not None:
            _remember_chat_save_receipt(save_key, receipt)
        return receipt, (chat, project_path), save_key is not None


def is_empty_chat_transcript(chat: dict[str, Any]) -> bool:
    items = chat.get("items")
    title = str(chat.get("title") or "").strip()
    session_id = str(chat.get("sessionId") or chat.get("session_id") or "").strip()
    return isinstance(items, list) and not items and not title and not session_id


def sanitize_chat_transcript(chat: dict[str, Any]) -> dict[str, Any]:
    items = chat.get("items")
    if not isinstance(items, list):
        return chat
    return history.visible_transcript(chat)
