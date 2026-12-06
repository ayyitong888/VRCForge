import json

import pytest

from agent_gateway import AgentGateway
from external_installed_skill_registry import ExternalInstalledSkillRegistryService
from memory_consolidation_sources import project_scope_key
from runtime_planner_service import PlannerModelResult, _default_memory_rows
from tests.test_investigation_feedback import _workflow
from tests.test_native_context_compaction import runtime_contexts
from tests.test_native_runtime_gateway import run


def experience(root, revision="first", **changes):
    return {"sourceRefs": [{"sourceType": "investigation_record", "sourceId": "todo:coat",
                            "sourceRevision": revision}],
            "scopeKey": project_scope_key(str(root)), "appliesWhen": "换回原穿搭时外观发生变化",
            "usefulCheck": "Compare the binding on Avatar/Coat (Base)/Sleeve.",
            "observation": "The value differed in Assets/Clothes/Coat A.anim.", "resolution": "unresolved",
            **changes}


def test_project_case_survives_restart_but_user_deletion_wins_over_new_revisions(tmp_path):
    def store():
        return AgentGateway(tmp_path / "config.json", tmp_path / "audit").agent_memory_store
    project = str(tmp_path)
    memory = store()
    case = memory.upsert_diagnostic_experience(project, experience(project))
    key = case["experienceId"]
    before = memory.log_path.read_bytes()
    assert store().upsert_diagnostic_experience(project, experience(project))["experienceId"] == key
    assert memory.log_path.read_bytes() == before
    assert [r["memoryId"] for r in memory.list(project_root=project)] == [key]
    assert [r["memoryId"] for r in memory.list_active()] == [key]
    assert not memory.list(project_root=project, default_context_only=True)
    assert not memory.list_diagnostic_records(str(tmp_path / "other"))
    for kind in ("diagnostic_method", "diagnostic_experience"):
        assert _default_memory_rows({"memory": {"items": [{**case, "kind": kind, "scope": "user"}]}}) == ([], [])
    edit = memory.upsert_diagnostic_experience(project, experience(project, "second", observation="Changed after switching."))
    assert edit["experienceId"] == key and store().list_diagnostic_records(project)[0]["revision"] == "second"
    memory.delete(key)
    deleted = memory.log_path.read_bytes()
    memory.retire_diagnostic_experience(project, edit["sourceRefs"][0])
    assert store().upsert_diagnostic_experience(project, experience(project, "third"))["status"] == "deleted"
    assert memory.log_path.read_bytes() == deleted and not memory.list_diagnostic_records(project)


@pytest.mark.parametrize("private", [r"material:C:\private\sample.anim", r"\\server\work\sample", "Open(/volumes/private/sample)",
                                     "Authorization: Bearer synthetic-test-only"])
def test_private_observations_cannot_be_persisted_or_recalled(tmp_path, private):
    memory = AgentGateway(tmp_path / "config.json", tmp_path / "audit").agent_memory_store
    with pytest.raises(ValueError, match="private"):
        memory.upsert_diagnostic_experience(str(tmp_path), experience(tmp_path, observation=private))
    with pytest.raises(ValueError, match="private"):
        memory.upsert_diagnostic_experience(str(tmp_path), experience(tmp_path, evidenceRefs=[private]))
    safe = memory.upsert_diagnostic_experience(str(tmp_path), experience(tmp_path, evidenceRefs=[
        "vrcforge://operation/observe?revision=2", "Assets/Avatar (Base)/Fit.anim"]))
    memory._append_jsonl(memory.log_path, {**safe, "text": private, "observation": private})
    assert not memory.list_active() and not memory.list(project_root=str(tmp_path))
    assert not memory.list_diagnostic_records(str(tmp_path))


