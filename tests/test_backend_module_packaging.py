"""Exercise real onedir module collection and the backend output handoff in isolation."""
import importlib.util
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "packaging/build_backend.ps1"
pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows packaging script")


@pytest.fixture(scope="module")
def collected(tmp_path_factory):
    for dependency in ("PyInstaller", "winpty"):
        if importlib.util.find_spec(dependency) is None:
            pytest.skip(f"Isolated onedir collection requires {dependency}")

    with TemporaryDirectory(dir=tmp_path_factory.mktemp("backend-collector")) as directory:
        workspace = Path(directory)
        script = SCRIPT.read_text(encoding="utf-8")
        invocation = script.split("& $pyinstaller.Source", 1)[1].split("if ($LASTEXITCODE", 1)[0]
        options = []
        for pattern in (r"--onedir\b", r"--debug\s+noarchive", r"--collect-data\s+winpty",
                        r"--collect-submodules\s+backend"):
            options.extend(re.search(pattern, invocation)[0].split())
        modules = ("unity_read_input_schemas",
                   "unity_shared_input_schemas", "unity_write_input_schemas", "runtime_observation")
        for name in modules:
            (workspace / f"{name}.py").write_text("VALUE = 1\n", encoding="utf-8")
        transport = workspace / "backend" / "transport"
        transport.mkdir(parents=True)
        for path in (transport.parent / "__init__.py", transport / "__init__.py", transport / "ws.py"):
            path.touch()
        approval = transport.parent / "approval"
        approval.mkdir()
        for name in ("__init__.py", "transactions.py", "recovery.py"):
            (approval / name).touch()
        main = workspace / "collector.py"
        main.write_text("".join(f"import {name}\n" for name in modules) + "import winpty\n", encoding="utf-8")
        search = [part for part in os.getenv("PYTHONPATH", "").split(os.pathsep)
                  if part and Path(part).resolve() != ROOT]
        env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(workspace), *search]),
                   PYINSTALLER_CONFIG_DIR=str(workspace / "config"))
        build = subprocess.run(
            [sys.executable, "-m", "PyInstaller", *options, "--name", "vrcforge_backend", str(main)],
            cwd=workspace, env=env, capture_output=True, text=True, errors="replace", timeout=180,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        assert build.returncode == 0, build.stderr
        yield workspace / "dist/vrcforge_backend"


@pytest.fixture
def build_tree(tmp_path):
    with TemporaryDirectory(dir=tmp_path) as directory:
        yield Path(directory)


def check_and_copy(tmp_path, collected, *, omit_module=False):
    candidate = tmp_path / "candidate"
    shutil.copytree(collected, candidate)
    if omit_module:
        (candidate / "_internal/unity_shared_input_schemas.pyc").unlink()
    output = tmp_path / "previous"
    output.mkdir()
    (output / "previous-build.txt").write_bytes(b"preserve until candidate is verified")

    script = SCRIPT.read_text(encoding="utf-8")
    start = script.index("$requiredWinPtyFiles =")
    # Execute the production checks and replacement in their original order.
    probe = tmp_path / "verify-output.ps1"
    probe.write_text(
        'param($sourceOutputDir, $resolvedOutputDir)\n$ErrorActionPreference = "Stop"\n' + script[start:],
        encoding="utf-8-sig",
    )
    result = subprocess.run(
        ["powershell", "-NoProfile", "-File", str(probe), str(candidate), str(output)],
        cwd=tmp_path, capture_output=True, text=True, errors="replace", timeout=30,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    return result, output


def test_backend_publishes_external_modules_with_existing_onedir_layout(build_tree, collected):
    result, output = check_and_copy(build_tree, collected)
    assert result.returncode == 0, result.stderr
    for relative in ("_internal/unity_shared_input_schemas.pyc", "_internal/winpty/OpenConsole.exe",
                     "_internal/backend/transport/ws.pyc"):
        assert (output / relative).read_bytes() == (collected / relative).read_bytes()
    assert not (output / "previous-build.txt").exists()


def test_backend_missing_required_module_preserves_previous_build(build_tree, collected):
    result, output = check_and_copy(build_tree, collected, omit_module=True)
    assert result.returncode != 0
    assert "unity_shared_input_schemas.pyc" in result.stderr
    assert list(output.iterdir()) == [output / "previous-build.txt"]
    assert (output / "previous-build.txt").read_bytes() == b"preserve until candidate is verified"
