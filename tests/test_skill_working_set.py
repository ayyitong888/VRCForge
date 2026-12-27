import json
from unittest.mock import Mock

from agent_runtime_session_state import NATIVE_RUNTIME_CONTEXT_PREFIX, native_runtime_observation
from backend.agent.turns import TurnEngine
from backend.context.instructions import project_provider_history
from backend.context.native import persistent_knowledge_view
from backend.context.knowledge import KnowledgeContext, scope_skill_receipts
from responses_native_protocol import build_responses_input
from tests.test_native_context_compaction import fixture


def test_current_read_sources_skip_unrelated_package_verification(tmp_path, monkeypatch):
    from backend.host import composition
    from backend.skills.catalog import PROJECTED_SKILL_STATE_NAME, PROJECTED_SKILL_STATE_SCHEMA
    from skill_packages import REGISTRY_SCHEMA, SkillPackageService
    from tests.test_external_installed_skill_registry import isolated_installed_skill_gateway, write_installed_skill

    with isolated_installed_skill_gateway(tmp_path):
        gateway = composition.AGENT_GATEWAY
        skill = write_installed_skill(tmp_path, "current-guide")
        write_installed_skill(tmp_path, "disabled-guide", enabled=False)
        package_id = "com.example.guide"
        (skill / PROJECTED_SKILL_STATE_NAME).write_text(json.dumps({
            "schema": PROJECTED_SKILL_STATE_SCHEMA, "packageId": package_id, "enabled": True,
        }), encoding="utf-8")
        store = tmp_path / "skill-packages"
        store.mkdir()
        (store / "registry.json").write_text(json.dumps({"schema": REGISTRY_SCHEMA, "skills": {
            package_id: {"enabled": True, "version": "2"},
            "com.example.other": {"enabled": True, "version": "1"},
        }}), encoding="utf-8")
        def unexpected_verification(*args, **kwargs):
            raise AssertionError("Working-set lookup entered full package verification")
        monkeypatch.setattr(SkillPackageService, "_validate_registry_entry", unexpected_verification)
        current = {"name": "current-guide", "file": "SKILL.md", "version": "2"}
        sources = [current, {**current, "version": "1"}, {**current, "name": "disabled-guide", "version": None}]
        assert gateway.project_knowledge("").current_sources(sources) == [current]


def test_current_source_lookup_failure_preserves_read_receipt_and_marks_unknown():
    service = KnowledgeContext(lambda: (), installed_catalog=Mock(side_effect=OSError("directory unavailable")))
    read = {"name": "guide", "file": "SKILL.md", "version": "1"}
    step = {"tool": "vrcforge_read_installed_skill", "result": {"ok": True, **read, "instructions": "known body"}}
    work, _ = TurnEngine._runtime_related_knowledge(Mock(), service, "", [], [step], {}, None)
    assert work["sources"] == [read]
    assert any(item["status"] == "unknown" for item in work["diagnostics"])


def test_known_blocker_does_not_select_an_installed_body_or_call_another_model():
    def entries():
        return [{"name": "fitting", "file": "SKILL.md", "title": "fitting", "scope": "fitting",
                 "version": "1", "contents": {"SKILL.md": "private detail"}}]

    owner = Mock()
    owner.runtime_planner.select_knowledge.return_value = {"name": "fitting"}
    failed = {"tool": "probe", "actionId": "a", "status": "failed", "error": "fitting"}
    result = TurnEngine._runtime_related_knowledge(owner, KnowledgeContext(entries), "fitting", [], [failed],
                                                 {}, None)
    assert not result[0].get("deliveries")
    owner.runtime_planner.select_knowledge.assert_not_called()


