from __future__ import annotations

import os

import pytest


def pytest_configure(config: pytest.Config) -> None:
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
