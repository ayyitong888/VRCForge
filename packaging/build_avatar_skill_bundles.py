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
from skill_frontmatter import camelize_key, parse_frontmatter_block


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


def add_support_file(skill_text: str, support_path: str) -> str:
    """Add one support path while preserving frontmatter and body text."""
    content = skill_text.removeprefix("\ufeff")
    bom = skill_text[:len(skill_text) - len(content)]
    lines = content.splitlines(keepends=True)
    newline = next((line[len(line.rstrip("\r\n")):] for line in lines if line.endswith(("\r", "\n"))), "\n")
    declaration = f"support-files:{newline}  - {support_path}{newline}"
    closing = next((i for i in range(1, len(lines)) if lines[i].rstrip() == "---"), None)
    if not lines or lines[0].rstrip() != "---" or closing is None:
        return f"{bom}---{newline}{declaration}---{newline}{content}"

    existing = parse_frontmatter_block("".join(lines[1:closing])).get("supportFiles", [])
    if existing == support_path or (isinstance(existing, list) and support_path in existing):
        return skill_text

    # The runtime parser keeps the last equivalent declaration.
    for index in range(closing - 1, 0, -1):
        line = lines[index]
        key, colon, raw = line.partition(":")
        if not colon or camelize_key(key.strip()) != "supportFiles":
            continue
        value = raw.strip()
        if value.startswith("[") and value.endswith("]"):
            opening = line.index("[") + 1
            separator = ", " if value[1:-1].strip() else ""
            lines[index] = line[:opening] + support_path + separator + line[opening:]
        elif value:
            lines[index] = f"{key}:{newline}  - {support_path}{newline}  - {value}{newline}"
        else:
            lines.insert(index + 1, f"  - {support_path}{newline}")
        break
    else:
        lines.insert(closing, declaration)
    return bom + "".join(lines)


def stage_source(relative: str, destination: Path, *, root: Path | None = None) -> Path:
    root = root or ROOT
    source = root / relative
    staged_source = destination / source.name
    shutil.copytree(source, staged_source)
    if relative in COMMON_RULES_SOURCES:
        shared_rules = (
            COMMON_RULES
            if root == ROOT
            else root / "artifacts" / "skills" / "_shared" / COMMON_RULES.name
        )
        shared_target = staged_source / "references" / shared_rules.name
        shared_target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(shared_rules, shared_target)
        manifest_path = staged_source / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        entrypoints = dict(manifest.get("entrypoints") or {})
        entrypoints["common_rules"] = "references/" + shared_rules.name
        manifest["entrypoints"] = entrypoints
        skill_path = staged_source / str(entrypoints["skill"])
        with skill_path.open("r", encoding="utf-8", newline="") as stream:
            skill_text = stream.read()
        skill_path.write_text(
            add_support_file(skill_text, "references/" + shared_rules.name),
            encoding="utf-8",
            newline="",
        )
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    return staged_source


def build(output: Path, signing_key: Path, app_version: str) -> dict:
    if not signing_key.is_file():
        raise ValueError("The existing Avatar Skill signing key is required to preserve signed-package upgrades. Pass --signing-key or VRCFORGE_SKILL_SIGNING_KEY_PATH; no new key is generated.")
    output.mkdir(parents=True, exist_ok=True)
    packages = []
    with tempfile.TemporaryDirectory(prefix="vrcforge-bundled-skill-export-") as temporary:
        service = SkillPackageService(Path(temporary) / "store", vrcforge_version=app_version)
        for relative in SOURCES:
            source = ROOT / relative
            staged_source = stage_source(relative, Path(temporary))
            manifest_path = staged_source / "manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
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
