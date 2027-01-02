"""An explicit user request belongs to one check, never to every check on its card."""
from contextlib import contextmanager
import json

import pytest

from backend.tasks.progress import ProgressEvidence, ProgressTurn
from backend.tools.contracts import AgentGatewayError
from tests.test_native_runtime_gateway import call, run, setup_gateway
from tests.test_removed_completion_checks import MILESTONE, row, tool_check
from tests.test_todo_lean_and_readonly import SCOPE, _domain, _seed


@contextmanager
def user_input(domain, text, source="turn-one", scope=SCOPE):
    turn = ProgressTurn(scope["sessionId"], scope["projectRoot"], "", None, (), user_inputs=((source, text),))
    token = domain.turn.set(turn)
    try:
        yield
    finally:
        domain.turn.reset(token)


def test_model_and_unattributed_checks_can_be_revised_without_inventing_user_approval(tmp_path):
    d = _domain(tmp_path)
    _seed(d, [row("a", [tool_check("old"), MILESTONE])])
    result = d.update("a", {**SCOPE, "completionChecks": [tool_check("new")]}, ProgressEvidence())
    assert [r["checkIndex"] for r in result["removedCompletionChecks"]] == [0, 1]
    with pytest.raises(AgentGatewayError, match="unverified completionChecks"):
        d.update("a", {**SCOPE, "status": "completed"}, ProgressEvidence())
    result = d.update("a", {**SCOPE, "completionChecks": []}, ProgressEvidence())
    assert result["readbackVerified"] and result["progress"]["completionEvidence"] == {}
    assert _domain(tmp_path).find("a", SCOPE)["completionChecks"] == []


def test_verified_user_check_cannot_be_cleared_with_explicit_empty_checks(tmp_path):
    domain = _domain(tmp_path)
    with user_input(domain, "Inspect the eye"):
        _seed(domain, [row("a", [{**tool_check("eye"), "userQuote": "Inspect the eye"}])])
    domain.advance(*SCOPE.values(), [{"id": "verified-receipt", "tool": "fixture_read",
                                      "arguments": {}, "result": {"value": "eye"}}])
    replacement = {**SCOPE, "items": [row("a", [])]}
    with pytest.raises(AgentGatewayError, match="verified user completionChecks"):
        domain.replace(replacement, ProgressEvidence())
    assert domain.find("a", SCOPE)["completionEvidence"] == {"0": "verified-receipt"}
    with user_input(domain, "Withdraw the eye check", "new-turn"):
        change = {"progressId": "a", "checkIndex": 0, "quote": "Withdraw the eye check"}
        result = domain.replace({**replacement, "scopeChanges": [change]}, ProgressEvidence())
    assert result["removedCompletionChecks"][0]["scopeChange"]["inputId"] == "new-turn"


def test_per_check_origins_follow_reorder_and_move_but_not_siblings(tmp_path):
    d = _domain(tmp_path)
    user, extra = tool_check("user"), tool_check("extra")
    with user_input(d, "请确认左眼"):
        _seed(d, [{**row("a", [{**user, "userQuote": "确认左眼"}, extra]), "owner": "agent"}])
    result = d.update("a", {**SCOPE, "completionChecks": [extra, user]}, ProgressEvidence())
    assert result["progress"]["completionCheckSources"]["1"]["quote"] == "确认左眼"
    d.update("a", {**SCOPE, "completionChecks": [user]}, ProgressEvidence())
    d.replace({**SCOPE, "items": [row("b", [user])]}, ProgressEvidence())
    d = _domain(tmp_path)
    assert d.find("b", SCOPE)["completionCheckSources"]["0"]["inputId"] == "turn-one"
    with pytest.raises(AgentGatewayError, match="unverified completionChecks"):
        d.delete("b", SCOPE)
    with pytest.raises(AgentGatewayError):
        d.update("b", {**SCOPE, "completionCheckSources": {}}, ProgressEvidence())


