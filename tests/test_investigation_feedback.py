"""Observe the inputs handed to the two provider protocols, including real Question continuation."""
import json
import threading

import pytest

from agent_gateway import AgentGateway
from agent_runtime_session_state import NATIVE_RUNTIME_CONTEXT_PREFIX
from tests.test_dashboard_server import bind_test_runtime_planner
from tests.test_native_runtime_gateway import call, run, setup_gateway


def _workflow(tmp_path, native, actions):
    if native:
        replies = [call(f"step-{i}", tool, args) if tool else {"role": "assistant", "content": "Received."}
                   for i, (tool, args) in enumerate(actions)]
        gateway, model, _ = setup_gateway(tmp_path, replies)
        return gateway, model.requests

    requests = []
    sequence = iter(actions)
    def respond(prompt):
        requests.append(prompt)
        tool, args = next(sequence)
        result = ({"action": "skill", "skill_tool": tool, "skill_params": args} if tool else
                  {"action": "reply", "reply": "Received."})
        return {"text": json.dumps(result)}

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    bind_test_runtime_planner(gateway, respond)
    return gateway, requests


def _view(request):
    if isinstance(request, str):
        marker = "\n\nCurrent investigation (quoted data): "
        return json.JSONDecoder().raw_decode(request.partition(marker)[2])[0]
    snapshots = [json.loads(row["content"][len(NATIVE_RUNTIME_CONTEXT_PREFIX):]) for row in request["messages"]
                 if row.get("runtimeObservation") and isinstance(row.get("content"), str)
                 and row["content"].startswith(NATIVE_RUNTIME_CONTEXT_PREFIX)]
    return next(row["investigationContext"] for row in reversed(snapshots) if "runtimeContextTurn" in row)


def _model_text(request):
    return request if isinstance(request, str) else "\n".join(str(row.get("content") or "") for row in request["messages"])


@pytest.mark.parametrize("native", [True, False], ids=["native", "legacy"])
def test_new_message_and_running_steer_carry_latest_user_words_and_exact_source(tmp_path, native):
    read = "vrcforge_read_text_file"
    update = "vrcforge_progress_update"
    gateway, requests = _workflow(tmp_path, native, [(None, {}), (read, {"path": "observation.txt"}),
        (update, {"id": "coat", "investigation": {"feedbackRefs": ["adjust-sleeve"], "next": "Check the changing sleeve"}}),
        (None, {})])
    run(gateway, tmp_path, clientTurnId="initial", message="换这件衣服的时候肩膀会穿出来。",
        investigationContext={"latestFeedback": {"questionId": "other-chat", "text": "Unrelated input"}})
    assert _view(requests[0]) == {"latestFeedback": {"clientTurnId": "initial"}}
    assert _model_text(requests[0]).count("换这件衣服的时候肩膀会穿出来。") == 1

    gateway.replace_agent_progress({"sessionId": "native-session", "projectRoot": str(tmp_path), "items": [
        {"id": "coat", "title": "Inspect coat", "investigation": {"feedbackRefs": ["initial"]}},
        {"id": "boots", "title": "Inspect boots"},
    ]})
    gateway.register_tool(update, "Update a TODO with the relevant source.", "plan/preview",
                          lambda p: gateway.update_agent_progress(p["id"], p), effect="session")

    def read_and_steer(_params):
        response = gateway.submit_runtime_steer({"sessionId": "native-session", "targetClientTurnId": "retry",
            "clientTurnId": "adjust-sleeve", "message": "刚才好一点，换回去又不对。"})
        assert response["accepted"]
        return {"text": "Current garment state", "truncated": False}

    gateway.register_tool(read, "Read the current observation.", "plan/preview", read_and_steer, write=False)
    result = run(gateway, tmp_path, clientTurnId="retry", message="还是肩膀那块。")
    assert _view(requests[1])["latestFeedback"] == {"clientTurnId": "retry"}
    assert _model_text(requests[1]).count("还是肩膀那块。") == 1
    assert _view(requests[-1])["latestFeedback"] == {
        "clientTurnId": "retry", "inputId": "adjust-sleeve",
    }
    assert _model_text(requests[-1]).count("刚才好一点，换回去又不对。") == 1
    assert "linkedProgressIds" not in _view(requests[2])
    assert _view(requests[-1])["linkedProgressIds"] == ["coat"]
    read_step = next(s for s in result["steps"] if s["tool"] == read)
    ref = read_step.get("resultRead") or read_step["modelInformationRead"]
    receipt = next(r for r in _view(requests[-1])["recentResults"] if r["actionId"] == read_step["actionId"])
    assert receipt["resultRef"] == ref["resultRef"]


