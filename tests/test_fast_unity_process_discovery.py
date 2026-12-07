import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from backend.workspace import processes as workspace_processes

class FastUnityProcessDiscoveryTests(unittest.TestCase):
    def test_project_argument_boundaries_survive_process_command_line_projection(self) -> None:
        for project in (r"E:\unity\zcode test", r"C:\Projects\Avatar", "C:\\Projects\\改模 测试",
                        "C:\\Projects\\Avatar test\\"):
            with self.subTest(project=project):
                process = SimpleNamespace(info={"cmdline": [
                    r"E:\unity\Unity 2022.3.22f1\Editor\Unity.exe", "-projectPath", project,
                    "-logFile", r"C:\Logs\Unity output.log",
                ]})
                command_line = workspace_processes._process_cmdline_text(process, require_discovery_evidence=True)
                observed = {"commandLine": command_line}
                self.assertTrue(workspace_processes.unity_process_exactly_matches_project(observed, Path(project)))
                self.assertFalse(workspace_processes.unity_process_exactly_matches_project(observed, Path(r"E:\unity\zcode")))

    def test_windows_path_filters_names_before_expensive_process_metadata(self) -> None:
        class FakeProcess:
            def __init__(self, pid: int) -> None:
                self.pid = pid

            def as_dict(self, *, attrs):
                self.requested_attrs = attrs
                return {
                    "pid": self.pid,
                    "name": "Unity.exe",
                    "exe": r"C:\Unity\Editor\Unity.exe",
                    "cmdline": ["Unity.exe", "-projectPath", r"C:\Projects\Avatar"],
                }

        fake_psutil = SimpleNamespace(Process=FakeProcess)
        with (
            patch.object(workspace_processes.os, "name", "nt"),
            patch.object(
                workspace_processes,
                "_enumerate_windows_process_names",
                return_value=[
                    {"pid": 101, "name": "explorer.exe"},
                    {"pid": 202, "name": "Unity.exe"},
                ],
            ),
            patch.object(workspace_processes, "psutil", fake_psutil),
            patch.object(workspace_processes, "_iter_processes", side_effect=AssertionError("full process scan")),
        ):
            result = workspace_processes.list_running_unity_processes()

        self.assertEqual([item["processId"] for item in result], [202])
        self.assertEqual(result[0]["commandLine"], "Unity.exe -projectPath C:\\Projects\\Avatar")

    def test_strict_windows_discovery_fails_closed_when_fast_scan_is_unavailable(self) -> None:
        with (
            patch.object(workspace_processes.os, "name", "nt"),
            patch.object(
                workspace_processes,
                "_enumerate_windows_process_names",
                side_effect=workspace_processes.UnityProcessDiscoveryUnavailable("unavailable"),
            ),
        ):
            with self.assertRaises(workspace_processes.UnityProcessDiscoveryUnavailable):
                workspace_processes.list_running_unity_processes(require_discovery_evidence=True)


if __name__ == "__main__":
    unittest.main()
