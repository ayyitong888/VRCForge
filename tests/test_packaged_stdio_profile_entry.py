from __future__ import annotations

from backend.host import cli as host_cli
import json
import sys
from pathlib import Path

import pytest

from external_agent_connector_installer import install_connector


@pytest.mark.parametrize("preflight", [False, True])
def test_packaged_entry_accepts_generated_profile_args_and_forwards_to_bridge(tmp_path, monkeypatch, preflight):
    import dashboard_server
    from tools import vrcforge_agent_mcp_stdio as stdio

    root = tmp_path / "app"
    executable = root / "backend" / "vrcforge_backend.exe"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"entry fixture")
    profile = tmp_path / "profile with spaces" / "agent_gateway.json"
    profile.parent.mkdir()
    profile.write_text(json.dumps({"token": "active-profile-fixture"}), encoding="utf-8")
    target = tmp_path / "client.json"
    install_connector("generic", root_dir=root, config_path=str(target),
                      gateway_config_path=profile, run_self_test=False)
    config = json.loads(target.read_text())["mcpServers"]["vrcforge"]
    argv = [config["command"], *config["args"]]
    if preflight:
        argv.append("--preflight")
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.delenv("VRCFORGE_AGENT_TOKEN", raising=False)
    monkeypatch.setenv("VRCFORGE_AGENT_GATEWAY_CONFIG", str(tmp_path / "wrong-profile.json"))
    monkeypatch.setattr(stdio, "configure_utf8_stdio", lambda: None)
    observed = []

    def check_bridge(bridge, exposure_layer=None, **_kwargs):
        assert bridge.resolve_config_path() == profile.resolve()
        assert bridge.require_token() == "active-profile-fixture"
        assert bridge.start_runtime is False
        observed.append(True)
        return {"ok": True}

    monkeypatch.setattr(stdio, "run_stdio_server", check_bridge)
    monkeypatch.setattr(stdio.VRCForgeBridge, "preflight", check_bridge)
    # Exercise the real packaged entry's parser and dispatch, not the inner CLI.
    assert dashboard_server.main() == 0
    assert observed == [True]


def test_packaged_entry_preserves_config_environment_default(tmp_path, monkeypatch):
    profile = tmp_path / "gateway.json"
    monkeypatch.setenv("VRCFORGE_AGENT_GATEWAY_CONFIG", str(profile))
    assert host_cli.parse_args(["--agent-mcp-stdio"]).config == str(profile)


def test_release_stdio_entry_imports_from_only_packaged_modules(tmp_path):
    import re
    import shutil
    import subprocess

    repo = Path(__file__).resolve().parents[1]
    build = (repo / "packaging" / "build_release.ps1").read_text(encoding="utf-8")
    modules = re.findall(r"Copy-Item -LiteralPath \.\\([\w\\]+\.py) -Destination", build)
    assert modules
    payload = tmp_path / "payload"
    (payload / "tools").mkdir(parents=True)
    for name in modules:
        relative = Path(name.replace("\\", "/"))
        (payload / relative).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(repo / relative, payload / relative)
    entry = payload / "tools" / "vrcforge_agent_mcp_stdio.py"
    shutil.copy2(repo / "tools" / entry.name, entry)
    result = subprocess.run([sys.executable, "-I", str(entry), "--help"],
                            cwd=tmp_path, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert "--protocol-profile" in result.stdout
