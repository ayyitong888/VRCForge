"""Create the dashboard application with its static mounts and desktop CORS policy."""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from dashboard_foundation import read_vrcforge_version


def create_app(dashboard_dir: Path, dashboard_artifacts: Path, runtime_artifacts: Path) -> FastAPI:
    app = FastAPI(title="VRCForge Dashboard", version=read_vrcforge_version())
    # The Tauri desktop webview runs on a different origin (tauri://localhost /
    # http://tauri.localhost in production, http://127.0.0.1:1420 in dev), so
    # without CORS headers every fetch() to this loopback server is blocked by
    # the webview and the app shows "核心未连接" with zero skills/projects.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "tauri://localhost",
            "http://tauri.localhost",
            "https://tauri.localhost",
            "http://127.0.0.1:1420",
            "http://localhost:1420",
        ],
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.mount("/dashboard", StaticFiles(directory=str(dashboard_dir), html=True), name="dashboard")
    app.mount("/artifacts", StaticFiles(directory=str(dashboard_artifacts)), name="artifacts")
    app.mount("/runtime-artifacts", StaticFiles(directory=str(runtime_artifacts)), name="runtime_artifacts")
    return app
