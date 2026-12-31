from __future__ import annotations

import os
from pathlib import Path

import pytest

from backend.agent.turn_identity import root_client_turn_id
from backend.approval.transactions import AgentApprovalTransactionService
from agent_runtime_turn_identity import (
    MAX_RUNTIME_CLIENT_TURN_ID_LENGTH, continuation_client_turn_id, continuation_identity,
)
from agent_task_loop import AgentTaskLoop, canonical_task_id, prepare_sub_agent_task_continuation
from general_agent_tools import read_text_file
from tests.test_native_runtime_gateway import call, setup_gateway
from tests.test_sub_agent_runtime_integration import _set_mode


def _scoped_read_fixture(home: Path, target: Path, call_id: str = "read-file"):
    gateway, _, _ = setup_gateway(home, [
        call(call_id, "vrcforge_read_text_file", {"path": str(target)}),
        {"role": "assistant", "content": "Finished the read."},
    ])
    roots_seen = []
    results = []

    def read(arguments):
        roots_seen.append(tuple(arguments["_generalAllowedRoots"]))
        result = read_text_file(arguments["path"], allowed_roots=arguments["_generalAllowedRoots"])
        results.append(result["text"])
        return result

    gateway.register_tool("vrcforge_read_text_file", "Read scoped file.", "plan/preview", read, write=False)
    return gateway, roots_seen, results


def _app_params(project: Path, message: str, *, session: str = "fixture-session", client: str = "fixture-turn"):
    params = {"message": message, "sessionId": session, "clientTurnId": client, "projectRoot": str(project)}
    return {**params, "_humanUserMessageSource": {"source": "app_user_message", **params}}


@pytest.mark.skipif(os.name != "nt", reason="explicit local paths use Windows syntax")
@pytest.mark.parametrize("continuation", ["short-user", "question_answered", "sub_agent_finished"])
def test_explicit_read_root_survives_restart_for_exact_session(tmp_path, continuation):
    project = tmp_path / "project"
    project.mkdir()
    source = tmp_path / "external.txt"
    source.write_text("Authorized exact file.", encoding="utf-8")
    unmentioned = tmp_path / "sibling.txt"
    unmentioned.write_text("Sibling must stay outside scope.", encoding="utf-8")
    home = tmp_path / "gateway"
    gateway, _, reads = _scoped_read_fixture(home, source)
    first = gateway.turns.run_turn(_app_params(project, f'Read "{source}"'))
    assert reads == ["Authorized exact file."]

    restarted, roots, restarted_reads = _scoped_read_fixture(home, source, "read-after-restart")
    params = _app_params(project, "Try again.", client="next-turn")
    if continuation == "short-user":
        restarted.turns.run_turn(params)
    else:
        params.pop("_humanUserMessageSource")
        context = {
            "sessionId": first["sessionId"], "turnId": first["turnId"],
            "clientTurnId": first["clientTurnId"], "projectRoot": str(project),
        }
        with restarted.turns.runtime_planner.turn_scope.bind(params):
            restarted.turns.execute(params, task_continuation={"source": continuation, "context": context})
    assert restarted_reads == ["Authorized exact file."]
    assert Path(roots[0][-1]) == source

    sibling_gateway, _, sibling_reads = _scoped_read_fixture(home, unmentioned, "read-sibling")
    sibling_gateway.turns.run_turn(_app_params(project, "Try the sibling.", client="sibling-turn"))
    assert not sibling_reads

    for mode in ("another-session", "external-owner"):
        other_gateway, other_roots, other_reads = _scoped_read_fixture(home, source, mode)
        if mode == "another-session":
            other_gateway.turns.run_turn(_app_params(project, "Try again.", session="new-session"))
        else:
            untrusted = _app_params(project, "Try again.", client="external-turn")
            del untrusted["_humanUserMessageSource"]
            other_gateway.turns.run_turn({**untrusted, "_runtimeExternalAgent": True}, agent_name="external-agent")
        assert Path(source) not in {Path(root) for root in other_roots[0]}
        assert not other_reads

    restarted.runtime_sessions.discard_session(first["sessionId"])
    deleted_gateway, _, deleted_reads = _scoped_read_fixture(home, source)
    deleted_gateway.turns.run_turn(_app_params(project, "Try again.", client="after-delete"))
    assert not deleted_reads


