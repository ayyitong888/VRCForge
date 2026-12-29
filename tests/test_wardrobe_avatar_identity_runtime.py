from __future__ import annotations

import os
from pathlib import Path
import subprocess


ROOT = Path(__file__).resolve().parents[1]
WRITERS = {
    "part": "Assets/VRCForge/Editor/Avatar/WardrobeOutfitPartWriter.cs",
    "outfit": "Assets/VRCForge/Editor/Avatar/WardrobeOutfitWriter.cs",
    "manager": "Assets/VRCForge/Editor/Avatar/WardrobeManagerWriter.cs",
}


def _git_or_worktree(relative: str) -> str:
    revision = os.environ.get("VRCFORGE_WARDROBE_AVATAR_GIT_REF", "").strip()
    if revision:
        return subprocess.check_output(
            ["git", "show", f"{revision}:{relative}"],
            cwd=ROOT,
            text=True,
            encoding="utf-8",
        )
    return (ROOT / relative).read_text(encoding="utf-8-sig")


def _extract(source: str, marker: str, start: int = 0) -> str:
    begin = source.index(marker, start)
    brace = source.index("{", begin)
    depth = 0
    for index in range(brace, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[begin : index + 1]
    raise AssertionError(f"unterminated method: {marker}")


def _public(source: str, marker: str) -> str:
    return (
        _extract(source, marker)
        .replace("private static", "public static", 1)
        .replace("internal static", "public static", 1)
    )


def _program(product: dict[str, str]) -> str:
    from test_parameter_writer_runtime import SCENE, SELECTION_CASES, identity_sources

    ref = os.environ.get("VRCFORGE_WARDROBE_AVATAR_GIT_REF")
    methods = []
    for key in WRITERS:
        body = _public(product[key], "private static VRCAvatarDescriptor ResolveAvatarDescriptor")
        methods.append(f"static class {key} {{ {body} }}")
    return SCENE + identity_sources(ref) + SELECTION_CASES + "\n".join(methods) + '''
class Probe {
    static void Main() {
        Selection.Check(part.ResolveAvatarDescriptor);
        Selection.Check(outfit.ResolveAvatarDescriptor);
        Selection.Check(manager.ResolveAvatarDescriptor);
    }
}
'''


def _run(tmp_path: Path) -> subprocess.CompletedProcess[str]:
    product = {key: _git_or_worktree(path) for key, path in WRITERS.items()}
    project = tmp_path / "probe.csproj"
    project.write_text(
        '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><OutputType>Exe</OutputType>'
        '<TargetFramework>netcoreapp3.1</TargetFramework></PropertyGroup></Project>',
        encoding="utf-8",
    )
    (tmp_path / "Program.cs").write_text(_program(product), encoding="utf-8")
    return subprocess.run(
        ["dotnet", "run", "--project", str(project), "--nologo"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_wardrobe_writers_share_strict_avatar_identity_resolution(tmp_path: Path) -> None:
    result = _run(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
