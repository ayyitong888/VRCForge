"""Chat attachment vault, retained references and chunked upload storage."""
from __future__ import annotations

import base64
import mimetypes
import re
import secrets
import time
from pathlib import Path
from threading import Lock
from typing import Any

from fastapi import HTTPException

from backend.sessions import project_index
from backend.tools.contracts import AgentGatewayError
from chat_attachment_limits import RUNTIME_ATTACHMENT_DATA_URL_MAX_CHARS
from chat_attachment_vault import (
    ARCHIVE_MAX_BYTES, INSPECTION_SCHEMA as CHAT_ATTACHMENT_INSPECTION_SCHEMA,
    ChatAttachmentVault, ChatAttachmentVaultError, extract_archive_entry_text,
    guard_vault_archive, inspect_image_bytes, inspect_vault_unitypackage, is_vault_payload_hash,
)
from pdf_document_reader import pdf_options, read_pdf_document, set_pdf_next_request
import outfit_package_inspector as outfit_package_inspector_domain


_CHAT_ATTACHMENT_VAULT: ChatAttachmentVault | None = None
_CHAT_ATTACHMENT_VAULT_LOCK = Lock()
_CHAT_ATTACHMENT_UPLOADS: dict[str, dict[str, Any]] = {}
_CHAT_ATTACHMENT_UPLOAD_LOCK = Lock()
CHAT_ATTACHMENT_UPLOAD_CHUNK_MAX_BYTES = 8 * 1024 * 1024
CHAT_ATTACHMENT_UPLOAD_STALE_SECONDS = 60 * 60
CHAT_ATTACHMENT_UPLOAD_MAX_SESSIONS = 16
CHAT_ATTACHMENT_UPLOAD_MAX_STAGED_BYTES = 2 * ARCHIVE_MAX_BYTES
CHAT_ATTACHMENT_UPLOAD_MAX_SESSIONS_PER_CHAT = 4


def chat_attachment_vault_store() -> ChatAttachmentVault:
    global _CHAT_ATTACHMENT_VAULT
    root = project_index.state_root() / "chat-attachments"
    if _CHAT_ATTACHMENT_VAULT is None or _CHAT_ATTACHMENT_VAULT.root != root:
        with _CHAT_ATTACHMENT_VAULT_LOCK:
            if _CHAT_ATTACHMENT_VAULT is None or _CHAT_ATTACHMENT_VAULT.root != root:
                _CHAT_ATTACHMENT_VAULT = ChatAttachmentVault(root)
                _cleanup_stale_chat_attachment_upload_files(root, time.time())
    return _CHAT_ATTACHMENT_VAULT


def _vault_inline_runtime_images(attachments: list[dict[str, Any]], owner: str) -> list[dict[str, Any]]:
    """Give direct App image uploads the same retained source as composer uploads."""
    result = []
    for raw in attachments:
        if not isinstance(raw, dict):
            continue
        row = dict(raw)
        result.append(row)
        data_url = row.get("dataUrl") or row.get("data_url")
        if row.get("vaultPayloadHash") or row.get("vault_payload_hash") or not isinstance(data_url, str):
            continue
        header, _delimiter, payload = data_url.partition(",")
        if (not header.startswith("data:image/") or not header.endswith(";base64")
                or len(data_url) > RUNTIME_ATTACHMENT_DATA_URL_MAX_CHARS):
            continue
        media_type = header[5:-7]
        name = str(row.get("name") or "")
        if not Path(name).suffix:
            name = (name or "attached-image") + (mimetypes.guess_extension(media_type) or "")
        try:
            stored = chat_attachment_vault_store().ingest(
                data=base64.b64decode(payload, validate=True), name=name, declared_type=media_type, chat_id=owner,
            )
        except (ChatAttachmentVaultError, ValueError, OSError):
            # Keep direct image handling available even if its exact payload
            # cannot be retained by the existing vault.
            continue
        row.update(vaultPayloadHash=stored["payloadHash"], vaultKind=stored["kind"])
    return result