def test_exact_user_amendment_is_scoped_to_the_old_slot_and_reprotects_its_replacement(tmp_path):
    d = _domain(tmp_path)
    old, new = tool_check("left"), tool_check("right")
    with user_input(d, "检查左眼和脸型"):
        _seed(d, [row("a", [{**old, "userQuote": "左眼"}, {**MILESTONE, "userQuote": "脸型"}])])
    change = {"checkIndex": 0, "quote": "改查右眼", "replacementIndex": 1}
    with user_input(d, "左眼改查右眼。", "turn-two"):
        result = d.update("a", {**SCOPE, "completionChecks": [MILESTONE, new],
                                "scopeChanges": [change]}, ProgressEvidence())
        removed, = result["removedCompletionChecks"]
        assert removed["check"] == old and removed["scopeChange"]["quote"] == "改查右眼"
        assert removed["scopeChange"]["inputId"] == "turn-two" and not removed["evidenceRef"]
        assert result["progress"]["completionEvidence"] == {}
        assert result["progress"]["completionCheckSources"]["1"]["quote"] == "改查右眼"
    d = _domain(tmp_path)
    with user_input(d, "这次不用检查脸型。", "turn-three"):
        with pytest.raises(AgentGatewayError):
            d.replace({**SCOPE, "items": [], "scopeChanges": [
                {"progressId": "a", "checkIndex": 0, "quote": "不用检查脸型"}]}, ProgressEvidence())
        assert len(d.find("a", SCOPE)["completionChecks"]) == 2
        result = d.replace({**SCOPE, "items": [row("a", [new])], "scopeChanges": [
            {"progressId": "a", "checkIndex": 0, "quote": "不用检查脸型"}]}, ProgressEvidence())
        assert result["removedCompletionChecks"][0]["check"] == MILESTONE
    with pytest.raises(AgentGatewayError):
        d.replace({**SCOPE, "items": []}, ProgressEvidence())
    with user_input(d, "右眼也撤销", "turn-four"):
        receipt = d.delete("a", {**SCOPE, "scopeChanges": [{"checkIndex": 0, "quote": "右眼也撤销"}]})
        assert receipt["readbackVerified"] and receipt["removedCompletionChecks"][0]["check"] == new


def test_forged_stale_or_foreign_quotes_cannot_authorize_changes(tmp_path):
    d = _domain(tmp_path)
    quote = "检查左眼"
    check = {**tool_check(1), "userQuote": quote}
    with pytest.raises(AgentGatewayError):
        _seed(d, [row("a", [check])])
    with user_input(d, quote):
        _seed(d, [row("a", [check])])
    before = d.log_path.read_bytes()
    for text, source, scope, cited in [
        (quote, "turn-one", SCOPE, quote), ("保留", "second", SCOPE, "撤销"),
        ("撤销", "third", {**SCOPE, "sessionId": "other"}, "撤销"),
        ("撤销", "fourth", {**SCOPE, "projectRoot": "other"}, "撤销"),
        ("撤销", "fifth", SCOPE, " "),
    ]:
        with user_input(d, text, source, scope), pytest.raises(AgentGatewayError):
            d.delete("a", {**SCOPE, "scopeChanges": [{"checkIndex": 0, "quote": cited}]})
    assert d.log_path.read_bytes() == before


def test_exact_handoff_quote_only_binds_the_linked_check_and_can_be_withdrawn(tmp_path):
    d = _domain(tmp_path)
    requirement = {"kind": "goal", "userRequirement": True, "text": "请确认外观",
                   "evidence": [{"type": "message", "id": "original-user"}]}
    evidence = ProgressEvidence(graph={"nodes": {"look": requirement}})
    user, own = {**MILESTONE, "userQuote": "确认外观"}, tool_check(12)
    d.replace({**SCOPE, "items": [{**row("a", [own, user]), "requirementIds": ["look"]}]}, evidence)
    changed = d.update("a", {**SCOPE, "completionChecks": [MILESTONE]}, ProgressEvidence())
    assert changed["progress"]["completionCheckSources"] == {"0": {"inputId": "original-user", "quote": "确认外观"}}
    with user_input(d, "撤销外观检查", "latest"):
        result = d.update("a", {**SCOPE, "completionChecks": [], "scopeChanges": [
            {"checkIndex": 0, "quote": "撤销外观检查"}]}, ProgressEvidence())
    assert result["readbackVerified"] and result["removedCompletionChecks"][0]["scopeChange"]["inputId"] == "latest"
    reopened = _domain(tmp_path).find("a", SCOPE)
    assert reopened["completionChecks"] == [] and reopened["completionCheckSources"] == {}
    assert reopened["status"] != "completed"


