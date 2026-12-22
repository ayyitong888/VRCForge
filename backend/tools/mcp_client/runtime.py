"""Resolve private agent actions without adding remote tools to the gateway."""
from __future__ import annotations

from functools import partial

from backend.tools.contracts import AgentGatewayError, AgentTool, AgentWriteHandler
from backend.tools.mcp_client.manager import McpClients
from backend.tools.mcp_client.tools import RemoteTool


class McpAgentTools:
    def __init__(self, clients: McpClients, builtins, current_turn, cancelled):
        self.clients = clients
        self._builtins = builtins
        self._current_turn = current_turn
        self._cancelled = cancelled

    def find(self, name: str) -> AgentTool | None:
        tool = self.clients.lookup(name)
        if not tool:
            return self._builtins(name)
        return AgentTool(name, tool.planner.description, "mcp", partial(self._read, tool),
                         effect=tool.planner.effect)

    def _invoke(self, tool: RemoteTool, arguments: dict, context: dict) -> dict:
        stop = partial(self._cancelled, session_id=context.get("sessionId", ""),
                       turn_id=context.get("turnId", ""), client_turn_id=context.get("clientTurnId", ""))
        return self.clients.call(tool, arguments, stop)

    def _read(self, tool: RemoteTool, arguments: dict) -> dict:
        if tool.planner.write:
            raise AgentGatewayError("An untrusted MCP action requires explicit approval.", status_code=403)
        return self._invoke(tool, arguments, self._current_turn())

    def prepare_write(self, name: str, arguments: dict) -> dict:
        tool = self.clients.lookup(name)
        if not tool or not tool.planner.write:
            raise AgentGatewayError("The MCP write is no longer available.", status_code=409,
                                    tool_routing_started=False, mutation_started=False, committed=False)
        # Bind the approval to the live connection, keeping third-party arguments
        # separate from trusted project, checkpoint and task metadata.
        return {"server": tool.server, "tool": tool.original, "connectionId": tool.connection,
                "arguments": arguments}

    def write_handler(self, name: str, context: dict | None = None) -> AgentWriteHandler:
        def execute(envelope: dict) -> dict:
            tool = self.clients.lookup(name)
            if (not tool or not tool.planner.write or tool.connection != envelope.get("connectionId")
                    or tool.server != envelope.get("server") or tool.original != envelope.get("tool")):
                raise AgentGatewayError("MCP server or tool permissions changed after the request.",
                                        status_code=409, operation_kind="write", tool_routing_started=False,
                                        mutation_started=False, committed=False, commit_state="not_started")
            return self._invoke(tool, envelope["arguments"], context or {})

        # An untrusted server cannot declare its own effects. Existing approval
        # policy requires an explicit decision for undeclared effects in all modes.
        return AgentWriteHandler(name, "Run the approved MCP tool on the selected server.", "high",
                                 execute, pre_write_checkpoint_required=False, effect_declared=False)
