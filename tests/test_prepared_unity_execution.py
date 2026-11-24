import math

import pytest

from prepared_unity_execution import (
    PREPARED_CALLS_KEY,
    PREPARED_UNITY_EXECUTION_ARGUMENT_KEY,
    build_prepared_execution_plan,
    install_prepared_calls,
    prepared_call,
    prepared_evidence,
)


def test_install_seals_exact_calls_and_evidence_without_mutating_inputs():
    arguments = {"projectPath": "C:/Project"}
    calls = [("vrc_create_gameobject", {"name": "Child"})]
    sealed = install_prepared_calls(arguments, calls, {"source": "preview"})
    arguments["projectPath"] = "changed"
    calls[0][1]["name"] = "changed"
    assert build_prepared_execution_plan(sealed) == [("vrc_create_gameobject", {"name": "Child"})]
    assert PREPARED_UNITY_EXECUTION_ARGUMENT_KEY in sealed
    assert prepared_evidence(sealed) == {"source": "preview"}


def test_caller_injected_internal_key_is_rejected():
    with pytest.raises(ValueError, match="reserved"):
        install_prepared_calls({PREPARED_UNITY_EXECUTION_ARGUMENT_KEY: {}}, [("vrc_x", {})], {})


@pytest.mark.parametrize("calls", [[], [("", {})], [("vrc_x", [])], [("vrc_x", {"x": math.nan})]])
def test_invalid_or_oversized_calls_are_rejected(calls):
    with pytest.raises(ValueError):
        install_prepared_calls({}, calls, {})


def test_prepared_calls_roundtrip_more_than_64_steps():
    calls = [("vrc_write", {"step": i}) for i in range(65)]
    assert build_prepared_execution_plan(install_prepared_calls({}, calls, {})) == calls


def test_non_json_arguments_or_evidence_are_rejected():
    with pytest.raises(ValueError):
        install_prepared_calls({"bad": {1, 2}}, [("vrc_x", {})], {})
    with pytest.raises(ValueError):
        install_prepared_calls({}, [("vrc_x", {})], {"bad": math.inf})


def test_stored_plan_contains_no_triple_sha256_seal_and_returns_independent_copies():
    sealed = install_prepared_calls({}, [("vrc_x", {"nested": {"value": 1}})], {"proof": True})
    payload = sealed[PREPARED_UNITY_EXECUTION_ARGUMENT_KEY]
    assert set(payload) == {"schema", PREPARED_CALLS_KEY, "evidence"}
    assert "callsSha256" not in payload
    assert "evidenceSha256" not in payload
    assert "sealSha256" not in payload

    first = prepared_call(sealed)
    first[1]["nested"]["value"] = 9
    assert prepared_call(sealed) == ("vrc_x", {"nested": {"value": 1}})


def test_invalid_indexes_are_rejected():
    sealed = install_prepared_calls({}, [("vrc_x", {})], {})
    with pytest.raises(ValueError, match="index"):
        prepared_call(sealed, 1)
    with pytest.raises(ValueError, match="index"):
        prepared_call(sealed, True)
    with pytest.raises(ValueError, match="index"):
        prepared_call(sealed, -1)


def test_unknown_seal_or_call_fields_are_rejected():
    sealed = install_prepared_calls({}, [("vrc_x", {})], {})
    sealed[PREPARED_UNITY_EXECUTION_ARGUMENT_KEY]["unknown"] = True
    with pytest.raises(ValueError, match="fields"):
        build_prepared_execution_plan(sealed)

    sealed = install_prepared_calls({}, [("vrc_x", {})], {})
    sealed[PREPARED_UNITY_EXECUTION_ARGUMENT_KEY][PREPARED_CALLS_KEY][0]["unknown"] = True
    with pytest.raises(ValueError, match="fields"):
        build_prepared_execution_plan(sealed)
