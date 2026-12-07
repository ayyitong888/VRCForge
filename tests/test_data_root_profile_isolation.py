"""Run the production startup migration without starting the application."""
from types import SimpleNamespace
import ast
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import data_root_migration
import vrcforge_runtime_paths as runtime_paths


def test_pytest_isolates_inherited_dashboard_profile_before_collection(tmp_path):
    inherited = tmp_path / "inherited-profile"
    config = inherited / "config"
    config.mkdir(parents=True)
    selection = config / "selected-project.json"
    sentinel = b"existing selection must survive untouched"
    selection.write_bytes(sentinel)
    suite = tmp_path / "suite"
    suite.mkdir()
    shutil.copyfile(Path(__file__).with_name("conftest.py"), suite / "conftest.py")
    probe = suite / "test_profile.py"
    probe.write_text(
        """
import os
from pathlib import Path

import dashboard_server as server
from backend.workspace import selection as workspace_selection
import vrcforge_runtime_paths as paths
from tools.vrcforge_agent_mcp_stdio import VRCForgeBridge

inherited = Path(os.environ["VRCFORGE_TEST_INHERITED_PROFILE"])
selection = workspace_selection.PROJECT_SNAPSHOT_SELECTION.selection_path
assert not selection.is_relative_to(inherited)

def test_dashboard_profile_is_isolated(tmp_path):
    runtime = paths.USER_DATA_DIR.parent
    for path in (selection, server.CONFIG_PATH, server.LOG_DIR, server.ARTIFACTS_DIR):
        assert path.is_relative_to(runtime)
    assert Path(os.environ["LOCALAPPDATA"]).is_relative_to(runtime)
    assert Path(os.environ["APPDATA"]).is_relative_to(runtime)
    assert Path(os.environ["CODEX_HOME"]).is_relative_to(runtime)
    assert Path(os.environ["DSH_HOME"]).is_relative_to(runtime)
    assert os.environ["VRCFORGE_AGENT_BASE_URL"] != "http://127.0.0.1:8757"
    assert "VRCFORGE_AGENT_TOKEN" not in os.environ
    bridge = VRCForgeBridge(base_url=os.environ["VRCFORGE_AGENT_BASE_URL"],
                            config_path=None, timeout_seconds=1, start_runtime=False)
    assert bridge.resolve_config_path() == server.AGENT_GATEWAY_CONFIG_PATH

    project = tmp_path / "UnityProject"
    for name in ("Assets", "Packages", "ProjectSettings"):
        (project / name).mkdir(parents=True)
    (project / "ProjectSettings" / "ProjectVersion.txt").write_text(
        "m_EditorVersion: 2022.3.22f1"
    )
    assert workspace_selection.PROJECT_SNAPSHOT_SELECTION.persist_selected_project_path(project)
    assert selection.is_file()
""",
        encoding="utf-8",
    )
    env = os.environ | {
        "VRCFORGE_TEST_INHERITED_PROFILE": str(inherited),
        "LOCALAPPDATA": str(inherited),
        "APPDATA": str(inherited),
        "VRCFORGE_USER_DATA_DIR": str(inherited),
        "VRCFORGE_CONFIG_DIR": str(config),
        "VRCFORGE_CONFIG_PATH": str(config / "config.json"),
        "VRCFORGE_DATA_DIR": str(inherited / "data"),
        "VRCFORGE_LOG_DIR": str(inherited / "logs"),
        "VRCFORGE_ARTIFACTS_DIR": str(inherited / "artifacts"),
        "VRCFORGE_AGENT_BASE_URL": "http://127.0.0.1:8757",
        "VRCFORGE_AGENT_TOKEN": "synthetic-host-token",
    }
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", str(probe)],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert selection.read_bytes() == sentinel


def startup_migration():
    source = Path(__file__).resolve().parents[1] / "dashboard_server.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    function = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                    and node.name == "migrate_legacy_runtime_data_on_startup")
    namespace = {"runtime_paths": runtime_paths, "data_root_migration": data_root_migration,
                 "DASHBOARD_LOGS": SimpleNamespace(emit_log=lambda *args, **kwargs: None)}
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(source), "exec"), namespace)
    return namespace[function.name]()


@pytest.mark.parametrize("profile_exists", [False, True])
def test_explicit_profile_never_migrates_default_user_data(tmp_path, monkeypatch, profile_exists):
    default = tmp_path / "default-profile"
    profile = tmp_path / "test-profile"
    destination = tmp_path / "runtime-data"
    for name in ("logs", "artifacts"):
        (default / name).mkdir(parents=True)
        (default / name / "original.bin").write_bytes(b"preserve-default-contents")
        if profile_exists:
            (profile / name).mkdir(parents=True)
            (profile / name / "isolated.bin").write_bytes(b"isolated-contents")
    monkeypatch.setattr(runtime_paths, "default_user_data_root", lambda: default)
    monkeypatch.setattr(runtime_paths, "DATA_DIR", destination)
    monkeypatch.setenv("VRCFORGE_USER_DATA_DIR", str(profile))

    report = startup_migration()

    assert report is not None
    assert report["oldRoot"] == str(profile.resolve())
    for name in ("logs", "artifacts"):
        assert (default / name / "original.bin").read_bytes() == b"preserve-default-contents"
        assert not (destination / name / "original.bin").exists()
        if profile_exists:
            assert (destination / name / "isolated.bin").read_bytes() == b"isolated-contents"
    if profile_exists:
        marker = json.loads((destination / data_root_migration.MARKER_NAME).read_text())
        assert marker["migratedFrom"] == str(profile.resolve())


def test_default_profile_migration_still_works(tmp_path, monkeypatch):
    default = tmp_path / "default-profile"
    (default / "artifacts").mkdir(parents=True)
    (default / "artifacts/history.json").write_bytes(b"history")
    destination = tmp_path / "runtime-data"
    monkeypatch.delenv("VRCFORGE_USER_DATA_DIR", raising=False)
    monkeypatch.setattr(runtime_paths, "default_user_data_root", lambda: default)
    monkeypatch.setattr(runtime_paths, "DATA_DIR", destination)

    report = startup_migration()

    assert report["moved"] == ["artifacts"]
    assert (destination / "artifacts/history.json").read_bytes() == b"history"
