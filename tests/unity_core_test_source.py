from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[1]
EDITOR = ROOT / "Assets/VRCForge/Editor"


def core_source(part: str = "") -> str:
    suffix = f".{part}" if part else ""
    return (EDITOR / f"MCP/VRCForgeMcpCoreServer{suffix}.cs").read_text(encoding="utf-8-sig")


def tool_metadata(field: str, enum_type: str) -> dict[str, str]:
    entries = {}
    for path in EDITOR.rglob("*.cs"):
        for name, declaration in re.findall(
            r'\[VRCForgeCommand\(\s*toolId:\s*"([^"]+)"((?:(?!\)\])[\s\S])*)\)\]',
            path.read_text(encoding="utf-8-sig"),
        ):
            value = re.search(rf"\b{field}\s*=\s*{enum_type}\.(\w+)", declaration)
            if value:
                entries[name] = value.group(1)
    return entries
