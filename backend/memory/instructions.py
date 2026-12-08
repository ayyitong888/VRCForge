"""User-authored instructions and their bounded tool-parameter projection."""
from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from backend.tools.contracts import AgentTool

USER_CONSTRAINTS_INLINE_CHARACTER_LIMIT = 4000
USER_CONSTRAINTS_PREVIEW_CHARACTER_LIMIT = 240


@dataclass
class UserConstraintsSnapshot:
    path: Path
    content: str = ""
    status: str = "ok"
    message: str = "No user constraints configured."
    error: str = ""


class UserInstructions:
    def __init__(self, path: Callable[[], Path]) -> None:
        self._path = path

    @property
    def path(self) -> Path:
        return self._path()

    def read(self) -> UserConstraintsSnapshot:
        path = self.path
        try:
            if not path.exists():
                return UserConstraintsSnapshot(
                    path=path,
                    content="",
                    status="ok",
                    message="User AGENTS.md is not configured.",
                )
            content = path.read_bytes().decode("utf-8")
        except (OSError, UnicodeError) as exc:
            return UserConstraintsSnapshot(
                path=path,
                content="",
                status="warning",
                message="User AGENTS.md could not be read.",
                error=str(exc),
            )
        return UserConstraintsSnapshot(
            path=path,
            content=content,
            status="ok",
            message="User constraints are active." if content.lstrip("\ufeff").strip() else "User AGENTS.md is empty.",
        )

    def read_content(self) -> str:
        return self.read().content

    def read_notes(self) -> dict[str, Any]:
        path = self.path
        content = path.read_text(encoding="utf-8") if path.exists() else ""
        return {"ok": True, "path": str(path), "exists": path.exists(), "content": content}

    def write_notes(self, content: str) -> dict[str, Any]:
        path = self.path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return {"ok": True, "path": str(path), "bytes": len(content.encode("utf-8"))}


def serialize_user_constraints(
    snapshot: UserConstraintsSnapshot,
    include_error: bool = False,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "status": snapshot.status,
        "path": str(snapshot.path),
        "enabled": bool(snapshot.content),
        "message": snapshot.message,
        "characterCount": len(snapshot.content),
    }
    if include_error and snapshot.error:
        payload["error"] = snapshot.error
    return payload


def inject_user_constraints(
    params: dict[str, Any],
    tool: AgentTool,
    snapshot: UserConstraintsSnapshot,
) -> dict[str, Any]:
    if not snapshot.content:
        return dict(params)
    if tool.category not in {"read/debug", "plan/preview", "supervised-write", "advanced"}:
        return dict(params)
    return with_user_constraints(params, snapshot)


def with_user_constraints(
    params: dict[str, Any],
    snapshot: UserConstraintsSnapshot,
    *,
    include_content: bool | None = None,
    append_instruction: bool = True,
) -> dict[str, Any]:
    enriched = dict(params)
    if include_content is None:
        include_content = len(snapshot.content) <= USER_CONSTRAINTS_INLINE_CHARACTER_LIMIT
    enriched["_vrcforge_user_constraints"] = user_constraints_payload(
        snapshot,
        include_content=include_content,
    )
    if include_content:
        enriched.setdefault("user_constraints", snapshot.content)
        enriched.setdefault("userConstraints", snapshot.content)
    instruction = enriched.get("instruction")
    if not append_instruction:
        return enriched
    constraints_block = user_constraints_instruction_block(
        snapshot,
        include_content=include_content,
        content_hash=str(enriched["_vrcforge_user_constraints"].get("contentHash") or ""),
    )
    if isinstance(instruction, str) and instruction.strip():
        if constraints_block.strip() not in instruction:
            enriched["instruction"] = instruction.rstrip() + constraints_block
    elif "instruction" in enriched or any(
        key in enriched for key in ("avatar", "avatar_path", "avatarPath", "inventory", "changes", "adjustments")
    ):
        enriched["instruction"] = "Follow the user constraints below." + constraints_block
    return enriched


def user_constraints_payload(
    snapshot: UserConstraintsSnapshot,
    *,
    include_content: bool,
) -> dict[str, Any]:
    content_hash = hashlib.sha256(snapshot.content.encode("utf-8")).hexdigest() if snapshot.content else ""
    preview = snapshot.content[:USER_CONSTRAINTS_PREVIEW_CHARACTER_LIMIT]
    payload: dict[str, Any] = {
        "source": "user_agents_md",
        "path": str(snapshot.path),
        "contentHash": content_hash,
        "contentLength": len(snapshot.content),
        "contentPreview": preview,
        "contentInline": bool(include_content),
    }
    if include_content:
        payload["content"] = snapshot.content
    else:
        payload["contentRedacted"] = True
    return payload


def user_constraints_instruction_block(
    snapshot: UserConstraintsSnapshot,
    *,
    include_content: bool,
    content_hash: str,
) -> str:
    if include_content:
        return (
            "\n\nUser constraints from %LOCALAPPDATA%\\VRCForge\\agentic-app\\AGENTS.md:\n"
            f"{snapshot.content}"
        )
    return (
        "\n\nUser constraints are active in %LOCALAPPDATA%\\VRCForge\\agentic-app\\AGENTS.md "
        f"(sha256={content_hash}, characters={len(snapshot.content)}). "
        "The full text is kept out of tool parameters to avoid oversized Unity/MCP command lines."
    )
