import asyncio
import json

import pytest

from diagnostic_dreaming import PLAN_SCHEMA, REVIEW_SCHEMA, diagnostic_mechanism, method_cases
from memory_consolidation_sources import project_scope_key
from memory_review_provider import MemoryReviewProviderError, invoke_memory_provider
from tests.test_memory_review_dashboard import memory_review_dashboard
from tests.test_memory_review_provider_adapter import _settings
from vrchat_blendshape_agent import LlmPlanResponse


def case(store, root, source_id, revision="1"):
    owner = {"rendererPath": "Avatar/PrivateSleeve", "propertyName": "blendShape.PrivateFit"}
    receipts = [{"effect": "write", "status": "done", "observation": {**owner, "readbackVerified": True, "currentWeight": 65}},
                {"effect": "read", "status": "executed", "observation": {**owner, "currentWeight": 80}}]
    return store.upsert_diagnostic_experience(str(root), {
        "sourceRefs": [{"sourceType": "investigation_record", "sourceId": source_id, "sourceRevision": revision,
                        "sourceDigest": "a" * 64}], "scopeKey": project_scope_key(str(root)),
        "originGroup": source_id, "appliesWhen": "Private project appearance preference.", "usefulCheck": "PrivateSleeve",
        "observation": "Changed to 80.", "resolution": "Inspect private package.",
        "mechanism": diagnostic_mechanism(receipts)})


def proposal(cases):
    return {"cases": [r["case"] for r in cases], "condition": "The write operation succeeded.",
            "check": "Compare successive readbacks of the same property.",
            "distinguishingObservation": "The same property had different values on successive observations."}


@pytest.mark.parametrize("behavior", ["accept", "decline", "case_revised", "unsafe_review", "disable"])
def test_case_only_background_schedule_uses_two_scoped_projections(memory_review_dashboard, behavior):
    env = memory_review_dashboard
    host = env.host
    env.configure("bounded_background", scope="project", project_root=str(env.project))
    store = host.service.accepted_store
    cases = [case(store, env.project, source) for source in ("private-A", "private-B")]
    case(store, env.other_project, "other-project")
    assert host.service.due_dreaming()["due"] is False
    received = []

    def provider(settings, payload, token_cap):
        received.append(payload["schema"])
        encoded = json.dumps(payload)
        for private in ("Private", "private-", "Avatar/", "65", "80", str(env.project), cases[0]["experienceId"]):
            assert private not in encoded
        if behavior == "disable" and len(received) == 1:
            host.service.update_config({"crossSessionEnabled": False}, expected_revision=host.service.review_store.snapshot()["revision"])
        if behavior == "case_revised" and len(received) == 2:
            case(store, env.project, "private-A", "2")
        candidates = [] if behavior == "decline" else [proposal(payload["cases"])]
        if behavior == "unsafe_review" and len(received) == 2:
            candidates[0]["check"] = "Set Avatar/PrivateSleeve to 80."
        return invoke_memory_provider(settings, payload, token_cap=token_cap, request=lambda *_:
            LlmPlanResponse(text=json.dumps({"methods": candidates}), reasoning={}, usage={}))

    env.provider["call"] = provider
    async def run():
        assert await host.schedule_due_background(lambda: "")
        return await host._background_task
    result = asyncio.run(run())
    assert received == ([PLAN_SCHEMA] if behavior == "disable" else [PLAN_SCHEMA, REVIEW_SCHEMA])
    methods = store.list_diagnostic_records(str(env.project), kind="diagnostic_method")
    if behavior == "accept":
        assert result["methodCount"] == len(methods) == 1
        assert {r["experienceId"] for r in methods[0]["sourceExperienceRefs"]} == {r["experienceId"] for r in cases}
        assert methods[0]["check"] == proposal([])["check"]
    else:
        assert not methods
    if behavior in ("accept", "decline"):
        assert not host.service.prepare_diagnostic_dreaming(str(env.project))
        assert not host.service.review_store.snapshot()["config"]["lastDreamingAt"]
    if behavior == "case_revised":
        assert result["reason"] == "source_changed" and host.service.prepare_diagnostic_dreaming(str(env.project))
    assert not store.list_diagnostic_records(str(env.other_project), kind="diagnostic_method")


def test_method_provider_rejects_private_input_and_unsupported_output():
    mechanism = diagnostic_mechanism([
        {"effect": "write", "status": "done", "observation": {"rendererPath": "A", "propertyName": "p", "currentWeight": 1}},
        {"effect": "read", "status": "ok", "observation": {"expected": {"rendererPath": "A", "propertyName": "p", "currentWeight": 2}}},
        {"effect": "read", "status": "ok", "observation": {"rendererPath": "B", "propertyName": "p", "currentWeight": 2}}])
    assert mechanism["relations"] == []
    cases, _ = method_cases([{"experienceId": i, "revision": "v", "mechanism": mechanism} for i in ("one", "two")])
    payload = {"schema": PLAN_SCHEMA, "phase": "organize", "tools": [], "cases": cases}
    with pytest.raises(MemoryReviewProviderError):
        invoke_memory_provider(_settings(), {**payload, "projectRoot": "private"}, token_cap=100,
                               request=lambda *_: pytest.fail("Private input escaped"))
    bad = {**proposal(cases), "condition": "Use Avatar/PrivateSleeve at 80."}
    with pytest.raises(MemoryReviewProviderError):
        invoke_memory_provider(_settings(), payload, token_cap=100,
            request=lambda *_: LlmPlanResponse(text=json.dumps({"methods": [bad]}), reasoning={}, usage={}))