@pytest.mark.parametrize("native", [True, False], ids=["native", "legacy"])
def test_new_session_selects_tentative_case_without_installed_skills(tmp_path, monkeypatch, native):
    gateway, requests = _workflow(tmp_path, native, [(None, {})])
    gateway.set_memory_preferences_provider(lambda: {"memoryEnabled": True, "crossSessionEnabled": True})
    legacy_condition = "旧案例想要的体型只用于那次试穿"
    row = gateway.agent_memory_store.upsert_diagnostic_experience(str(tmp_path), experience(
        tmp_path, appliesWhen=legacy_condition, observedTools=["vrcforge_scan_blendshapes"]))
    monkeypatch.setattr(ExternalInstalledSkillRegistryService, "knowledge_sources", lambda self: [])
    intent = "试穿时看着挺好，再换回原来的就怪了。"
    prompts = []
    def choose(prompt):
        prompts.append(prompt)
        return PlannerModelResult(json.dumps({"clueId": row["experienceId"]}))
    monkeypatch.setattr(gateway.runtime_planner._model, "select_knowledge", choose, raising=False)
    assert run(gateway, tmp_path, message=intent)["plan"]["nextStep"] == "done"
    assert len(prompts) == 1 and intent in prompts[0] and row["observation"] not in prompts[0]
    assert legacy_condition not in prompts[0] and "vrcforge_scan_blendshapes" in prompts[0]
    if native:
        view = runtime_contexts(requests[0], "relatedContext")[-1]
    else:
        view = json.JSONDecoder().raw_decode(requests[0].partition("Related sources (quoted reference data): ")[2])[0]
    clue, = view["historicalClues"]
    assert clue["label"] == "可尝试的历史线索" and clue["details"]["observation"] == row["observation"]
    assert clue["sourceRefs"] == row["sourceRefs"]
    # A conflicting observation can send the same work item back to installed guidance.
    docs = gateway.knowledge_context(str(tmp_path)).resolve(
        entries={"fitting": {"name": "fitting", "file": "SKILL.md"}},
        user_intent=row["appliesWhen"], selection={"name": "fitting"}, prior=view)
    assert docs["sources"][0]["name"] == "fitting" and "historicalClues" not in docs
    gateway.set_memory_preferences_provider(lambda: {"memoryEnabled": False})
    assert not gateway.knowledge_context(str(tmp_path)).clue_snapshot()


def test_method_recall_tracks_the_revisions_of_its_source_cases(tmp_path):
    from tests.test_diagnostic_dreaming import case, proposal

    project = str(tmp_path)
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    gateway.set_memory_preferences_provider(lambda: {"memoryEnabled": True, "crossSessionEnabled": True})
    store = gateway.agent_memory_store
    cases = [case(store, project, name) for name in ("first", "second")]
    refs = [{"experienceId": row["experienceId"], "revision": row["revision"]} for row in cases]
    method = store.upsert_diagnostic_method(project, {**proposal([]), "scopeKey": cases[0]["scopeKey"],
                                                     "sourceExperienceRefs": refs})
    service = gateway.knowledge_context(project)
    result = service.resolve(entries={}, selection={"clueId": method["methodId"]}, expand=True)
    selected, = result["historicalClues"]
    assert selected["label"] == "可尝试的历史线索" and selected["details"]["check"] == method["check"]
    assert {r["experienceId"] for r in selected["sourceRefs"]} == {r["experienceId"] for r in refs}
    assert not store.list(default_context_only=True, project_root=project)
    case(store, project, "second", "revised")
    assert method["methodId"] not in service.clue_snapshot()
    assert set(service.clue_snapshot()) == {row["experienceId"] for row in cases}
    store.delete(cases[0]["experienceId"])
    from agent_memory_tools import bind_memory_tool_context, register_memory_tools
    memory_tools = register_memory_tools(gateway, lambda _: None)
    with bind_memory_tool_context(project, "List memory", ()):
        rows = memory_tools.list({})["memories"]
    assert [r["memoryId"] for r in rows] == [cases[1]["experienceId"]]
