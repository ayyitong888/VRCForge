import shutil
import subprocess

import pytest

from tests.test_agent_shell_service import service


@pytest.mark.skipif(not (shutil.which("pwsh") or shutil.which("powershell")), reason="native PowerShell")
def test_parser_reuses_only_its_child_and_stops_on_shutdown(tmp_path, monkeypatch):
    children = []
    spawn = subprocess.Popen

    def record(*args, **kwargs):
        child = spawn(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(subprocess, "Popen", record)
    shell, approvals, processes, _ = service(tmp_path)
    try:
        shell.classify("Get-Item '中文'\nGet-Location")
        bad = shell.classify("Get-Item 'incomplete\n(")
        assert bad["decision"]["rule"] == "shell_syntax_error"
        assert len(children) == 1 and children[0].poll() is None
        assert not approvals.requests and not processes.spawn_calls
    finally:
        shell.shutdown()
    assert children[0].poll() is not None
    assert children[0].stdin.closed and children[0].stdout.closed


@pytest.mark.skipif(not (shutil.which("pwsh") or shutil.which("powershell")), reason="native PowerShell")
def test_parser_cancellation_drops_worker_and_next_request_starts_clean(tmp_path):
    polls = []

    def cancelled(*ids):
        polls.append(ids)
        return len(polls) > 1

    shell, approvals, processes, _ = service(tmp_path, cancellation_requested=cancelled)
    try:
        result = shell.classify({"command": "Get-Location\n(", "turnId": "cancel"})
        assert result["decision"]["rule"] == "shell_syntax_inspection_failed"
        assert "cancelled" in result["facts"]["exception"]["message"]
        assert polls == [("", "cancel", "")] * 2
        assert shell._parser._child is None
        assert shell.classify("Get-Location\nGet-Location")["ok"]
        assert not approvals.requests and not processes.spawn_calls
    finally:
        shell.shutdown()
