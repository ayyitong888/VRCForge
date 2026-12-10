"""Read project-owned Unity compiler failures when the Core cannot load."""

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from core_upgrade_readiness import snapshot_captured_after


_CS_ERROR = re.compile(r"\berror CS[0-9]+:")


def read_project_compile_errors(project_root: Path, *, after: str = "") -> dict | None:
    log = project_root / "Library" / "Bee" / "tundra.log.json"
    try:
        with log.open("rb") as stream:
            observed = os.fstat(stream.fileno())
            captured_at = datetime.fromtimestamp(observed.st_mtime, tz=timezone.utc).isoformat()
            header = json.loads(stream.readline())
            if not isinstance(header, dict) or header.get("msg") != "init" or header.get("targets") != ["ScriptAssemblies"]:
                return None
            if after and snapshot_captured_after({"capturedAt": captured_at}, after) is not True:
                return None
            errors = set()
            for line in stream:
                if b'"noderesult"' not in line or b"Csc " not in line:
                    continue
                try:
                    record = json.loads(line)
                except (UnicodeError, ValueError):
                    continue
                if not isinstance(record, dict) or record.get("msg") != "noderesult":
                    continue
                code = record.get("exitcode")
                annotation = record.get("annotation")
                if not isinstance(annotation, str) or not annotation.startswith("Csc ") or type(code) is not int or code == 0:
                    continue
                for field in ("stdout", "stderr"):
                    output = record.get(field)
                    if isinstance(output, str):
                        errors.update(text.strip() for text in output.splitlines() if _CS_ERROR.search(text))
            end = os.fstat(stream.fileno())
            if (observed.st_size, observed.st_mtime_ns) != (end.st_size, end.st_mtime_ns):
                return None
    except (OSError, UnicodeError, ValueError):
        return None
    if not errors:
        return None
    return {
        "source": "unity_project_script_compiler",
        "path": str(log),
        "capturedAt": captured_at,
        "captureComplete": False,
        "isCompiling": None,
        "errorCount": len(errors),
        "warningCount": None,
        "errors": [{"message": line} for line in sorted(errors)],
    }
