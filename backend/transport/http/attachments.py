"""Local chat attachment HTTP endpoints."""
import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from backend.sessions import attachments
from chat_attachment_vault import ChatAttachmentVaultError
from dashboard_api_models import ChatAttachmentUploadBeginRequest, ChatAttachmentUploadFinishRequest
from runtime_error_schema import runtime_error_from_exception

router = APIRouter()


@router.post("/api/app/chat-attachments/uploads")
def app_begin_chat_attachment_upload(request: ChatAttachmentUploadBeginRequest) -> dict[str, Any]:
    return attachments.begin_upload(name=request.name, size=request.size, chat_id=request.chat_id, declared_type=request.declared_type)


@router.post("/api/app/chat-attachments/uploads/{upload_id}/chunks")
async def app_append_chat_attachment_upload(upload_id: str, request: Request, offset: int = 0) -> dict[str, Any]:
    chunk = await request.body()
    if not chunk:
        raise HTTPException(status_code=400, detail="Chat attachment upload chunk is empty.")
    if len(chunk) > attachments.CHAT_ATTACHMENT_UPLOAD_CHUNK_MAX_BYTES:
        raise HTTPException(status_code=413, detail="Chat attachment upload chunk exceeds the transport cap.")
    return await asyncio.to_thread(attachments.append_upload_chunk, upload_id, offset, chunk)


@router.post("/api/app/chat-attachments/uploads/finish")
def app_finish_chat_attachment_upload(request: ChatAttachmentUploadFinishRequest) -> Any:
    try:
        return attachments.finish_upload(request.upload_id)
    except ChatAttachmentVaultError as exc:
        return JSONResponse({"ok": False, "reason": exc.reason, "error": runtime_error_from_exception("attachment_upload_failed", exc)},
                            status_code=exc.status_code)


@router.post("/api/app/chat-attachments/uploads/abort")
def app_abort_chat_attachment_upload(request: ChatAttachmentUploadFinishRequest) -> dict[str, Any]:
    return attachments.abort_upload(request.upload_id)


@router.get("/api/app/chat-attachments/{payload_hash}")
def app_read_chat_attachment(payload_hash: str) -> dict[str, Any]:
    return attachments.read_attachment(payload_hash)