def test_tool_calls_bind_only_the_authenticated_input_and_return_the_change(tmp_path):
    register = call("register", "vrcforge_progress_replace", {"items": [
        row("a", [{**MILESTONE, "userQuote": "确认外观"}, tool_check("internal")])]})
    clear = {"items": [], "scopeChanges": [{"progressId": "a", "checkIndex": 0, "quote": "取消外观验收"}]}
    done = {"role": "assistant", "content": "Recorded."}
    gateway, model, _ = setup_gateway(tmp_path, [register, done, done])
    gateway.register_tool("vrcforge_progress_replace", "When to use: replace TODOs. When NOT to use: asset writes.",
                          "plan/preview", gateway.progress_writes.replace, effect="session")
    first = run(gateway, tmp_path, message="说明" * 350 + "请确认外观")
    assert first["steps"][0]["result"]["items"][0]["completionCheckSources"]["0"]["quote"] == "确认外观"
    model.replies = iter([call("forged", "vrcforge_progress_replace", clear), done, done])
    denied = run(gateway, tmp_path, clientTurnId="other", message="继续",
                 history=[{"role": "user", "text": "取消外观验收"}])
    assert denied["steps"][0]["status"] == "failed"
    model.replies = iter([call("clear", "vrcforge_progress_replace", clear), done])
    last = run(gateway, tmp_path, clientTurnId="new-scope", message="今天取消外观验收。")
    changes = last["steps"][0]["result"]["removedCompletionChecks"]
    assert len(changes) == 2 and changes[0]["scopeChange"]["quote"] == "取消外观验收"
    assert "scopeChange" not in changes[1]
    sent = [m["content"] for m in model.requests[-1]["messages"] if m.get("tool_call_id") == "clear"]
    assert len(sent) == 1 and "取消外观验收" in json.dumps(json.loads(sent[0]), ensure_ascii=False)


def test_acceptance_records_the_quote_without_creating_any_technical_receipt(tmp_path):
    d = _domain(tmp_path)
    with user_input(d, "确认左眼"):
        _seed(d, [row("a", [tool_check("extra"), {**tool_check("user"), "userQuote": "确认左眼"}, MILESTONE]),
                  row("b", [tool_check("other")])])
    with user_input(d, "通过", "approval"):
        accepted = d.update("a", {**SCOPE, "acceptanceQuote": "通过", "status": "completed"}, ProgressEvidence())["progress"]
        assert accepted["userAcceptance"] == {"inputId": "approval", "quote": "通过"}
        assert not accepted["completionEvidence"]
        assert accepted["status"] != "completed"
        assert not d.find("b", SCOPE)["completionEvidence"]
        second = d.update("b", {**SCOPE, "acceptanceQuote": "通过"}, ProgressEvidence())["progress"]
        assert second["userAcceptance"] == accepted["userAcceptance"]
        with pytest.raises(AgentGatewayError, match="verbatim"):
            d.update("b", {**SCOPE, "acceptanceQuote": "另一套通过"}, ProgressEvidence())
    assert _domain(tmp_path).find("a", SCOPE)["userAcceptance"]["quote"] == "通过"
    with user_input(d, "不通过", "negative"):
        with pytest.raises(AgentGatewayError, match="verbatim"):
            d.update("b", {**SCOPE, "acceptanceQuote": "通过"}, ProgressEvidence())
    with user_input(d, "第二套也通过", "second"):
        result = d.update("b", {**SCOPE, "acceptanceQuote": "第二套也通过"}, ProgressEvidence())
        assert result["progress"]["status"] != "completed"
        assert not result["progress"]["completionEvidence"]


