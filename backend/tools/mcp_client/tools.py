"""Project an MCP session's tools into the built-in agent only."""
from __future__ import annotations

from dataclasses import dataclass, replace
from hashlib import blake2s
import re
import secrets
from typing import Any

from backend.tools.contracts import PlannerTool
from tool_effect import ToolEffect


@dataclass(frozen=True)
class RemoteTool:
    server: str
    original: str
    connection: str
    planner: PlannerTool
    content_read: bool = False
    use_permission_mode: bool = False

    @property
    def name(self) -> str:
        return self.planner.name

    def with_permissions(self, entry: dict) -> RemoteTool:
        if self.content_read:
            return self
        read_only = self.original in entry["readOnlyTools"]
        policy = entry["toolApprovals"].get(self.original, entry["approvalPolicy"])
        follow = not read_only and policy == "mode"
        effect = ToolEffect.READ if read_only else ToolEffect.WRITE
        if effect == self.planner.effect and follow == self.use_permission_mode:
            return self
        # Revoke already prepared calls only for tools whose effective permission changed.
        planner = replace(self.planner, effect=effect, write=not read_only,
                          category="mcp" if read_only else "supervised-write")
        return replace(self, planner=planner, use_permission_mode=follow, connection=secrets.token_hex(12))


def project_tools(server: str, connection: str, tools: list[dict[str, Any]], *,
                  content_read: bool = False) -> dict[str, RemoteTool]:
    result = {}
    # The extra separator keeps protocol reads distinct from an actual server
    # tool named, for example, read_resource. Never infer its effect by name.
    prefix = "mcp__data__" if content_read else "mcp__"
    for tool in tools:
        original = tool["name"]
        name = f"{prefix}{server}__{original}"
        # Providers restrict identifier length and alphabet. Never route by parsing
        # the flattened name: the exact, case-sensitive wire name is stored above.
        if (len(name) > 64 or not re.fullmatch(r"[a-zA-Z0-9_-]+", name)
                or "__" in server or "__" in original or server.endswith("_") or original.startswith("_")):
            label = re.sub(r"[^a-zA-Z0-9-]", "_", f"{server}_{original}")[:30 if content_read else 32]
            # The same selection must survive reconnects and list reordering.
            suffix = blake2s(f"{server}\0{original}".encode(), digest_size=10).hexdigest()
            name = f"{prefix}{label}___{suffix}"
        description = f"{server} / {original}. {tool.get('description') or ''}".strip()
        result[name] = RemoteTool(server, original, connection, PlannerTool(
            name=name, description=description, category="mcp" if content_read else "supervised-write",
            effect=ToolEffect.READ if content_read else ToolEffect.WRITE,
            block="mcp/servers", server_id=server, original_name=original, input_schema=tool["inputSchema"],
        ), content_read=content_read)
    if len(result) != len(tools):
        raise ValueError("Duplicate tool name.")
    return result
