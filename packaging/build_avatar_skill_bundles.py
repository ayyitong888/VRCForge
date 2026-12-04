"""Build the ten public Avatar Skill archives for the frozen backend.

Only tracked source packages are read. This does not install, project, enable,
or write to a user's Skill library.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from skill_packages import SkillPackageService


SOURCES = (
    "artifacts/skills/vrcforge-avatar-accessory-switch",
    "artifacts/skills/vrcforge-avatar-animation",
    "artifacts/skills/vrcforge-avatar-audit",
    "artifacts/skills/vrcforge-avatar-breast-physics-audit",
    "artifacts/skills/vrcforge-avatar-expression-menu",
    "artifacts/skills/vrcforge-avatar-hairstyle",
    "artifacts/skills/vrcforge-avatar-wardrobe",
    "examples/skill-packages/vrcforge-avatar-head-transplant",
    "examples/skill-packages/vrcforge-avatar-part-transplant",
    "artifacts/skills/vrcforge-avatar-slime",
)
COMMON_RULES = ROOT / "artifacts/skills/_shared/common-avatar-rules.md"
COMMON_RULES_SOURCES = frozenset(SOURCES) - {"artifacts/skills/vrcforge-avatar-slime"}


def build(output: Path, signing_key: Path, app_version: str) -> dict:
    if not signing_key.is_file():
        raise ValueError("The existing Avatar Skill signing key is required to preserve signed-package upgrades. Pass --signing-key or VRCFORGE_SKILL_SIGNING_KEY_PATH; no new key is generated.")
    output.mkdir(parents=True, exist_ok=True)
    packages = []
    with tempfile.TemporaryDirectory(prefix="vrcforge-bundled-skill-export-") as temporary:
        service = SkillPackageService(Path(temporary) / "store", vrcforge_version=app_version)
        for relative in SOURCES:
            source = ROOT / relative
            staged_source = Path(temporary) / source.name
            shutil.copytree(source, staged_source)
            manifest_path = staged_source / "manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if relative in COMMON_RULES_SOURCES:
                shared_target = staged_source / "references" / COMMON_RULES.name
                shared_target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(COMMON_RULES, shared_target)
                entrypoints = dict(manifest.get("entrypoints") or {})
                entrypoints["common_rules"] = "references/" + COMMON_RULES.name
                manifest["entrypoints"] = entrypoints
                skill_path = staged_source / str(entrypoints["skill"])
                skill_text = skill_path.read_text(encoding="utf-8")
                parts = skill_text.split("---", 2)
                if len(parts) != 3:
                    raise ValueError(f"Avatar Skill must have frontmatter for shared rules: {relative}")
                header_lines = parts[1].splitlines()
                support_index = next(
                    (index for index, line in enumerate(header_lines) if line.strip() == "support-files:"),
                    None,
                )
                if support_index is None:
                    raise ValueError(f"Avatar Skill frontmatter lacks support-files: {relative}")
                header_lines.insert(support_index + 1, "  - references/" + COMMON_RULES.name)
                header = "\n".join(header_lines) + "\n"
                skill_path.write_text("---" + header + "---" + parts[2], encoding="utf-8")
                manifest_path.write_text(
                    json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )
            filename = source.name + "-" + manifest["version"] + ".vsk"
            result = service.export_release(staged_source, output / filename, signing_key)
            packages.append({"id": result.manifest["id"], "version": result.manifest["version"], "file": result.package_path.name})
    index = {"packages": packages}
    (output / "index.json").write_text(json.dumps(index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return index


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--signing-key", type=Path, default=os.environ.get("VRCFORGE_SKILL_SIGNING_KEY_PATH"))
    parser.add_argument("--version", default=(ROOT / "VERSION").read_text().strip())
    args = parser.parse_args()
    if args.signing_key is None:
        parser.error("--signing-key or VRCFORGE_SKILL_SIGNING_KEY_PATH must point to the existing Avatar Skill signer")
    index = build(args.output.resolve(), args.signing_key, args.version)
    print(json.dumps({"packages": len(index["packages"]), "index": str(args.output / "index.json")}))


if __name__ == "__main__":
    main()