@pytest.mark.parametrize("status", ["pending", "in_progress", "blocked"])
def test_preference_does_not_settle_a_larger_task_without_checks(tmp_path, status):
    domain = _domain(tmp_path)
    _seed(domain, [{"id": "design", "title": "Build and save the layout", "status": status}])
    with user_input(domain, "Use the first layout", "choice"):
        domain.update("design", {**SCOPE, "acceptanceQuote": "Use the first layout"}, ProgressEvidence())
    stored = _domain(tmp_path).find("design", SCOPE)
    assert stored["status"] == status
    assert stored["userAcceptance"]["inputId"] == "choice" and not stored.get("completionEvidence")


def test_user_accepted_progress_survives_both_handoff_views_without_technical_evidence(tmp_path):
    from agent_handoff_sources import handoff_todo_source, index_todos
    from backend.tasks.todo_gates import project_lean_active_todo

    domain = _domain(tmp_path)
    _seed(domain, [row("appearance", [])])
    with user_input(domain, "保留这版外观", "visual-choice"):
        domain.update("appearance", {**SCOPE, "status": "completed", "acceptanceQuote": "保留这版外观"}, ProgressEvidence())
    ledger = _domain(tmp_path).model_context(SCOPE["sessionId"], SCOPE["projectRoot"])["activeTodo"]
    lean = project_lean_active_todo(ledger)
    assert lean[0]["status"] == "completed" and not lean[0]["evidence"]
    assert lean[0]["userAcceptance"]["inputId"] == "visual-choice"
    for items in (ledger, lean):
        for narrative in (False, True):
            [item] = handoff_todo_source(index_todos(items), native_narrative=narrative)
            assert item["userAcceptance"]["inputId"] == "visual-choice"
            assert item["status"] == "completed" and not item["evidence"]


def test_choice_keeps_its_question_and_can_be_unlinked_without_rewriting_the_answer(tmp_path):
    from backend.tasks.todo_gates import project_lean_active_todo

    d = _domain(tmp_path)
    _seed(d, [{"id": "fit", "title": "Fit and preview", "status": "in_progress"}])
    question = {"questionId": "q", "question": "Which view fits?", "status": "answered", "answer": "Second only"}
    facts = ProgressEvidence(questions={"q": question})
    with user_input(d, "Second only", "q"):
        result = d.update("fit", {**SCOPE, "acceptanceQuote": "Second only", "acceptanceScope": "stable view"}, facts)
    accepted = result["progress"]["userAcceptance"]
    assert accepted["question"] == question["question"] and accepted["inputId"] == "q"
    assert accepted["quote"] == question["answer"] and accepted["scope"] == "stable view"
    assert project_lean_active_todo([result["progress"]])[0]["userAcceptance"]["scope"] == "stable view"
    with user_input(d, "Review the transition instead"):
        cleared = d.update("fit", {**SCOPE, "acceptanceQuote": None}, facts)
        assert cleared["readbackVerified"] and not _domain(tmp_path).find("fit", SCOPE).get("userAcceptance")
        with pytest.raises(AgentGatewayError):
            d.update("fit", {**SCOPE, "acceptanceQuote": "Both", "acceptanceInputId": "q"}, facts)
        replay = d.update("fit", {**SCOPE, "acceptanceQuote": "user: Second only", "acceptanceInputId": "q"}, facts)
    assert replay["progress"]["status"] == "in_progress"
    assert replay["progress"]["userAcceptance"]["quote"] == question["answer"]
    assert accepted["scope"] == "stable view" and question["answer"] == "Second only"


