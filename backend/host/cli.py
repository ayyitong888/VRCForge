"""Command-line dispatch for the dashboard executable and source entry point."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import sys
from pathlib import Path
from typing import Any, Callable

from fastapi import FastAPI

import vrcforge_runtime_paths as runtime_paths
from backend.host import server
from backend_owner_lease import BackendOwnerLease
from diagnostic_logging import DiagnosticLogManager, install_standard_stream_capture


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    raw_args = list(sys.argv[1:] if argv is None else argv)
    if "--cli" in raw_args:
        cli_index = raw_args.index("--cli")
        return argparse.Namespace(
            host="127.0.0.1",
            port=8757,
            agent_mcp_stdio=False,
            preflight=False,
            json=False,
            cli=True,
            no_start=False,
            start_runtime=False,
            cleanup_user_data=False,
            cleanup_user_data_root="",
            shell_pty_worker=False,
            protocol_profile="auto",
            exposure_layer="planning",
            cli_args=raw_args[cli_index + 1 :],
        )
    parser = argparse.ArgumentParser(description="Launch the VRChat Blendshape control dashboard.")
    parser.add_argument("--host", default="127.0.0.1", help="Dashboard bind host.")
    parser.add_argument("--port", default=8757, type=int, help="Dashboard bind port.")
    parser.add_argument("--agent-mcp-stdio", action="store_true", help="Run the external-agent stdio MCP bridge instead of the HTTP backend.")
    parser.add_argument("--config", default=os.environ.get("VRCFORGE_AGENT_GATEWAY_CONFIG", ""),
                        help="With --agent-mcp-stdio, read Gateway identity from this config file.")
    parser.add_argument("--start-runtime", action="store_true", help="With --agent-mcp-stdio, launch VRCForge Desktop when the runtime is offline.")
    parser.add_argument("--no-start", action="store_true", help="Compatibility flag; stdio runtime auto-launch is disabled by default.")
    parser.add_argument("--preflight", action="store_true", help="With --agent-mcp-stdio, print a bridge preflight report and exit.")
    parser.add_argument("--json", action="store_true", help="Compatibility flag for preflight JSON output.")
    parser.add_argument(
        "--protocol-profile",
        choices=("auto", "vrcforge-2026", "mcp-1x"),
        default=os.environ.get("VRCFORGE_MCP_PROTOCOL_PROFILE", "auto"),
        help="Negotiated MCP profile for --agent-mcp-stdio; VRCForge 2026 is preferred.",
    )
    parser.add_argument(
        "--exposure-layer",
        choices=("planning", "execution"),
        default=os.environ.get("VRCFORGE_MCP_EXPOSURE_LAYER") or None,
        help=(
            "With --agent-mcp-stdio, pin the tool catalogue for this stdio client. "
            "When omitted, the execution catalogue is used and writes follow the App's approval mode."
        ),
    )
    parser.add_argument("--cli", action="store_true", help="Run the VRCForge CLI against the local desktop runtime.")
    parser.add_argument("--cleanup-user-data", action="store_true", help="Installer helper: remove VRCForge user data and known project chat transcripts.")
    parser.add_argument("--cleanup-user-data-root", default="", help="Installer helper override for the VRCForge user data root.")
    parser.add_argument("--shell-pty-worker", action="store_true", help=argparse.SUPPRESS)
    return parser.parse_args(raw_args)


def cleanup_user_data_root(user_data_root: Path) -> dict[str, Any]:
    root = user_data_root.expanduser().resolve()
    if root.name.casefold() != "agentic-app" or root.parent.name.casefold() != "vrcforge":
        raise RuntimeError("Refusing to clean a path outside the VRCForge agentic-app data directory.")
    projects: set[Path] = set()

    def add_project(value: Any) -> None:
        text = str(value or "").strip()
        if not text:
            return
        try:
            path = Path(text).expanduser()
            if path.is_absolute():
                projects.add(path.resolve())
        except OSError:
            return

    def read_json(path: Path) -> Any:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - uninstall cleanup is best-effort.
            return None

    index_payload = read_json(root / "chat-projects.json")
    if isinstance(index_payload, dict):
        for item in index_payload.get("projectPaths") or []:
            add_project(item)

    custom_payload = read_json(root / "custom-projects.json")
    if isinstance(custom_payload, dict):
        for item in list(custom_payload.get("customPaths") or []) + list(custom_payload.get("hiddenPaths") or []):
            add_project(item)

    legacy_payload = read_json(root / "chat-transcripts.json")
    if isinstance(legacy_payload, dict):
        for chat in legacy_payload.get("chats") or []:
            if isinstance(chat, dict):
                add_project(chat.get("projectPath"))

    removed_project_transcripts: list[str] = []
    for project in sorted(projects, key=lambda path: str(path).casefold()):
        transcript = project / ".vrcforge" / "chat-transcripts.json"
        try:
            if transcript.exists():
                transcript.unlink()
                removed_project_transcripts.append(str(transcript))
            metadata_dir = transcript.parent
            if metadata_dir.exists() and not any(metadata_dir.iterdir()):
                metadata_dir.rmdir()
        except OSError:
            continue

    root_removed = False
    try:
        if root.exists():
            shutil.rmtree(root)
            root_removed = True
    except OSError:
        root_removed = False

    return {
        "ok": True,
        "schema": "vrcforge.installer_cleanup.v1",
        "userDataRoot": str(root),
        "rootRemoved": root_removed,
        "projectTranscriptCount": len(removed_project_transcripts),
    }


def backend_bind_target_occupied(host: str, port: int) -> bool:
    """Fail closed when the requested HTTP bind target cannot be reserved."""

    try:
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE)
    except OSError:
        return True
    if not addresses:
        return True
    seen: set[tuple[int, tuple[Any, ...]]] = set()
    for family, socket_type, protocol, _canonical_name, address in addresses:
        key = (family, tuple(address))
        if key in seen:
            continue
        seen.add(key)
        probe: socket.socket | None = None
        try:
            probe = socket.socket(family, socket_type, protocol)
            if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            probe.bind(address)
        except OSError:
            return True
        finally:
            if probe is not None:
                probe.close()
    return False


def main(
    app: FastAPI,
    *,
    owner_lease: BackendOwnerLease,
    reconcile_scan_mutations: Callable[[], Any],
    log_manager: DiagnosticLogManager,
) -> int:
    args = parse_args()
    if args.shell_pty_worker:
        from backend.desktop.agent_shell_pty_worker import run_worker

        return run_worker()
    if args.cli:
        from tools.vrcforge_cli import main as cli_main

        return cli_main(args.cli_args)
    if args.cleanup_user_data:
        root = Path(args.cleanup_user_data_root).expanduser() if str(args.cleanup_user_data_root or "").strip() else runtime_paths.USER_DATA_DIR
        print(json.dumps(cleanup_user_data_root(root), ensure_ascii=False, sort_keys=True))
        return 0
    if args.agent_mcp_stdio:
        from tools.vrcforge_agent_mcp_stdio import VRCForgeBridge, configure_utf8_stdio, run_stdio_server

        configure_utf8_stdio()

        no_start_env = str(os.environ.get("VRCFORGE_AGENT_NO_START") or "").strip().lower()
        start_runtime_env = str(os.environ.get("VRCFORGE_AGENT_START_RUNTIME") or "").strip().lower()
        no_start = bool(args.no_start or no_start_env in {"1", "true", "yes", "on"})
        start_runtime = bool(args.start_runtime or start_runtime_env in {"1", "true", "yes", "on"}) and not no_start

        bridge = VRCForgeBridge(
            base_url=os.environ.get("VRCFORGE_AGENT_BASE_URL", "http://127.0.0.1:8757").rstrip("/"),
            config_path=Path(args.config).expanduser().resolve() if args.config else None,
            timeout_seconds=float(os.environ.get("VRCFORGE_AGENT_TIMEOUT", "30")),
            start_runtime=start_runtime,
        )
        if args.preflight:
            print(json.dumps(bridge.preflight(args.exposure_layer), ensure_ascii=False, indent=2, sort_keys=True))
            return 0
        run_stdio_server(
            bridge,
            protocol_profile=args.protocol_profile,
            exposure_layer=bridge.resolve_exposure_layer(args.exposure_layer),
        )
        return 0
    if backend_bind_target_occupied(args.host, args.port):
        print(
            f"VRCForge backend refused to start because {args.host}:{args.port} is already occupied.",
            file=sys.stderr,
        )
        return 1
    if not owner_lease.acquire():
        print(
            f"VRCForge backend refused to start because another runtime owns {owner_lease.path}.",
            file=sys.stderr,
        )
        return 1
    try:
        reconcile_scan_mutations()
    except Exception:
        owner_lease.release()
        print(
            "VRCForge backend refused to start because stale scan reconciliation failed.",
            file=sys.stderr,
        )
        return 1
    if getattr(sys, "frozen", False):
        install_standard_stream_capture(log_manager)
    server.run_owned_uvicorn_server(app, args.host, args.port)
    return 0
