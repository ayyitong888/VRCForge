"""Read native PowerShell syntax as data. Never evaluate the inspected text."""

from __future__ import annotations

import json
from typing import Callable
from dataclasses import dataclass
from pathlib import Path

from backend.desktop.powershell_parser import ParserWorker
from backend.desktop.powershell_readonly import POWERSHELL_PARSE_SCRIPT as _PARSE


@dataclass
class PowerShellSyntax:
    commands: list[list[str]]
    error: str
    read_pipeline: bool = False
    expanded_commands: list[list[str]] | None = None
    copy_paths: dict[str, list[str]] | None = None
    copy_issue: str | None = None


def parse_powershell(executable: str, command: str, cwd: Path, *, resolve_paths: bool,
                     worker: ParserWorker, cancelled: Callable[[], bool]) -> PowerShellSyntax:
    if not cwd.is_dir():
        raise NotADirectoryError(str(cwd))
    document = json.loads(worker.request(executable, _PARSE, command, resolve_paths, cancelled))
    return PowerShellSyntax(
        document["commands"],
        document["error"] or "",
        bool(document["readPipeline"]),
        document.get("expandedCommands"),
        document.get("copyPaths"),
        document.get("copyIssue"),
    )