def test_new_repair_links_are_independent_of_status_and_do_not_follow_a_reused_id(tmp_path):
    from agent_handoff_sources import handoff_todo_source, index_todos
    from backend.tasks.todo_gates import project_lean_active_todo

    d = _domain(tmp_path)
    links = [{"relation": "belongs_to", "progressId": "fit"}, {"relation": "depends_on", "progressId": "import"},
             {"relation": "related_to", "progressId": "photo"}]
    items = [{"id": "repair", "title": "Repair the cuff", "todoLinks": links},
             {"id": "fit", "title": "Fit", "status": "completed"},
             {"id": "import", "title": "Import", "status": "completed"}, {"id": "photo", "title": "Preview"}]
    _seed(d, items)
    d = _domain(tmp_path)
    observed = d.model_context(SCOPE["sessionId"], SCOPE["projectRoot"])["activeTodo"]
    for source in (observed, project_lean_active_todo(observed)):
        view = list(handoff_todo_source(index_todos(source), native_narrative=True))
        assert view[0]["todoLinks"] == links and view[0]["status"] == "pending"
    d.update("repair", {**SCOPE, "status": "in_progress"}, ProgressEvidence())
    assert d.find("fit", SCOPE)["status"] == "completed" and d.find("photo", SCOPE)["status"] == "pending"
    with pytest.raises(AgentGatewayError):
        d.update("repair", {**SCOPE, "todoLinks": [{"progressId": "outside", "relation": "belongs_to"}]}, ProgressEvidence())
    d.replace({**SCOPE, "items": [{"id": "repair", "title": "Repair"}, *items[1:3]]}, ProgressEvidence())
    d.replace({**SCOPE, "items": [{"id": "repair", "title": "Repair"}, *items[1:]]}, ProgressEvidence())
    assert [link["progressId"] for link in d.find("repair", SCOPE)["todoLinks"]] == ["fit", "import"]
    assert d.update("repair", {**SCOPE, "todoLinks": []}, ProgressEvidence())["progress"]["todoLinks"] == []


def test_reopening_a_checked_item_returns_only_that_instance_to_the_current_task(tmp_path):
    from backend.agent.todo_gate_hooks import unfinished_task_todos

    d = _domain(tmp_path)
    d.turn.set(ProgressTurn(SCOPE["sessionId"], SCOPE["projectRoot"], "", None, (), task_id="original"))
    _seed(d, [row("piece", [tool_check("fit")]), {"id": "other", "title": "Other", "status": "completed"}])
    d.advance(SCOPE["sessionId"], SCOPE["projectRoot"], [
        {"id": "read-fit", "tool": "fixture_read", "arguments": {}, "result": {"value": "fit"}},
    ])
    before = d.find("piece", SCOPE)
    assert before["status"] == "completed"
    d = _domain(tmp_path)
    d.turn.set(ProgressTurn(SCOPE["sessionId"], SCOPE["projectRoot"], "", None, (), task_id="repair"))
    d.update("piece", {**SCOPE, "status": "in_progress"}, ProgressEvidence())
    after = _domain(tmp_path).find("piece", SCOPE)
    assert after["status"] == "in_progress" and after["completionEvidence"] == before["completionEvidence"]
    assert after["instanceId"] == before["instanceId"]
    assert after["ownerTaskId"] == "repair" and d.find("other", SCOPE)["ownerTaskId"] == "original"
    active = d.model_context(SCOPE["sessionId"], SCOPE["projectRoot"])["activeTodo"]
    for task_id in ("original", "repair"):
        unfinished = unfinished_task_todos({"task": {"taskId": task_id}}, active,
                                           resumed=False, substantive_progress=True, claim={"satisfied": True})
        assert [item["progressId"] for item in unfinished] == (["piece"] if task_id == "repair" else [])
    d.update("piece", {**SCOPE, "summary": "Report the issue"}, ProgressEvidence())
    assert d.find("piece", SCOPE)["status"] == "in_progress"
    assert d.update("piece", {**SCOPE, "status": "completed"}, ProgressEvidence())["progress"]["status"] == "completed"


