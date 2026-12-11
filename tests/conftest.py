from __future__ import annotations

import os
import site
import time
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest


_INSTALLED_TOOLS_APPDATA = pytest.StashKey[Path]()


def read_runtime_snapshot(client, **kwargs):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        response = client.get("/api/app/runtime/snapshot", **kwargs)
        if response.status_code != 200 or not response.json().get("refreshing"):
            return response
        time.sleep(0.02)
    pytest.fail("Runtime snapshot did not publish within five seconds")


@pytest.fixture(scope="session")
def installed_tools_appdata(pytestconfig: pytest.Config) -> Path:
    return pytestconfig.stash[_INSTALLED_TOOLS_APPDATA]


def pytest_configure(config: pytest.Config) -> None:
    # Dashboard and Core helpers resolve paths when test modules are imported.
    # Override the inherited runtime before collection, including for children.
    temporary = TemporaryDirectory(prefix="vrcforge-pytest-")
    config.add_cleanup(temporary.cleanup)
    environment = pytest.MonkeyPatch()
    config.add_cleanup(environment.undo)
    root = Path(temporary.name)
    config.stash[_INSTALLED_TOOLS_APPDATA] = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    if os.name == "nt" and site.ENABLE_USER_SITE:
        # Windows Python also uses APPDATA to locate installed dependencies.
        environment.setenv("PYTHONUSERBASE", site.getuserbase())
    # A fresh .NET CLI home must not add its tools directory to the real user PATH.
    environment.setenv("DOTNET_ADD_GLOBAL_TOOLS_TO_PATH", "false")
    environment.setenv("LOCALAPPDATA", str(root / "AppData" / "Local"))
    environment.setenv("APPDATA", str(root / "AppData" / "Roaming"))
    environment.setenv("CODEX_HOME", str(root / "connectors" / "codex"))
    environment.setenv("DSH_HOME", str(root / "connectors" / "deepseek"))
    user_data = root / "user-data"
    gateway_config = user_data / "config" / "agent_gateway.json"
    # The stdio bridge otherwise falls back to a config in its working directory.
    gateway_config.parent.mkdir(parents=True)
    gateway_config.write_text("{}\n", encoding="utf-8")
    environment.setenv("VRCFORGE_USER_DATA_DIR", str(user_data))
    environment.setenv("VRCFORGE_DATA_DIR", str(root / "data"))
    environment.setenv("VRCFORGE_AGENT_BASE_URL", "http://127.0.0.1:0")
    for name in (
        "VRCFORGE_APP_DIR",
        "VRCFORGE_CONFIG_DIR",
        "VRCFORGE_CONFIG_PATH",
        "VRCFORGE_DASHBOARD_DIR",
        "VRCFORGE_SETTINGS_PATH",
        "VRCFORGE_LOG_DIR",
        "VRCFORGE_ARTIFACTS_DIR",
        "VRCFORGE_AGENT_GATEWAY_CONFIG",
        "VRCFORGE_AGENT_TOKEN",
        "VRCFORGE_EXE",
        "VRCFORGE_AVATAR_ALIAS_PATH",
        "VRCFORGE_AVATAR_ENCRYPTION_ADDON_URL",
        "VRCFORGE_AVATAR_ENCRYPTION_ADDON_TOKEN",
        "VRCFORGE_SKILL_SIGNING_KEY_PATH",
    ):
        environment.delenv(name, raising=False)

    config.addinivalue_line(
        "filterwarnings",
        "error::tool_failure_guidance.IncompleteToolReceiptWarning",
    )


def pytest_runtest_setup(item: pytest.Item) -> None:
    if os.name == "nt":
        import ctypes

        # patch.dict restores empty values in os.environ, but the Windows CRT
        # drops them from the native environment inherited by Git children.
        for name, value in os.environ.items():
            if name.startswith("GIT_CONFIG_VALUE_") and value == "":
                ctypes.windll.kernel32.SetEnvironmentVariableW(name, "")
