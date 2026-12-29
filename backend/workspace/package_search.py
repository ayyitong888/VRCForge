"""Read cached VPM listings with the same vrc-get selected for installation."""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

from bounded_process import run_bounded_process
from credential_redaction import redact_credential_text
from package_install_workflow_service import VPM_PACKAGE_ID_RE, run_vpm_process


# Without a display name vrc-get prints the ID on the version line instead.
_HEADING = re.compile(r"(?:\A|(?<=\n\n))(.+) version (\S+)(?:\n\(([^()\n]+)\))?$", re.MULTILINE)


def _packages(stdout: str) -> list[dict[str, str]]:
    text = stdout.replace("\r\n", "\n").strip()
    if text == "No matching package found!":
        return []
    headings = list(_HEADING.finditer(text))
    if not headings or headings[0].start():
        raise ValueError("Unrecognized vrc-get search output.")
    packages = []
    for index, heading in enumerate(headings):
        name, version, parenthesized_id = heading.groups()
        package_id = parenthesized_id or name
        if not VPM_PACKAGE_ID_RE.fullmatch(package_id.lower()):
            raise ValueError("Unrecognized package ID in vrc-get search output.")
        end = headings[index + 1].start() if index + 1 < len(headings) else len(text)
        packages.append({
            "packageId": package_id, "displayName": name if parenthesized_id else "", "version": version,
            "description": text[heading.end():end].strip(),
        })
    return packages


def search_packages(
    params: dict[str, Any], *, managers: list[dict[str, Any]], select_strategy: Callable,
    cancelled: Callable[[], bool],
) -> dict[str, Any]:
    query = params["query"].strip()
    receipt = {"query": query, "offline": True}
    manager = select_strategy({}, managers)["commandInstaller"]
    if not manager:
        return {**receipt, "ok": False, "error": "vrc-get was not found. No package search ran."}
    cli = Path(manager["path"])
    try:
        result = run_vpm_process(
            partial(run_bounded_process, cancelled=cancelled),
            lambda: os.environ, getattr(subprocess, "CREATE_NO_WINDOW", 0),
            [str(cli), "search", "--offline", "--", query],
            cwd=str(cli.parent), timeout_seconds=10,
        )
    except subprocess.TimeoutExpired:
        return {**receipt, "ok": False, "error": "vrc-get search timed out."}
    except InterruptedError:
        return {**receipt, "ok": False, "status": "cancelled", "error": "VPM search cancelled."}
    except (OSError, ValueError) as exc:
        return {**receipt, "ok": False, "error": f"Could not run vrc-get search: {exc}"}

    receipt.update(exitCode=result.returncode, truncated=result.stdout_truncated or result.stderr_truncated)
    if result.stderr.strip():
        receipt["diagnostics"] = redact_credential_text(result.stderr.strip())
    if result.returncode:
        return {**receipt, "ok": False, "error": f"vrc-get search exited with code {result.returncode}."}
    if result.stdout_truncated:
        return {**receipt, "ok": False, "error": "vrc-get search output was truncated."}
    try:
        packages = _packages(result.stdout)
    except ValueError as exc:
        return {**receipt, "ok": False, "error": str(exc)}
    return {**receipt, "ok": True, "packages": packages}