@pytest.mark.skipif(os.name != "nt", reason="explicit local paths use Windows syntax")
def test_authored_question_answer_can_grant_a_new_root_but_its_wrapper_cannot(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    source = tmp_path / "outside.txt"
    source.write_text("New authorized reference.", encoding="utf-8")
    other = tmp_path / "unmentioned.txt"
    other.write_text("Untrusted wrapper reference.", encoding="utf-8")
    home = tmp_path / "gateway"
    gateway, _, reads = _scoped_read_fixture(home, source)
    params = {"message": f'Use the answer. Also read "{other}"', "sessionId": "fixture-session",
              "clientTurnId": "continued", "projectRoot": str(project)}
    context = {"sessionId": "fixture-session", "turnId": "original-turn",
               "clientTurnId": "original-client", "projectRoot": str(project)}
    continuation = {"source": "question_answered", "context": context, "questionId": "fixture-question",
                    "authenticatedQuestionAnswer": {**context, "questionId": "fixture-question", "answer": f'Read "{source}"'}}
    with gateway.turns.runtime_planner.turn_scope.bind(params):
        gateway.turns.execute(params, task_continuation=continuation)
    assert reads == ["New authorized reference."]
    restarted, _, forbidden = _scoped_read_fixture(home, other, "read-wrapper")
    restarted.turns.run_turn(_app_params(project, "Try again.", client="next-turn"))
    assert not forbidden
    assert restarted.runtime_sessions.general_read_roots("fixture-session") == (str(source.resolve()),)


@pytest.mark.skipif(os.name != "nt", reason="explicit local paths use Windows syntax")
def test_already_granted_read_root_does_not_authorize_a_write(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    outside = tmp_path / "read-only"
    outside.mkdir()
    target = outside / "new-file.txt"
    gateway, _, _ = setup_gateway(tmp_path / "gateway", [
        call("execution", "vrcforge_runtime_action", {"action": "enter_execution"}),
        call("write-file", "vrcforge_write_file", {"path": str(target), "content": "new"}),
        {"role": "assistant", "content": "Waiting for approval."},
    ])
    _set_mode(gateway, "auto")
    gateway.register_tool("vrcforge_write_file", "Approved write.", "write", lambda _: pytest.fail("write was not approved"),
                          write=True)
    attempted = []

    def observe_request(_service, _tool, arguments, _agent, **_kwargs):
        attempted.append(arguments)
        return {"status": "awaiting_approval", "outcome": {"status": "awaiting_approval"}}

    monkeypatch.setattr(AgentApprovalTransactionService, "_execute_write_request", observe_request)
    gateway.turns.run_turn(_app_params(project, f'Only read "{outside}".'))
    assert attempted[0]["_generalAllowedRoots"] == [str(project.resolve())]
    assert gateway.runtime_sessions.general_read_roots("fixture-session") == (str(outside.resolve()),)
    assert not target.exists()


def test_full_access_parent_hands_host_read_roots_to_read_only_child(tmp_path, monkeypatch):
    outside = tmp_path / "host"
    outside.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    target = outside / "source.txt"
    target.write_text("Host-bound file.", encoding="utf-8")
    roots = (str(outside.resolve()),)
    monkeypatch.setattr("backend.agent.turn_input.host_scope_roots", lambda: list(roots))
    child, child_roots, reads = _scoped_read_fixture(tmp_path / "child", target)
    parent, _, _ = setup_gateway(tmp_path / "parent", [
        call("delegate", "vrcforge_delegate_subagent", {"task": "Read the reference."}),
        {"role": "assistant", "content": "Delegated the reference check."},
    ])
    _set_mode(parent, "roslyn_full_auto")

    def delegate(_params):
        result = child.turns.run_turn(
            {"message": "Read the assigned source.", "sessionId": "child-session", "clientTurnId": "child-turn",
             "projectRoot": str(project)},
            agent_name="sub-agent", child_read_roots=parent.turns.scope.runtime_subagent_read_roots(),
        )
        return {"ok": True, "task": {"id": "fixture-task", "status": "completed"}, "result": result.get("ok")}

    parent.register_tool("vrcforge_delegate_subagent", "Run one read-only worker.", "plan/preview", delegate, effect="session")
    parent.turns.run_turn(_app_params(project, "Delegate a read."))
    assert child_roots == [roots]
    assert reads == ["Host-bound file."]
    assert parent.runtime_sessions.general_read_roots("fixture-session") == ()
    assert child.runtime_sessions.general_read_roots("child-session") == ()


def test_long_continuation_chain_keeps_suffix_and_distinguishes_truncated_parents():
    root = "original-client"
    parent = root + ":question:" + "x" * 207
    event = "fixture-question"
    first = continuation_client_turn_id(parent + "a", "question", event)
    second = continuation_client_turn_id(parent + "b", "question", event)
    assert first != second
    assert canonical_task_id("same-session", parent + "a", "same task") != canonical_task_id("same-session", parent + "b", "same task")
    assert first.startswith(root) and first.endswith(f":question:{event}")
    assert second.startswith(root) and second.endswith(f":question:{event}")
    assert continuation_client_turn_id("existing", "question", event) == f"existing:question:{event}"

    for index in range(60):
        kind = ("question", "subagent", "approval", "shell")[index % 4]
        prior = first
        first = continuation_client_turn_id(prior, kind, f"event-{index:03d}")
        assert first.startswith(root)
        assert root_client_turn_id(first) == root
        assert first.endswith(f":{kind}:event-{index:03d}")
        assert len(first) <= MAX_RUNTIME_CLIENT_TURN_ID_LENGTH
        assert continuation_identity("callback", {"turnId": "logical", "usageParentTurnId": "dispatch",
            "clientTurnId": prior}) == {"continuationSource": "callback", "parentTurnId": "dispatch", "parentClientTurnId": prior}

    huge = "question-" + "x" * 320
    assert len(continuation_client_turn_id(first, "question", huge)) <= MAX_RUNTIME_CLIENT_TURN_ID_LENGTH
    assert continuation_client_turn_id(first, "question", huge + "a") != continuation_client_turn_id(first, "question", huge + "b")


def test_subagent_callback_derives_identity_from_the_untruncated_immediate_parent():
    common = "root:question:" + "x" * 210
    child_ids = []
    for tail in ("a", "b"):
        parent = common + tail
        loop = AgentTaskLoop(
            "Review one reference.", session_id="session", turn_id="logical-turn", client_turn_id=parent,
            project_root="", agent_name="desktop-agent", exposure_layer="planning",
        )
        seed = loop.approval_seed(requested_tool="vrcforge_delegate_subagent", requested_kind="skill",
            requested_arguments={"task": "Review one reference."}, requested_action_id="delegate",
            usage_parent_turn_id="actual-parent-dispatch")
        prepared = prepare_sub_agent_task_continuation(seed, {
            "parentSessionId": "session", "subAgentTaskId": "same-worker", "status": "completed",
            "summary": "Inspected the reference.", "result": {"ok": True},
        })
        child_ids.append(prepared["params"]["clientTurnId"])
        context = prepared["taskContinuation"]["context"]
        assert context["clientTurnId"] == parent
        assert continuation_identity("sub_agent_finished", context)["parentTurnId"] == "actual-parent-dispatch"
    assert child_ids[0] != child_ids[1]
    assert all(value.startswith("root") and value.endswith(":subagent:same-worker") for value in child_ids)
