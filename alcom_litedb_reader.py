from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any


def read_alcom_litedb_projects(
    database_path: Path,
    *,
    helper_path: Path,
    timeout_seconds: float = 3.0,
) -> dict[str, Any]:
    """Read one ALCOM LiteDB through the bundled read-only helper."""
    return _run_helper(database_path, helper_path, [], timeout_seconds)


def add_alcom_litedb_project_to_copy(
    database_path: Path, project: Path, version: str, *, helper_path: Path,
) -> dict[str, Any]:
    manifest = project / "Packages" / "vpm-manifest.json"
    packages = json.loads(manifest.read_text(encoding="utf-8-sig")) if manifest.is_file() else {}
    if not isinstance(packages, dict) or not all(isinstance(packages.get(key, {}), dict) for key in ("locked", "dependencies")):
        raise ValueError("Invalid VPM project manifest.")
    names = packages.get("locked", {}).keys() | packages.get("dependencies", {}).keys()
    # VPM project type values stored in the shared projects collection.
    kind = 8 if "com.vrchat.avatars" in names else 7 if "com.vrchat.worlds" in names else 9 if names else 0
    return _run_helper(database_path, helper_path, ["--add-project", str(project), version, str(kind)], 10.0)


def remove_alcom_litedb_projects_from_copy(
    database_path: Path,
    paths: list[str],
    *,
    helper_path: Path,
    timeout_seconds: float = 10.0,
) -> dict[str, Any]:
    """Delete precisely the supplied stored row paths from a disposable copy."""
    if not paths:
        raise ValueError("Exact stored project paths are required.")
    return _run_helper(database_path, helper_path, ["--remove-exact", *paths], timeout_seconds)


def _run_helper(
    database_path: Path,
    helper_path: Path,
    arguments: list[str],
    timeout_seconds: float,
) -> dict[str, Any]:
    database = Path(database_path)
    helper = Path(helper_path)
    if not database.is_absolute() or not helper.is_absolute():
        return {"status": "error", "projects": [], "error": "absolute_paths_required"}
    try:
        completed = subprocess.run(
            [str(helper), str(database), *arguments],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        return {"status": "error", "projects": [], "error": "reader_timeout"}
    except OSError as exc:
        return {"status": "error", "projects": [], "error": f"reader_unavailable:{exc}"}
    if completed.returncode != 0:
        return {
            "status": "error",
            "projects": [],
            "error": (completed.stderr or "reader_failed").strip()[:512],
        }
    projects: list[str] = []
    try:
        for line in completed.stdout.splitlines():
            value = json.loads(line)
            if not isinstance(value, str) or not value.strip():
                raise ValueError("Expected a non-empty project path string")
            projects.append(value)
    except (TypeError, ValueError) as exc:
        return {"status": "error", "projects": [], "error": f"invalid_reader_output:{exc}"}
    return {"status": "ready" if projects else "empty", "projects": projects, "error": ""}
