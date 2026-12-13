import json

from agent_native_history_store import project_native_binding
from agent_runtime_session_state import NATIVE_RUNTIME_CONTEXT_PREFIX
from general_agent_tools import read_text_file
from tests.test_native_runtime_gateway import call, run, setup_gateway


def live_facts(messages):
    facts = []
    for message in messages:
        content = message.get("content")
        if isinstance(content, str) and content.startswith(NATIVE_RUNTIME_CONTEXT_PREFIX):
            row = json.loads(content[len(NATIVE_RUNTIME_CONTEXT_PREFIX):])
            if "pendingQuestions" in row or "outstandingGoalChecks" in row:
                facts.append(row)
    return facts


def test_native_request_clears_answered_question_and_satisfied_goal_check_by_appending(tmp_path):
    path = tmp_path / "report.txt"
    path.write_text("clearance measured", encoding="utf-8")
    scope = {"sessionId": "native-session", "chatId": "chat", "projectRoot": str(tmp_path)}
    reader = "vrcforge_read_text_file"
    check = {"kind": "readback", "tool": reader, "arguments": {"path": str(path)},
             "result": {"text": "clearance measured"}}

    def answer_then_read(_request):
        gateway.questions.answer(question_id, {**scope, "answer": "Ivory"})
        return call("read-report", reader, {"path": str(path)})

    gateway, model, _ = setup_gateway(tmp_path, [answer_then_read, {"role": "assistant", "content": "Read complete."}])
    gateway.register_tool(reader, "When to use: read. When NOT to use: write.", "read/debug",
                          lambda args: read_text_file(args["path"], allowed_roots=[tmp_path]), write=False)
    for other in ({**scope, "sessionId": "other"}, {**scope, "projectRoot": str(tmp_path.parent)}):
        gateway.questions.create({**other, "question": "Foreign choice?"})
        gateway.goal.create_agent_goal({**other, "title": "Other goal", "sourceMessageId": "other",
                                        "acceptanceChecks": [check]})
    for status in ("paused", "completed", "cancelled"):
        retired = gateway.goal.create_agent_goal({**scope, "title": status, "sourceMessageId": status,
                                                  "acceptanceChecks": [check]})["goal"]
        gateway.goal.update_agent_goal(retired["goalId"], {"status": status})
    question_id = gateway.questions.create({**scope, "question": "Which finish?"})["question"]["questionId"]
    goal_id = gateway.goal.create_agent_goal({**scope, "sourceMessageId": "owner", "title": "Measure clearance",
                                              "acceptanceChecks": [check]})["goal"]["goalId"]
    run(gateway, tmp_path, chatId="chat")
    first, after_read = model.requests
    current, = live_facts(first["messages"])
    assert current["pendingQuestions"]["items"] == [
        {"questionId": question_id, "question": "Which finish?", "status": "pending"}]
    assert current["outstandingGoalChecks"]["items"] == [
        {"goalId": goal_id, "checkIndex": 0, "kind": "readback", "tool": reader,
         "arguments": check["arguments"], "expectedResult": check["result"]}]
    assert gateway.goal.project_goals()[goal_id]["acceptanceReceipts"] == {"0": "read-report"}
    assert after_read["messages"][:len(first["messages"])] == first["messages"]
    previous, cleared = live_facts(after_read["messages"])
    assert previous == current
    assert cleared["pendingQuestions"] is None and cleared["outstandingGoalChecks"] is None
    assert "Foreign choice?" not in json.dumps(after_read["messages"])
    stored = gateway.runtime_sessions.native_conversation(scope["sessionId"], binding=project_native_binding(str(tmp_path)))
    assert live_facts(stored["messages"]) == [current, cleared]


def test_bounded_live_questions_and_goal_check_selectors(tmp_path):
    gateway, model, _ = setup_gateway(tmp_path, [{"role": "assistant", "content": "Understood."}])
    scope = {"sessionId": "native-session", "chatId": "chat", "projectRoot": str(tmp_path)}
    for _ in range(3):
        gateway.questions.create({**scope, "question": "password=fixture-password, " + "q" * 600,
                                  "options": ["first", "second", "third"]})
    check = {"kind": "readback", "tool": "vrcforge_read_text_file", "arguments": {"path": "report.txt"},
             "result": {"text": "x" * 2000}}
    gateway.goal.create_agent_goal({**scope, "sourceMessageId": "owner", "title": "Collect reports",
                                    "acceptanceChecks": [check, {**check, "result": {"token": "fixture-token"}}, check]})
    run(gateway, tmp_path, chatId="chat")
    facts, = live_facts(model.requests[0]["messages"])
    payload = json.dumps(facts, ensure_ascii=False, separators=(",", ":"))
    assert len(payload) < 3000 and "fixture-password" not in payload and "fixture-token" not in payload
    questions = facts["pendingQuestions"]
    assert questions["hasMore"] and all(r["questionTruncated"] and r["omittedOptionCount"] == 1 for r in questions["items"])
    checks = facts["outstandingGoalChecks"]
    assert checks["hasMore"] and [row["expectedResultOmitted"] for row in checks["items"]] == ["length_limit", "credential"]