def _cleanup_stale_chat_attachment_upload_files(root: Path, now: float) -> None:
    uploads_dir = root / "uploads"
    if not uploads_dir.is_dir():
        return
    for path in uploads_dir.glob("*.partial"):
        try:
            if now - path.stat().st_mtime > CHAT_ATTACHMENT_UPLOAD_STALE_SECONDS:
                path.unlink(missing_ok=True)
        except OSError:
            continue


def _cleanup_stale_chat_attachment_uploads(now: float) -> None:
    stale_ids = [
        upload_id
        for upload_id, entry in _CHAT_ATTACHMENT_UPLOADS.items()
        if now - float(entry.get("updatedAt") or entry.get("createdAt") or 0.0) > CHAT_ATTACHMENT_UPLOAD_STALE_SECONDS
    ]
    for upload_id in stale_ids:
        entry = _CHAT_ATTACHMENT_UPLOADS.pop(upload_id, None)
        if entry:
            try:
                Path(str(entry["path"])).unlink(missing_ok=True)
            except OSError:
                pass
    _cleanup_stale_chat_attachment_upload_files(chat_attachment_vault_store().root, now)


def _chat_attachment_upload_path(upload_id: str) -> Path:
    uploads_dir = chat_attachment_vault_store().root / "uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)
    return uploads_dir / f"{upload_id}.partial"


def _take_chat_attachment_upload(upload_id: str) -> dict[str, Any]:
    key = str(upload_id or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", key):
        raise HTTPException(status_code=400, detail="Invalid chat attachment upload id.")
    with _CHAT_ATTACHMENT_UPLOAD_LOCK:
        entry = _CHAT_ATTACHMENT_UPLOADS.pop(key, None)
    if entry is None:
        raise HTTPException(status_code=404, detail="Chat attachment upload session was not found.")
    return entry


def collect_vault_attachment_refs(chats: list[dict[str, Any]]) -> dict[str, set[str]]:
    """Collect every payloadHash a durable transcript still references, per chat.

    保守收集：user items 的 attachments、compactedAttachmentRefs、
    attachmentPayloads 键全算活引用——多收无害（retain 只按索引匹配），
    漏收会误删仍被引用的附件体。
    """

    refs: dict[str, set[str]] = {}
    for chat in chats:
        chat_id = str(chat.get("id") or "").strip()
        if not chat_id:
            continue
        hashes: set[str] = set()
        items = chat.get("items") if isinstance(chat.get("items"), list) else []
        for item in items:
            if not isinstance(item, dict):
                continue
            attachments = item.get("attachments") if isinstance(item.get("attachments"), list) else []
            for attachment in attachments:
                if isinstance(attachment, dict):
                    value = str(attachment.get("payloadHash") or "").strip().lower()
                    if is_vault_payload_hash(value):
                        hashes.add(value)
                    vault_value = str(attachment.get("vaultPayloadHash") or "").strip().lower()
                    if is_vault_payload_hash(vault_value):
                        hashes.add(vault_value)
        compacted = chat.get("compactedAttachmentRefs") if isinstance(chat.get("compactedAttachmentRefs"), list) else []
        for reference in compacted:
            if isinstance(reference, dict):
                value = str(reference.get("payloadHash") or "").strip().lower()
                if is_vault_payload_hash(value):
                    hashes.add(value)
                vault_value = str(reference.get("vaultPayloadHash") or "").strip().lower()
                if is_vault_payload_hash(vault_value):
                    hashes.add(vault_value)
        payloads = chat.get("attachmentPayloads") if isinstance(chat.get("attachmentPayloads"), dict) else {}
        for key in payloads:
            value = str(key or "").strip().lower()
            if is_vault_payload_hash(value):
                hashes.add(value)
        refs[chat_id] = hashes
    return refs


def begin_upload(*, name: str, size: int, chat_id: str, declared_type: str) -> dict[str, Any]:
    now = time.time()
    upload_id = secrets.token_urlsafe(24)
    path = _chat_attachment_upload_path(upload_id)
    with _CHAT_ATTACHMENT_UPLOAD_LOCK:
        _cleanup_stale_chat_attachment_uploads(now)
        if len(_CHAT_ATTACHMENT_UPLOADS) >= CHAT_ATTACHMENT_UPLOAD_MAX_SESSIONS:
            raise HTTPException(status_code=429, detail="Too many active chat attachment uploads.")
        staged_bytes = sum(int(entry.get("size") or 0) for entry in _CHAT_ATTACHMENT_UPLOADS.values())
        if staged_bytes + size > CHAT_ATTACHMENT_UPLOAD_MAX_STAGED_BYTES:
            raise HTTPException(status_code=429, detail="Active chat attachment uploads exceed the staging quota.")
        active_for_chat = sum(
            1 for entry in _CHAT_ATTACHMENT_UPLOADS.values() if str(entry.get("chatId") or "") == chat_id
        )
        if active_for_chat >= CHAT_ATTACHMENT_UPLOAD_MAX_SESSIONS_PER_CHAT:
            raise HTTPException(status_code=429, detail="This chat has too many active attachment uploads.")
        try:
            path.touch(exist_ok=False)
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"Could not stage chat attachment upload: {exc}") from exc
        _CHAT_ATTACHMENT_UPLOADS[upload_id] = {
            "path": str(path),
            "name": name,
            "chatId": chat_id,
            "declaredType": declared_type,
            "size": size,
            "received": 0,
            "createdAt": now,
            "updatedAt": now,
        }
    return {
        "ok": True,
        "uploadId": upload_id,
        "chunkSize": CHAT_ATTACHMENT_UPLOAD_CHUNK_MAX_BYTES,
        "size": size,
    }


