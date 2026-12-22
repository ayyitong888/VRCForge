"""User-controlled MCP launch targets. Imported definitions never grant execution."""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

DEFAULT_STARTUP_SECONDS = 30
DEFAULT_CALL_SECONDS = 300


def server_name(value: object) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 64 or value != value.strip() or not value.isprintable():
        raise ValueError("Use a server name of 1–64 printable characters without surrounding whitespace.")
    return value


def _strings(value: object) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) or "\0" in item for item in value):
        raise ValueError("Expected a list of strings.")
    return value


def _mapping(value: object, *, http: bool) -> dict[str, str]:
    if not isinstance(value, dict):
        raise ValueError("Headers and environment variables must be string maps.")
    for key, item in value.items():
        if (not isinstance(key, str) or not key.strip() or not isinstance(item, str)
                or any(char in key + item for char in ("\0", "\r", "\n") if http or char == "\0")
                or ("=" in key and not http)):
            raise ValueError("Invalid header or environment variable.")
    return value


def _permissions(raw: dict, available: set[str] | None = None) -> dict:
    read_only = _strings(raw.get("readOnlyTools", []))
    policy = raw.get("approvalPolicy", "ask")
    overrides = raw.get("toolApprovals", {})
    if (policy not in ("ask", "mode") or not isinstance(overrides, dict)
            or any(value not in ("ask", "mode") for value in overrides.values())):
        raise ValueError("Choose whether to ask each time or use the current permission mode.")
    # Keep explicit prompts for tools temporarily absent from tools/list.
    # Only grants need a live tool to select.
    grants = set(read_only) | {name for name, value in overrides.items() if value == "mode"}
    if available is not None and grants - available:
        raise ValueError("Select tools from the connected server.")
    return {"readOnlyTools": read_only, "approvalPolicy": policy,
            "toolApprovals": {name: value for name, value in overrides.items() if name not in read_only}}


def definition(raw: object, previous: dict | None = None) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("Expected an MCP server object.")
    kind = raw.get("type", "http" if "url" in raw else "stdio")
    if kind == "stdio":
        command = raw.get("command")
        if not isinstance(command, str) or not command.strip() or "\0" in command or "url" in raw:
            raise ValueError("A local server requires a command and no URL.")
        target = {"type": kind, "command": command, "args": _strings(raw.get("args", []))}
        field = "env"
    elif kind in ("http", "streamable-http"):
        url = raw.get("url")
        if not isinstance(url, str) or "command" in raw:
            raise ValueError("An HTTP server requires a URL and no command.")
        try:
            parts = urlsplit(url)
            _ = parts.port
        except ValueError:
            raise ValueError("Invalid MCP endpoint URL.") from None
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None or parts.fragment:
            raise ValueError("Use an HTTP(S) URL without embedded credentials or a fragment.")
        target = {"type": "http", "url": url}
        field = "headers"
    else:
        raise ValueError("Use stdio or Streamable HTTP.")
    previous = previous or {}
    same_target = all(previous.get(key) == value for key, value in target.items())
    if not same_target and previous.get(field) and field not in raw:
        raise ValueError("Supply credentials for the new target or clear the existing ones explicitly.")
    target[field] = _mapping(raw.get(field, previous.get(field, {})), http=field == "headers")
    for key, default in (("startupTimeoutSeconds", DEFAULT_STARTUP_SECONDS), ("callTimeoutSeconds", DEFAULT_CALL_SECONDS)):
        value = raw.get(key, previous.get(key, default))
        if value is None:
            value = default
        if type(value) not in (int, float) or not 0 < value < math.inf:
            raise ValueError(f"{key} must be a positive number of seconds.")
        target[key] = value
    target["enabled"] = same_target and previous["enabled"]
    # Imported definitions are never an authorization. Replacing the process
    # environment or credentials can also change who receives a call.
    target.update(_permissions(previous if same_target and target[field] == previous.get(field) else {}))
    return target


@dataclass(frozen=True)
class InvalidServer:
    raw: object
    error: str
    invalid_name: bool = False


def read_servers(path: Path) -> dict[str, dict | InvalidServer]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError("Invalid MCP server configuration.")
    servers: dict[str, dict | InvalidServer] = {}
    for name, raw in data.items():
        try:
            server_name(name)
        except ValueError as exc:
            servers[name] = InvalidServer(raw, str(exc), invalid_name=True)
            continue
        try:
            entry = definition(raw)
            entry["enabled"] = raw.get("enabled") is True
            entry.update(_permissions(raw))
            servers[name] = entry
        except ValueError as exc:
            servers[name] = InvalidServer(raw, str(exc))
    return servers


def apply_change(current: dict[str, dict | InvalidServer], request: dict, available: set[str]) -> dict[str, dict | InvalidServer]:
    servers = current.copy()
    action = request.get("action")
    if action == "import":
        items = request.get("mcpServers")
        if not isinstance(items, dict) or not items:
            raise ValueError("Expected a non-empty mcpServers object.")
        if servers.keys() & items.keys():
            raise ValueError("A server with that name already exists.")
        servers.update({server_name(k): definition(v) for k, v in items.items()})
        return servers

    name = request.get("name")
    old = current.get(name) if isinstance(name, str) else None
    if isinstance(old, InvalidServer):
        if action == "remove":
            del servers[name]
            return servers
        if action != "save":
            raise ValueError("Replace or remove this invalid MCP server configuration.")
        old = None
    name = server_name(name)
    if action == "save":
        servers[name] = definition(request.get("config"), old)
        if "readOnlyTools" in request["config"] and old and servers[name]["enabled"]:
            allowed = available | set(old["readOnlyTools"]) | old["toolApprovals"].keys()
            servers[name].update(_permissions(
                {**servers[name], "readOnlyTools": request["config"]["readOnlyTools"]}, allowed,
            ))
    elif not old:
        raise ValueError("Unknown MCP server.")
    elif action == "remove":
        del servers[name]
    elif action in ("login", "logout"):
        if old["type"] != "http":
            raise ValueError("OAuth requires an HTTP MCP server.")
        if action == "login":
            if not old["enabled"]:
                raise ValueError("Enable the HTTP server before signing in.")
            if has_authorization(old):
                raise ValueError("Remove the Authorization header before using browser sign-in.")
        else:
            servers[name] = {**old, "enabled": False}
    elif action in ("enable", "disable", "retry"):
        if action == "retry" and not old["enabled"]:
            raise ValueError("Enable this server before reconnecting.")
        servers[name] = {**old, "enabled": action != "disable"}
    elif action == "trust":
        servers[name] = {**old, **_permissions({**old, **request}, available)}
    else:
        raise ValueError("Unknown MCP client action.")
    return servers


def has_authorization(entry: dict) -> bool:
    return any(key.strip().lower() == "authorization" for key in entry.get("headers", {}))