def test_scoped_answer_can_be_referenced_after_another_turn_then_revoked_through_tools(tmp_path):
    scope = {"sessionId": "native-session", "projectRoot": str(tmp_path)}
    gateway, model, _ = setup_gateway(tmp_path, [])
    writes = gateway.progress_writes
    writes.replace({**scope, "items": [{"id": "fit", "title": "Adjust outfit"}]})
    gateway.register_tool("vrcforge_progress_update", "When to use: revise a TODO. When NOT to use: asset changes.",
                          "plan/preview", lambda args: writes.update(args["progressId"], args), effect="session")

    def answered(session):
        current = {**scope, "sessionId": session}
        q = gateway.questions.create({**current, "question": "Which view do you accept?"})["question"]
        gateway.questions.answer(q["questionId"], {**current, "answer": "View two"})
        return q["questionId"]

    owned, other = answered(scope["sessionId"]), answered("unrelated")
    def update(key, fields):
        return call(key, "vrcforge_progress_update", {"progressId": "fit", **fields})

    model.replies = iter([
        update("foreign", {"acceptanceQuote": "View two", "acceptanceInputId": other}),
        update("link", {"acceptanceQuote": "View two", "acceptanceInputId": owned, "acceptanceScope": "front only"}),
        update("clear", {"acceptanceQuote": None}),
        {"role": "assistant", "content": "The incorrect link is cleared."},
        {"role": "assistant", "content": "The incorrect link is cleared."},
    ])
    result = run(gateway, tmp_path, message="Review the previous choice.")
    foreign, linked, cleared = result["steps"][:3]
    assert foreign["status"] == "failed"
    assert linked["result"]["progress"]["userAcceptance"] == {
        "inputId": owned, "questionId": owned, "question": "Which view do you accept?", "quote": "View two", "scope": "front only",
    }
    assert cleared["result"]["readbackVerified"] and not cleared["result"]["progress"].get("userAcceptance")
    assert gateway.questions.get_scoped(owned, session_id=scope["sessionId"], project_root=scope["projectRoot"])["answer"] == "View two"


def test_an_explicit_repair_after_delivery_is_owned_by_the_new_turn_across_restart(tmp_path):
    def status(call_id, value):
        return call(call_id, "vrcforge_progress_update", {"progressId": "piece", "status": value})

    def deliver(key):
        return call(key, "vrcforge_runtime_action", {
            "action": "reply", "reply": key, "completion_claim": {"satisfied": True},
        })

    def start(replies):
        gateway, model, _ = setup_gateway(tmp_path, replies)
        writes = gateway.progress_writes
        for name, handler in (("replace", writes.replace), ("update", lambda args: writes.update(args["progressId"], args))):
            gateway.register_tool("vrcforge_progress_" + name, "When to use: edit tasks. When NOT to use: inspect files.",
                                  "plan/preview", handler, effect="session")
        return gateway, model

    gateway, _ = start([call("finished", "vrcforge_progress_replace", {"items": [
        {"id": "piece", "title": "Fit", "status": "completed"},
        {"id": "eyes", "title": "Eye shape", "status": "completed"}]}), deliver("original")])
    first = run(gateway, tmp_path, message="Fit and adjust the eye shape.")
    assert first["plan"]["reply"] == "original"
    assert first["task"]["status"] == "reported"
    gateway, model = start([status("repair", "in_progress"), deliver("premature"), status("verified", "completed"), deliver("fixed")])
    second = run(gateway, tmp_path, message="Please correct the sleeve.", clientTurnId="repair-turn")
    assert second["plan"]["reply"] == "fixed"
    assert "premature" not in str(second["plan"]["publicMessages"])
    assert len(model.requests) == 4
    scope = {"sessionId": "native-session", "projectRoot": str(tmp_path)}
    assert gateway.progress.find("piece", scope)["ownerTaskId"] == second["task"]["taskId"]
    assert gateway.progress.find("eyes", scope)["ownerTaskId"] == first["task"]["taskId"]
    assert first["task"]["taskId"] != second["task"]["taskId"]