def append_upload_chunk(upload_id: str, offset: int, chunk: bytes) -> dict[str, Any]:
    """Append one bounded chunk without blocking the FastAPI event loop on disk I/O."""

    with _CHAT_ATTACHMENT_UPLOAD_LOCK:
        entry = _CHAT_ATTACHMENT_UPLOADS.get(upload_id)
        if entry is None:
            raise HTTPException(status_code=404, detail="Chat attachment upload session was not found.")
        received = int(entry["received"])
        total_size = int(entry["size"])
        if offset != received:
            raise HTTPException(status_code=409, detail=f"Upload offset mismatch: expected {received}, received {offset}.")
        if received + len(chunk) > total_size:
            raise HTTPException(status_code=413, detail="Chat attachment upload exceeds its declared size.")
        try:
            with Path(str(entry["path"])).open("ab") as handle:
                handle.write(chunk)
                handle.flush()
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"Could not append chat attachment upload: {exc}") from exc
        entry["received"] = received + len(chunk)
        entry["updatedAt"] = time.time()
        return {"ok": True, "uploadId": upload_id, "received": entry["received"], "size": total_size}


def finish_upload(upload_id: str) -> dict[str, Any]:
    entry = _take_chat_attachment_upload(upload_id)
    path = Path(str(entry["path"]))
    try:
        if int(entry["received"]) != int(entry["size"]):
            raise HTTPException(
                status_code=409,
                detail=f"Chat attachment upload is incomplete ({entry['received']}/{entry['size']} bytes).",
            )
        attachment = chat_attachment_vault_store().ingest_file(
            source_path=path,
            name=str(entry["name"]),
            declared_type=str(entry["declaredType"]),
            chat_id=str(entry["chatId"]),
        )
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return {"ok": True, "attachment": attachment}


def abort_upload(upload_id: str) -> dict[str, Any]:
    try:
        entry = _take_chat_attachment_upload(upload_id)
    except HTTPException as exc:
        if exc.status_code == 404:
            return {"ok": True, "aborted": False}
        raise
    Path(str(entry["path"])).unlink(missing_ok=True)
    return {"ok": True, "aborted": True}


def read_attachment(payload_hash: str) -> dict[str, Any]:
    try:
        resolved = chat_attachment_vault_store().resolve(payload_hash)
    except ChatAttachmentVaultError as exc:
        raise HTTPException(status_code=exc.status_code, detail=f"{exc} (reason: {exc.reason})") from exc
    if resolved is None:
        raise HTTPException(status_code=404, detail="Chat attachment was not found in the local vault.")
    return {"ok": True, "attachment": resolved}


