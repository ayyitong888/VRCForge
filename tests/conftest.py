from __future__ import annotations

import pytest


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "filterwarnings",
        "error::tool_failure_guidance.IncompleteToolReceiptWarning",
    )