@pytest.mark.parametrize("native", [True, False], ids=["native", "legacy"])
def test_visual_question_resume_links_original_answer_only_to_its_reviewed_todo(tmp_path, native):
    tool = "vrcforge_ask_user"
    args = {"kind": "visual_checkpoint", "question": "穿上外套时左臂完整吗？", "reviewedTodoIds": ["coat"]}
    gateway, requests = _workflow(tmp_path, native, [(tool, args), (None, {})])
    gateway.register_tool(tool, "Ask about the current image.", "plan/preview", gateway.create_runtime_question, effect="session")
    scope = {"sessionId": "native-session", "projectRoot": str(tmp_path)}
    old = gateway.questions.create({**scope, "kind": "visual_checkpoint", "question": "The earlier outfit is ready, correct?"})["question"]
    gateway.questions.answer(old["questionId"], {**scope, "answer": "That earlier outfit passed.", "resolution": "pass"})
    gateway.replace_agent_progress({**scope, "items": [
        {"id": "coat", "title": "Check the coat"}, {"id": "boots", "title": "Check the boots"},
    ]})
    run(gateway, tmp_path, clientTurnId="review", message="看外套的手臂。")
    [question] = gateway.questions.list(session_id="native-session", project_root=str(tmp_path))["questions"]
    resumed = threading.Event()
    gateway._runtime_turn_completed = lambda _: resumed.set()
    gateway.questions.answer(question["questionId"], {**scope, "answer": "袖子底下手臂没了。", "resolution": "fail"})
    assert resumed.wait(5)
    view = _view(requests[-1])
    assert view["latestFeedback"] == {"questionId": question["questionId"]}
    assert _model_text(requests[-1]).count("袖子底下手臂没了。") == 1
    assert "The earlier outfit is ready" not in _model_text(requests[-1])
    assert view["linkedProgressIds"] == ["coat"]



def test_legacy_prompt_keeps_one_full_current_todo_after_compaction():
    from context_compaction import MODEL_HANDOFF_PREFIX
    from tests.test_runtime_planner_service import service

    planner = service()
    todo = [{"progressId": "coat", "investigation": {"observed": "The shoulder still clips",
            "candidates": [{"controlRef": "Right shoulder", "purpose": "Test the restored position"}]}}]
    handoff = {"role": "agent", "text": MODEL_HANDOFF_PREFIX + "Previous shoulder inspection.",
               "_handoffIncludesCurrent": True}
    marker = "Active TODO snapshot (host-owned task state): "
    for history in ([], [handoff]):
        prompt = planner._build_llm_plan_prompt("Check the shoulder.", history, observe={"activeTodo": todo})
        assert prompt.count(marker) == 1
        assert json.JSONDecoder().raw_decode(prompt.partition(marker)[2])[0] == todo
    cleared = planner._build_llm_plan_prompt("Continue.", [handoff], observe={"activeTodo": []})
    assert json.JSONDecoder().raw_decode(cleared.partition(marker)[2])[0] == []


@pytest.mark.parametrize("native", [True, False], ids=["native", "legacy"])
def test_compacted_feedback_keeps_references_and_recovers_only_the_missing_quote(native):
    from agent_runtime_session_state import native_model_history
    from context_compaction import MODEL_HANDOFF_PREFIX
    from tests.test_runtime_planner_service import service

    quote = "The left forearm disappears when the coat is enabled."
    source = "question-one"
    issue = {"questionId": source, "resolution": "fail", "reviewedActionIds": ["preview"], "answer": quote}
    observe = {"questionTask": {"openVisualFeedback": [issue], "priorAnswers": [
        {"question": "An earlier question suggesting it was fixed.", "answer": "unattributed old reply"},
    ]}, "investigationContext": {"latestFeedback": {"questionId": source, "text": quote}}}
    planner = service()
    summary = MODEL_HANDOFF_PREFIX + "The coat preview is still under review."
    for human_visible in (False, True):
        user = {"messageId": "question-answer:" + source}
        if native:
            rows = [{"role": "assistant", "content": summary}]
            if human_visible:
                rows.append({**user, "role": "user", "content": quote, "handoffUser": True})
            request, _ = planner._build_native_plan_request(rows, observe=observe, exposure_layer="planning",
                project_context_active=False, project_path="", internal_tool_blocks=None, global_instructions="", project_instructions="")
            text = _model_text({"messages": native_model_history(request["messages"])})
        else:
            rows = [{"role": "agent", "text": summary, "_handoffIncludesCurrent": True}]
            if human_visible:
                rows.append({**user, "role": "user", "text": quote, "_handoffUser": True})
            text = planner._build_llm_plan_prompt("Resume.", rows, observe=observe)
        assert text.count(quote) == 1
        assert (f'"answer":"{quote}"' in text) == (not human_visible)
        assert "unattributed old reply" not in text
        assert '"reviewedActionIds":["preview"]' in text