def test_reported_effect_does_not_inject_unverified_methods_or_cases_in_sdk():
    method = {"kind": "diagnostic_method", "memoryId": "method", "revision": "2",
              "condition": "unexpected interpolation", "check": "sample during the transition",
              "distinguishingObservation": "compare the observed value before and after",
              "sourceExperienceRefs": ["case-a", "case-b"]}
    case = {"kind": "diagnostic_experience", "memoryId": "case-a", "revision": "1",
            "appliesWhen": "unexpected interpolation", "usefulCheck": "sample the transition",
            "observation": "an earlier measurement", "resolution": "PRIVATE PRIOR CHOICE",
            "sourceRefs": ["earlier-run"]}
    service = KnowledgeContext(lambda: [], historical_records=lambda: [case, method])
    question = {"currentQuestion": "What changed?", "lastAttempt": {"effect": "unexpected interpolation"}}
    view, _ = TurnEngine._runtime_related_knowledge(Mock(), service, "", [question], [], {}, None)
    snapshot = native_runtime_observation(NATIVE_RUNTIME_CONTEXT_PREFIX + json.dumps({"relatedContext": view}))
    _, planner, _, _ = fixture(prior=False, limit=32000)
    wire = build_responses_input(project_provider_history(planner.turn_scope.metadata, [snapshot], related_context=view))
    text = json.dumps(wire)
    assert "historicalClues" not in view
    assert not any(method[field] in text for field in ("condition", "check", "distinguishingObservation"))
    assert "case-a" not in text and "PRIVATE PRIOR CHOICE" not in text


def test_range_changes_append_selection_without_rewriting_previous_bodies():
    _, planner, _, _ = fixture(prior=False, limit=32000)

    def page(version, start, body):
        return {"name": "stitching", "file": "references/seams.md", "version": version, "start": start,
                "end": start + len(body), "totalChars": 12, "text": body}

    def context(pages):
        return {"sources": [{k: pages[0][k] for k in ("name", "file", "version")}], "deliveries": pages}

    def slot(pages):
        return native_runtime_observation(NATIVE_RUNTIME_CONTEXT_PREFIX + json.dumps({"relatedContext": context(pages)}))

    current = page("2", 0, "abcdefghijkl")
    history = [slot([page("1", 0, "DEPRECATED!!")]), slot([page("2", 0, "abcdef")]),
               slot([page("2", 6, "ghijkl")]), {"role": "user", "content": "Inspect the seam."}]
    original = json.dumps(history)

    def sent(messages):
        return build_responses_input(project_provider_history(planner.turn_scope.metadata, messages))

    initial = sent(history)
    assert all(json.dumps(initial).count(text) == 1 for text in ("DEPRECATED!!", "abcdef", "ghijkl"))
    assert json.dumps(history) == original
    for selected in (current, page("2", 3, "defghi"), page("1", 0, "DEPRECATED!!")):
        need = context([selected])
        change = persistent_knowledge_view(need, history)
        assert change["selectedRanges"] == [{k: selected[k] for k in ("name", "file", "version", "start", "end")}]
        assert "deliveries" not in change
        history.append(native_runtime_observation(NATIVE_RUNTIME_CONTEXT_PREFIX + json.dumps({"relatedContext": change})))
        assert not persistent_knowledge_view(need, history)
        assert sent(history)[:-1] == initial
        initial = sent(history)
    assert persistent_knowledge_view({"sources": []}, history) == {"sources": [], "selectedRanges": []}


def test_explicit_reads_follow_current_installation_and_keep_recoverable_paired_receipts():
    owner = Mock()
    versions = {"guide": "1"}
    service = KnowledgeContext(lambda: (), installed_catalog=lambda names: versions)
    read = {"ok": True, "name": "guide", "file": "references/work.md", "version": "1", "content": "first body"}
    step = {"tool": "vrcforge_read_installed_skill", "result": read, "actionId": "a"}
    work, _ = TurnEngine._runtime_related_knowledge(owner, service, "check", [], [step], {}, None)

    def receipt(call_id):
        obs = {"observation": "", "runtimeTool": step["tool"], "installedSkillRead": read}
        return {"role": "tool", "tool_call_id": call_id, "content": json.dumps({"observations": [obs]})}

    original = [receipt("call_first"), receipt("call_repeated")]
    read["content"] = "changed body"
    original.append(receipt("call_changed"))
    sent = list(original)
    scope_skill_receipts(sent)
    assert sent[0] == original[0] and sent[2] == original[2]
    assert "first body" not in sent[1]["content"]
    assert sent[1]["tool_call_id"] == "call_repeated"
    assert json.loads(sent[1]["content"])["observations"][0]["sameReadAs"] == {"receiptId": "call_first"}
    versions["guide"] = "2"
    work, _ = TurnEngine._runtime_related_knowledge(owner, service, "check", [], [], work, None)
    assert work["sources"] == []
    assert "first body" in original[1]["content"]
    retained = original[1:]
    scope_skill_receipts(retained)
    assert retained == original[1:]  # The first copy was compacted away.
