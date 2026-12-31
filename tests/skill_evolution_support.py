from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any


def export_official_skill(
    root: Path,
    service: Any,
    private_key_pem: str,
    version: str,
    guidance: str,
) -> Path:
    """Build an isolated signed revision of the repository's sample agentic Skill."""
    example = Path(__file__).resolve().parents[1] / "examples" / "skill-packages" / "read-only-avatar-audit"
    source = root / f"official-{version}"
    shutil.copytree(example, source)
    manifest_path = source / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["version"] = version
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    skill_path = source / "SKILL.md"
    original = skill_path.read_text(encoding="utf-8")
    frontmatter_end = original.find("\n---\n", 4)
    skill_path.write_text(original[:frontmatter_end + 5] + guidance + "\n", encoding="utf-8")
    reference_path = source / "references" / "audit-method.md"
    reference_path.parent.mkdir(parents=True, exist_ok=True)
    reference_path.write_text("Read only: " + guidance + "\n", encoding="utf-8")
    package_path = root / f"official-{version}.vsk"
    return service.export_release(source, package_path, private_key_pem).package_path
