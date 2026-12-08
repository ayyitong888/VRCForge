from __future__ import annotations

import asyncio
import threading
import time

from backend.host import composition
from backend.transport.http import external_agent
from dashboard_api_models import AgentToolRequest


def test_agent_tool_http_dispatch_overlaps_slow_callbacks(monkeypatch) -> None:
    entered = threading.Barrier(2)
    observed: list[str] = []

    monkeypatch.setattr(
        external_agent,
        "authenticate_agent_request",
        lambda *_args, **_kwargs: None,
    )

    def slow_call(name: str, params: dict, agent_name: str = "external-agent") -> dict:
        observed.append(f"start:{name}:{params['projectPath']}:{agent_name}")
        entered.wait(timeout=2)
        time.sleep(0.02)
        return {"ok": True, "projectPath": params["projectPath"]}

    monkeypatch.setattr(composition.AGENT_GATEWAY.tool_calls, "call_tool", slow_call)
    call_agent_tool = next(route.endpoint for route in composition.app.routes if route.name == "call_agent_tool")

    async def run() -> list[dict]:
        requests = [
            AgentToolRequest(
                agent_name="agent-a",
                params={"projectPath": "E:/unity/Projects/manuka FT2"},
            ),
            AgentToolRequest(
                agent_name="agent-b",
                params={
                    "projectPath": "D:/Codex/VRCForge/UnityProjects/VRCForge_SapphyHead_ManukaBody_Dogfood"
                },
            ),
        ]
        return await asyncio.gather(
            call_agent_tool("slow_test", object(), requests[0]),
            call_agent_tool("slow_test", object(), requests[1]),
        )

    result = asyncio.run(run())
    assert [item["projectPath"] for item in result] == [
        "E:/unity/Projects/manuka FT2",
        "D:/Codex/VRCForge/UnityProjects/VRCForge_SapphyHead_ManukaBody_Dogfood",
    ]
    assert len(observed) == 2
