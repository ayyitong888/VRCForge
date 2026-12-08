"""Exercise the production checkpoint normalizer with Core failure receipts."""
from pathlib import Path

import pytest
from backend.common import values as backend_values
from backend.unity.approved_writes import normalize_unity_checkpoint_result


def normalize(data, code="scene_save_failed"):
    result = backend_values.McpResult(exit_code=1, stdout="", stderr="", payload={"isError": True,
        "structuredContent": {"success": False, "code": code, "data": data}})
    return normalize_unity_checkpoint_result(result, Path("ExampleProject"))


def test_legacy_partial_save_failure_is_not_reported_as_no_mutation():
    receipt = normalize({"transaction": {"items": [{"status": "succeeded"},
                                                  {"status": "failed"}]}})
    assert receipt["commitState"] == "unknown"
    assert receipt["mutationStarted"] is None
    assert receipt["committed"] is None
    assert receipt["blocking"] is True


@pytest.mark.parametrize("data", [
    {"mutationStarted": True, "committed": None, "commitState": "unknown"},
    {"mutationStarted": False, "committed": False, "commitState": "not_started"},
])
def test_explicit_core_evidence_is_preserved(data):
    result = normalize(data)
    for key, value in data.items():
        assert result[key] == value
