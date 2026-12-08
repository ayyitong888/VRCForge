"""Own the Uvicorn listener used by the desktop runtime."""
from __future__ import annotations

import socket
from threading import Lock

import uvicorn
from fastapi import FastAPI


UVICORN_SERVER_LOCK = Lock()
CURRENT_UVICORN_SERVER: uvicorn.Server | None = None


def current_owned_uvicorn_server() -> uvicorn.Server | None:
    with UVICORN_SERVER_LOCK:
        return CURRENT_UVICORN_SERVER


def register_owned_uvicorn_server(server: uvicorn.Server) -> None:
    global CURRENT_UVICORN_SERVER
    with UVICORN_SERVER_LOCK:
        if CURRENT_UVICORN_SERVER is not None:
            raise RuntimeError("A VRCForge uvicorn server is already registered.")
        CURRENT_UVICORN_SERVER = server


def clear_owned_uvicorn_server(server: uvicorn.Server) -> None:
    global CURRENT_UVICORN_SERVER
    with UVICORN_SERVER_LOCK:
        if CURRENT_UVICORN_SERVER is server:
            CURRENT_UVICORN_SERVER = None


def signal_owned_uvicorn_server_exit(server: uvicorn.Server) -> bool:
    with UVICORN_SERVER_LOCK:
        if CURRENT_UVICORN_SERVER is not server:
            return False
        server.should_exit = True
        return True


def run_owned_uvicorn_server(
    app: FastAPI,
    host: str,
    port: int,
    *,
    sockets: list[socket.socket] | None = None,
) -> None:
    config = uvicorn.Config(app=app, host=host, port=port, log_level="info", access_log=False)
    server = uvicorn.Server(config)
    register_owned_uvicorn_server(server)
    try:
        if sockets is None:
            server.run()
        else:
            server.run(sockets=sockets)
    finally:
        clear_owned_uvicorn_server(server)
