import asyncio
import json

import pytest

from diagnostic_dreaming import PLAN_SCHEMA, REVIEW_SCHEMA, diagnostic_mechanism, method_cases
from memory_consolidation_sources import project_observation, project_scope_key
from memory_review_provider import MemoryReviewProviderError, invoke_memory_provider
from tests.test_memory_review_dashboard import memory_review_dashboard
from tests.test_memory_review_provider_adapter import _settings
from vrchat_blendshape_agent import LlmPlanResponse


def apply_receipt(previous, current):
    return {"effect": "write", "status": "done", "observation": project_observation({
        "avatarPath": "Avatar", "appliedCount": 1,
        "applied": [{"rendererPath": "Avatar/PrivateSleeve", "blendshapeName": "PrivateFit",
                     "previousWeight": previous, "targetWeight": current, "currentWeight": current}],
        "inMemoryReadback": True, "readbackVerified": True, "persistedReadback": False})}


def case(store, root, source_id, revision="1", origin=None):
    receipts = [apply_receipt(80, 65), apply_receipt(65, 25)]
    return store.upsert_diagnostic_experience(str(root), {
        "sourceRefs": [{"sourceType": "investigation_record", "sourceId": source_id, "sourceRevision": revision,
                        "sourceDigest": "a" * 64}], "scopeKey": project_scope_key(str(root)),
        "originGroup": origin or source_id, "appliesWhen": "Private project appearance preference.", "usefulCheck": "PrivateSleeve",
        "observation": "Changed to 25.", "resolution": "Inspect private package.",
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
        for private in ("Private", "private-", "Avatar/", "65", "25", str(env.project), cases[0]["experienceId"]):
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
    records = [{"experienceId": i, "revision": "v", "originGroup": i, "mechanism": mechanism} for i in ("one", "two")]
    assert not method_cases(records)[0]
    for row in records:
        row["mechanism"] = diagnostic_mechanism([apply_receipt(80, 65), apply_receipt(65, 25)])
    assert records[0]["mechanism"]["relations"] == ["same_property_changed"]
    operation = records[0]["mechanism"]["operations"][0]
    assert operation["readbackVerified"] is True and operation["persistedReadback"] is False
    assert len(method_cases([records[0], {**records[1], "originGroup": "one"}])[0]) == 1
    cases, _ = method_cases(records)
    assert {"readbackVerified=true", "persistedReadback=false"} <= set(cases[0]["condition"])
    payload = {"schema": PLAN_SCHEMA, "phase": "organize", "tools": [], "cases": cases}
    with pytest.raises(MemoryReviewProviderError):
        invoke_memory_provider(_settings(), {**payload, "projectRoot": "private"}, token_cap=100,
                               request=lambda *_: pytest.fail("Private input escaped"))
    bad = {**proposal(cases), "condition": "Use Avatar/PrivateSleeve at 80."}
    with pytest.raises(MemoryReviewProviderError):
        invoke_memory_provider(_settings(), payload, token_cap=100,
            request=lambda *_: LlmPlanResponse(text=json.dumps({"methods": [bad]}), reasoning={}, usage={}))


@pytest.mark.parametrize("budget", ["enough", "insufficient", "second_pass_exceeds", "multiple_proposals"])
def test_method_budget_covers_both_serialized_requests_and_charges(memory_review_dashboard, budget):
    env = memory_review_dashboard
    host = env.host
    cap = 1400 if budget == "multiple_proposals" else 1000
    config = {"mode": "bounded_background", "scope": "project", "projectRoot": str(env.project),
              "inputCharCap": cap, "tokenCap": 1024, "costCapUsd": 0.05 if budget == "insufficient" else 0.1,
              "inputCostPerMillionUsd": 1.0, "outputCostPerMillionUsd": 10.0, "expectedRevision": 0}
    configured = env.client.post("/api/app/agent/memory/review/config", json=config)
    assert configured.status_code == 200, configured.text
    for source in ("first", "second", "third", "fourth"):
        case(host.service.accepted_store, env.project, source)
    sent, counts = [], []

    def transport(settings, text):
        payload = json.loads(text)
        sent.append((payload["phase"], len(text)))
        charge = {"prompt_tokens": 33, "completion_tokens": 12} if len(sent) == 1 else {
            "costUsd": 0.1 if budget == "second_pass_exceeds" else 0.01}
        cases = payload["cases"]
        if budget == "multiple_proposals":
            # The first pass can suggest several whole, valid groups. Only complete
            # proposals that fit cross the actual second provider boundary.
            assert len(cases) == 3
            candidates = [proposal(cases[:2]), proposal(cases[1:]), proposal(cases)]
            if payload["phase"] == "review":
                assert payload["proposal"] == candidates[:1]
                candidates = payload["proposal"]
            counts.append(len(candidates))
        else:
            candidates = [proposal(cases)]
        return LlmPlanResponse(text=json.dumps({"methods": candidates}), reasoning={}, usage=charge)

    env.provider["call"] = lambda settings, payload, token_cap: invoke_memory_provider(
        settings, payload, token_cap=token_cap, request=transport)

    async def run():
        assert await host.schedule_due_background(lambda: "")
        return await host._background_task

    result = asyncio.run(run())
    stored = host.service.accepted_store.list_diagnostic_records(str(env.project), kind="diagnostic_method")
    if budget == "insufficient":
        assert not sent and not stored and result["reason"] == "monetary_cap"
    else:
        assert [phase for phase, size in sent] == ["organize", "review"]
        assert all(size <= cap for phase, size in sent) and sent[0][1] < sent[1][1]
        if budget == "second_pass_exceeds":
            assert not stored
        else:
            assert result["methodCount"] == len(stored) == 1
            assert result["usage"]["costUsd"] == pytest.approx(0.010153)
            assert result["usage"]["attempts"] == 1
            if budget == "multiple_proposals":
                assert counts == [3, 1]
