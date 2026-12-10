"""Return the observed command or path alongside the Shell policy decision."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from backend.diagnostics.tool_receipt import diagnostic_receipt


def receipt_text(value: str | dict) -> str:
    """Expose the same head and tail to legacy string consumers."""
    return value if isinstance(value, str) else value["head"] + "\n…\n" + value["tail"]


@dataclass
class ShellDenial:
    rule: str
    reason: str
    instruction: str
    facts: dict[str, Any] = field(default_factory=dict)

    def receipt(self, command: str, cwd: Path) -> dict[str, Any]:
        return diagnostic_receipt(
            facts={"command": command, "cwd": str(cwd), "executionStarted": False, **self.facts},
            decision={"status": "rejected", "rule": self.rule, "reason": self.reason, "next": self.instruction},
        )


def parser_failure(exc: Exception, cwd: Path) -> ShellDenial:
    exception = {"type": type(exc).__name__, "message": str(exc)}
    for key in ("errno", "winerror"):
        if getattr(exc, key, None) is not None:
            exception[key] = getattr(exc, key)
    if isinstance(exc, subprocess.SubprocessError):
        for key in ("returncode", "stdout", "stderr"):
            value = getattr(exc, key, None)
            if value is not None:
                exception[key] = value.decode(errors="replace") if isinstance(value, bytes) else value
    is_directory = cwd.is_dir()
    return ShellDenial(
        "shell_syntax_inspection_failed" if is_directory else "shell_working_directory_unavailable",
        f"PowerShell syntax inspection failed: {exc}",
        "Restore the local PowerShell parser and retry the same scoped request." if is_directory else
        "Choose an existing accessible working directory and use literal write paths within the approved scope.",
        {"cwdIsDirectory": is_directory, "exception": exception},
    )


def requested_policy_denial(params: dict[str, Any]) -> ShellDenial | None:
    host = str(params.get("host") or "").strip().lower()
    if host and host not in {"local", "host"}:
        return ShellDenial("shell_local_host_only", "This VRCForge Shell supports only the local host.",
                           "Use the local host.", {"host": params["host"]})
    if str(params.get("node") or "").strip():
        return ShellDenial("shell_remote_node_unsupported", "Remote Shell nodes are not supported.",
                           "Remove the remote node and use a local operation.", {"node": params["node"]})
    if params.get("elevated") not in (None, False, 0, "", "false", "False"):
        return ShellDenial("shell_elevation_unsupported", "Per-command elevation is not supported.",
                           "Use an operation available to the existing account.", {"elevated": params["elevated"]})
    security = str(params.get("security") or "").strip().lower()
    if security:
        reason = ("Shell execution was denied by the requested security policy." if security == "deny" else
                  "Shell security is selected in VRCForge permission settings, not per command.")
        return ShellDenial("shell_security_policy", reason, "Use the configured permissions for the requested operation.",
                           {"security": params["security"]})
    if str(params.get("ask") or "").strip().lower():
        return ShellDenial("shell_approval_policy", "Shell approval behavior is selected in VRCForge permission settings, not per command.",
                           "Use the configured approval settings.", {"ask": params["ask"]})
    return None
