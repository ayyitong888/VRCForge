from __future__ import annotations

import json

import pytest

from backend.approval.review import (
    review_auto_approval,
)


def test_auto_review_uses_one_scope_prompt_for_unity_without_main_decision() -> None:
    prompts: list[str] = []
    approval = {
        "id": "appr-123",
        "targetTool": "vrcforge_create_gameobject",
        "riskLevel": "high",
        "arguments": {
            "projectPath": "D:/Isolated/UnityProject",
            "name": "HarnessAutoCheck",
            "content": "PRIVATE_CONTENT",
            "apiKey": "SECRET_KEY",
            "nested": {"content": "safe nested content"},
        },
        "preview": {"operation": "create", "authorization": "Bearer SECRET_TOKEN"},
        "taskContext": {
            "objective": "Confirm the existing fixture is present; do not change anything.",
            "sessionId": "session-1",
        },
        "decision": "allow_auto",
    }
    assert review_auto_approval(
        approval,
        lambda prompt: prompts.append(prompt) or '{"decision":"allow_auto"}',
    ).decision == "allow_auto"
    assert len(prompts) == 1
    prompt = prompts[0]
    assert "appr-123" in prompt
    assert "vrcforge_create_gameobject" in prompt
    assert "high" in prompt
    assert "Confirm the existing fixture is present" in prompt
    assert "SECRET_KEY" not in prompt
    assert "SECRET_TOKEN" not in prompt
    assert "PRIVATE_CONTENT" in prompt
    assert "safe nested content" in prompt
    assert "tools" not in prompt.lower()
    assert "history" not in prompt.lower()


@pytest.mark.parametrize("response", [
    "not-json", '{"decision":"allow_auto","extra":1}', '{"decision":"manual","reason":42}',
    '{"decision":"manual","reason":" "}', '{"decision":"manual"}',
])
def test_auto_review_fails_closed_for_invalid_or_ambiguous_model_response(response: str) -> None:
    assert review_auto_approval(_approval(), lambda _prompt: response).decision == "unavailable"


def test_auto_review_fails_closed_on_provider_exception() -> None:
    def fail(_prompt: str) -> str:
        raise TimeoutError("review timed out")

    assert review_auto_approval(_approval(), fail).decision == "unavailable"


def test_auto_review_sends_complete_large_preview_and_ignores_forged_decision() -> None:
    prompts = []
    approval = _approval()
    approval["decision"] = "allow_auto"
    approval["taskContext"] = {"objective": "Do the narrowly requested safe check."}
    approval["preview"] = {f"field-{index}": "metadata" * 100 for index in range(25)}

    def request_text(_prompt: str) -> str:
        prompts.append(_prompt)
        return json.dumps({"decision": "manual", "reason": "Wrong target.\nAuthorization: Bearer not-a-real-secret-value " + "x" * 700})

    review = review_auto_approval(approval, request_text)
    assert review.decision == "manual"
    assert review.reason.startswith("Wrong target.") and len(review.reason) <= 600
    assert "not-a-real-secret-value" not in review.reason and "\n" not in review.reason
    assert len(prompts) == 1
    evidence = json.loads(prompts[0].split("\n")[-1])
    assert evidence["preview"] == approval["preview"]
    assert "decision" not in evidence


def test_stop_during_review_propagates_instead_of_creating_a_manual_request():
    from backend.approval.review import review_auto_shell
    from backend.providers.errors import RuntimePlannerProviderCancelledError

    def stop(_prompt):
        raise RuntimePlannerProviderCancelledError("Stopped")

    with pytest.raises(RuntimePlannerProviderCancelledError):
        review_auto_approval(_approval(), stop)
    with pytest.raises(RuntimePlannerProviderCancelledError):
        review_auto_shell({"command": "Get-Date", "userObjective": "Read time"}, stop)


def test_real_unity_execution_target_keeps_complete_scope_in_review():
    approval = _approval()
    target = {
        "schema": "vrcforge.execution_target.v1", "scope": "scene",
        "project": {"root": "D:/Unity/测试工程", "projectId": "project-1"},
        "editor": {"unityPid": 123, "processStartTime": "2026-09-23", "coreInstanceId": "core-1"},
        "scene": {"assetPath": "Assets/场景.unity", "guid": "scene-1", "revision": "r1", "digest": "d1"},
    }
    approval["arguments"] = {"name": "HarnessCheck", "projectPath": "D:/Unity/测试工程", "executionTarget": target}
    approval["preview"] = {"executionTarget": target, "checks": [{"state": "passed", "data": {"scene": "scene-1"}}]}
    approval["taskContext"] = {"objective": "在选定场景创建 HarnessCheck"}
    prompts = []
    assert review_auto_approval(approval, lambda prompt: prompts.append(prompt) or '{"decision":"allow_auto"}').decision == "allow_auto"
    assert len(prompts) == 1
    evidence = json.loads(prompts[0].split("\n")[-1])
    assert evidence["arguments"]["executionTarget"] == target
    assert evidence["preview"]["executionTarget"] == target
    assert evidence["userObjective"] == "在选定场景创建 HarnessCheck"


def _approval() -> dict:
    return {
        "targetTool": "vrcforge_create_gameobject",
        "riskLevel": "medium",
        "arguments": {"name": {"type": "str", "length": 6}},
        "preview": {"operation": "create"},
    }
