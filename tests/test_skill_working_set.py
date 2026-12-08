import json
from unittest.mock import Mock

from agent_runtime_session_state import NATIVE_RUNTIME_CONTEXT_PREFIX, native_runtime_observation
from backend.agent.turns import TurnEngine
from backend.context.instructions import project_provider_history
from backend.context.knowledge import KnowledgeContext, scope_skill_receipts
from responses_native_protocol import build_responses_input
from tests.test_native_context_compaction import fixture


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


def test_reported_effect_retrieves_method_in_sdk_without_copying_past_case_choices():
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
    assert all(method[field] in text for field in ("condition", "check", "distinguishingObservation"))
    assert "case-a" in text and "PRIVATE PRIOR CHOICE" not in text


def test_only_requested_file_ranges_remain_in_sdk_and_old_history_stays_recoverable():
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

    def sent(need=None):
        wire = build_responses_input(project_provider_history(planner.turn_scope.metadata, history, related_context=need))
        return [page["text"] for row in wire if isinstance(text := row.get("content"), str)
                and text.startswith(NATIVE_RUNTIME_CONTEXT_PREFIX)
                for page in json.loads(text[len(NATIVE_RUNTIME_CONTEXT_PREFIX):]).get("relatedContext", {}).get("deliveries", [])]

    assert sent() == []
    assert "".join(sent(context([current]))) == "abcdefghijkl"
    assert "".join(sent(context([page("2", 3, "defghi")]))) == "defghi"
    assert sent(context([page("1", 0, "DEPRECATED!!")])) == ["DEPRECATED!!"]
    assert json.dumps(history) == original


def test_explicit_reads_follow_current_installation_and_keep_recoverable_paired_receipts():
    owner = Mock()
    versions = [{"name": "guide", "version": "1"}]
    service = KnowledgeContext(lambda: (), installed_catalog=lambda: {"skills": versions})
    read = {"ok": True, "name": "guide", "file": "references/work.md", "version": "1", "content": "first body"}
    step = {"tool": "vrcforge_read_installed_skill", "result": read, "actionId": "a"}
    work, _ = TurnEngine._runtime_related_knowledge(owner, service, "check", [], [step], {}, None)

    def receipt(call_id):
        obs = {"observation": "", "runtimeTool": step["tool"], "installedSkillRead": read}
        return {"role": "tool", "tool_call_id": call_id, "content": json.dumps({"observations": [obs]})}

    original = [receipt("call_first"), receipt("call_repeated")]
    sent = list(original)
    scope_skill_receipts(sent, work["sources"])
    assert "first body" not in sent[0]["content"] and "call_first" in sent[0]["content"]
    assert "first body" in sent[1]["content"]
    versions[0]["version"] = "2"
    work, _ = TurnEngine._runtime_related_knowledge(owner, service, "check", [], [], work, None)
    sent = list(original)
    scope_skill_receipts(sent, work["sources"])
    assert all("first body" not in row["content"] for row in sent)
    assert all("first body" in row["content"] for row in original)