def inspect_chat_attachment_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    payload_hash = str(params.get("payloadHash") or params.get("payload_hash") or "").strip().lower()
    if not payload_hash:
        raise AgentGatewayError("payloadHash is required.", status_code=400)
    try:
        resolved = chat_attachment_vault_store().resolve_for_inspection(payload_hash)
    except ChatAttachmentVaultError as exc:
        raise AgentGatewayError(f"{exc} (reason: {exc.reason})", status_code=exc.status_code) from exc
    if resolved is None:
        raise AgentGatewayError("Chat attachment was not found in the local vault.", status_code=404)
    path = Path(str(resolved["path"]))
    result: dict[str, Any] = {
        "ok": True,
        "schema": CHAT_ATTACHMENT_INSPECTION_SCHEMA,
        "summary": f"Vault attachment {resolved['name']} is {resolved['kind']} ({resolved['size']} bytes).",
        "attachment": {key: resolved[key] for key in ("payloadHash", "name", "size", "type", "kind", "category", "extension")},
    }
    try:
        if resolved["category"] == "document":
            try:
                document = read_pdf_document(
                    resolved["documentBytes"], source=str(resolved["name"]), image_source_id=payload_hash, **pdf_options(params),
                )
            except ValueError as exc:
                raise AgentGatewayError(str(exc), status_code=400) from exc
            set_pdf_next_request(document, "vrcforge_inspect_chat_attachment", {**params, "payloadHash": payload_hash})
            return {**result, **document}
        if resolved["category"] == "image":
            result["image"] = inspect_image_bytes(path, str(resolved["kind"]), int(resolved["size"]))
            dimensions = result["image"]
            if dimensions.get("width") and dimensions.get("height"):
                result["summary"] += f" Dimensions: {dimensions['width']}x{dimensions['height']}."
            return result
        kind = str(resolved["kind"])
        entry_path = str(params.get("entryPath") or params.get("entry_path") or "").strip()
        max_entries = 2000
        if not entry_path:
            max_entries = max(1, min(int(params.get("maxEntries") or params.get("max_entries") or 2000), 10000))
        if kind == "unitypackage":
            result.update(inspect_vault_unitypackage(path, max_entries=max_entries, entry_path=entry_path))
        else:
            result["archiveGuard"] = guard_vault_archive(path, kind)
            if entry_path:
                result["entry"] = extract_archive_entry_text(path, kind, entry_path)
            else:
                result["listing"] = outfit_package_inspector_domain.inspect_outfit_package(str(path), max_entries=max_entries)
        result["entryCount"] = int(result["archiveGuard"].get("entryCount") or 0)
        result["totalUncompressedBytes"] = int(result["archiveGuard"].get("totalUncompressedBytes") or 0)
        if entry_path:
            result["summary"] = f"Read bounded text from archive entry {entry_path}."
            result["summaryText"] = str(result["entry"].get("text") or "")
        else:
            listing_summary = result["listing"].get("summary") if isinstance(result["listing"], dict) else {}
            if isinstance(listing_summary, dict):
                for key, value in listing_summary.items():
                    if key.lower().endswith("count") and isinstance(value, int):
                        result[key] = value
            result["summary"] = f"Guarded archive listing contains {result['entryCount']} entries."
            result["summaryText"] = _chat_attachment_listing_summary(result["listing"])
    except ChatAttachmentVaultError as exc:
        raise AgentGatewayError(f"{exc} (reason: {exc.reason})", status_code=exc.status_code) from exc
    return result


def _chat_attachment_listing_summary(listing: Any) -> str:
    if not isinstance(listing, dict):
        return ""
    names: list[str] = []
    for field in ("unityPackages", "prefabCandidates", "textures", "materials", "models"):
        values = listing.get(field)
        if not isinstance(values, list):
            continue
        for item in values:
            if isinstance(item, dict):
                name = str(item.get("path") or item.get("name") or "").strip()
                if name and name not in names:
                    names.append(name)
            if len(names) >= 24:
                break
        if len(names) >= 24:
            break
    return "Detected import candidates:\n" + "\n".join(f"- {name}" for name in names) if names else "No supported import candidates detected."
