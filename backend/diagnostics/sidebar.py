"""Read back the desktop Unity row for one embedded Doctor call."""
from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future, TimeoutError
from threading import Lock
from time import monotonic
from typing import Any
from uuid import uuid4


def unity_readiness(health: dict[str, Any]) -> dict[str, Any] | None:
    """Project the Doctor sample without forwarding the bridge or other health details."""
    components = health.get("components", {})
    names = ("selectedUnityProject", "mcpPackageConfigured", "unityMcpBridgeReachable",
             "unityMcpInstance", "vrcForgeUnityTools")
    if not all(name in components for name in names):
        return None
    display = {name: {key: components[name][key] for key in ("status", "message")} for name in names}
    detail = components["vrcForgeUnityTools"].get("detail") or {}
    display["vrcForgeUnityTools"]["detail"] = {
        key: detail[key] for key in ("readiness", "vrcForgeToolsCount") if key in detail
    }
    return {"components": display}


class DoctorSidebar:
    def __init__(self, send: Callable[[str, dict[str, Any]], bool],
                 current_turn: Callable[[], dict[str, str]], cancelled: Callable[..., bool]) -> None:
        self.send = send
        self.current_turn = current_turn
        self.cancelled = cancelled
        self._lock = Lock()
        self._pending: dict[str, tuple[str, Future]] = {}

    def observe(self, snapshot: dict[str, Any]) -> dict[str, Any] | None:
        # Only a live embedded turn has a desktop to query. External tools do not.
        context = self.current_turn()
        if not context.get("turnId"):
            return None
        components = snapshot["components"]
        instance = components["unityMcpInstance"]
        result = {
            "doctorStatus": instance["status"], "doctorMessage": instance["message"],
            "bridgeStatus": components["unityMcpBridgeReachable"]["status"],
            "toolsStatus": components["vrcForgeUnityTools"]["status"], "panel": "unconfirmed",
        }
        request_id = uuid4().hex
        reply = Future()
        with self._lock:
            self._pending[request_id] = (snapshot["projectPath"], reply)
        try:
            if not self.send("doctorUnityReadiness", {"requestId": request_id, **snapshot}):
                return {**result, "reason": "desktop_unavailable"}
            deadline = monotonic() + 2
            while monotonic() < deadline:
                if self.cancelled(session_id=context["sessionId"], turn_id=context["turnId"],
                                  client_turn_id=context.get("clientTurnId", "")):
                    return {**result, "reason": "cancelled"}
                try:
                    result.update(reply.result(timeout=0.05))
                except TimeoutError:
                    continue
                if result["panel"] == "visible":
                    result["instanceMatchesDoctor"] = result["currentStatus"] == result["doctorStatus"]
                return result
            return {**result, "reason": "timeout"}
        finally:
            with self._lock:
                self._pending.pop(request_id, None)

    def acknowledge(self, body: dict[str, str]) -> bool:
        panel = body["panel"]
        receipt = {"panel": panel}
        if panel in {"visible", "collapsed"}:
            receipt.update({key: body[key] for key in ("previousNotice", "currentNotice") if key in body})
        if panel == "visible":
            if "currentStatus" not in body:
                return False
            receipt.update({key: body[key] for key in ("previousStatus", "currentStatus") if key in body})
        with self._lock:
            pending = self._pending.get(body["requestId"])
            if not pending or pending[0] != body["projectPath"] or pending[1].done():
                return False
            pending[1].set_result(receipt)
            return True
