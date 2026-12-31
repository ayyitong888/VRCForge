"""Run the common menu placement code against the generated asset fixture."""

from test_generated_authoring_layout import path_harness, run_policy


def test_ensure_existing_name_never_plans_overflow(path_harness):
    result = run_policy(path_harness, "existing")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("PASS ") == 11
