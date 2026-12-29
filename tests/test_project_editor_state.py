"""Offline eligibility uses only simulated processes and disposable project markers."""
import os
from types import SimpleNamespace

import pytest

from backend.workspace import processes


pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows Editor discovery")


@pytest.fixture
def scan(tmp_path, monkeypatch):
    project = tmp_path / "Project A"
    other = tmp_path / "Project A sibling"
    project.mkdir()
    other.mkdir()
    rows = [{"name": "explorer.exe", "pid": 9}]
    commands = {}

    def snapshot(*, require_discovery_evidence):
        assert require_discovery_evidence
        return rows

    def process(pid):
        def cmdline():
            value = commands[pid]
            if isinstance(value, Exception):
                raise value
            return value
        return SimpleNamespace(cmdline=cmdline)

    monkeypatch.setattr(processes, "_enumerate_windows_process_names", snapshot)
    monkeypatch.setattr(processes, "psutil", SimpleNamespace(Process=process, Error=RuntimeError))

    def add(argv):
        pid = len(commands) + 100
        commands[pid] = argv
        rows.append({"pid": pid, "name": "UNITY.EXE"})

    return SimpleNamespace(project=project, other=other, rows=rows, add=add, commands=commands)


def test_fresh_discovery_includes_workers_and_resolves_directory_identity(scan):
    assert processes.project_editor_state(scan.project) == "absent"
    scan.add(["Unity.exe", "-projectPath", str(scan.other)])
    assert processes.project_editor_state(scan.project) == "absent"
    scan.add(["Unity.exe", "-batchmode", "-adb2", "-name", "AssetImportWorker0", "-PROJECTPATH",
              str(scan.other / ".." / scan.project.name)])
    assert processes.project_editor_state(scan.project) == "running"
    scan.commands[101] = PermissionError("cannot inspect worker")
    assert processes.project_editor_state(scan.project) == "unknown"
    scan.add(["Unity.exe", "-projectPath=" + str(scan.project).upper()])
    assert processes.project_editor_state(scan.project) == "running"


@pytest.mark.parametrize("argv", [
    [], None, ["Unity.exe"], ["Unity.exe", "-projectPath"], ["Unity.exe", "-projectPath", "-batchmode"],
    ["Unity.exe", "-projectPath", "relative"], ["Unity.exe", "-projectPath", None],
    PermissionError("denied"), ProcessLookupError("disappeared"),
])
def test_incomplete_or_unreadable_command_is_not_absence(scan, argv):
    scan.add(argv)
    assert processes.project_editor_state(scan.project) == "unknown"


def test_conflicting_or_unresolvable_editor_paths_stay_unknown(scan):
    scan.add(["Unity.exe", "-projectPath", str(scan.other), "-projectPath", str(scan.project)])
    assert processes.project_editor_state(scan.project) == "unknown"
    scan.commands[100] = ["Unity.exe", "-projectPath", str(scan.other / "missing")]
    assert processes.project_editor_state(scan.project) == "unknown"
    scan.commands[100] = ["Unity.exe", "-projectPath", str(scan.other), "-createProject", str(scan.project)]
    assert processes.project_editor_state(scan.project) == "unknown"


def test_enumeration_or_pid_failure_cannot_establish_absence(scan, monkeypatch):
    scan.rows.append({"name": "Unity.exe", "pid": None})
    assert processes.project_editor_state(scan.project) == "unknown"
    scan.rows.clear()
    assert processes.project_editor_state(scan.project) == "unknown"

    def denied(**kwargs):
        raise processes.UnityProcessDiscoveryUnavailable("snapshot unavailable")

    monkeypatch.setattr(processes, "_enumerate_windows_process_names", denied)
    assert processes.project_editor_state(scan.project) == "unknown"


def test_unattributed_lock_blocks_absence_but_stale_marker_is_untouched(scan):
    marker = scan.project / "Temp/UnityLockfile"
    marker.parent.mkdir()
    marker.write_bytes(b"stale")
    with marker.open("rb"):
        assert processes.project_editor_state(scan.project) == "unknown"
    assert processes.project_editor_state(scan.project) == "absent"
    assert marker.read_bytes() == b"stale"
    assert processes.project_editor_state(scan.project / "missing") == "unknown"
