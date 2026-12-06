"""Progress contracts reject accidental replacement and preserve explicit clearing."""
import json
import pytest
from agent_gateway import AgentGateway, AgentGatewayError
from runtime_planner_service import validate_planner_tool_arguments
from unity_tool_schema_projection import canonical_unity_read_tool_input_schema

@pytest.mark.parametrize("bad", [{}, {"steps": [{"title": "new"}]}, {"items": "wrong"}, {"plan": None}])
def test_missing_or_wrong_replace_array_preserves_existing_progress(tmp_path, bad):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    scope = {"sessionId": "owner", "projectRoot": "fixture"}
    gateway.replace_agent_progress({**scope, "items": [{"id": "keep", "title": "Keep me"}]})
    before = gateway.agent_progress_log_path.read_bytes()
    with pytest.raises(AgentGatewayError):
        gateway.replace_agent_progress({**scope, **bad})
    assert gateway.agent_progress_log_path.read_bytes() == before
    assert gateway.list_agent_progress(session_id="owner")["items"][0]["title"] == "Keep me"

@pytest.mark.parametrize("alias", ["items", "plan"])
def test_replace_alias_and_explicit_empty_clear(tmp_path, alias):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    gateway.replace_agent_progress({alias: [{"step": "Inspect", "id": "one"}], "sessionId": "owner"})
    assert gateway.list_agent_progress(session_id="owner")["count"] == 1
    assert gateway.replace_agent_progress({alias: [], "sessionId": "owner"})["count"] == 0

@pytest.mark.parametrize("name,good,bad", [
    ("replace", {"plan": [{"content": "Inspect"}]}, {"steps": []}),
    ("create", {"step": "Inspect"}, {}),
    ("update", {"id": "one", "status": "completed"}, {}),
    ("delete", {"progressId": "one"}, {}),
])
def test_shared_schema_advertises_and_validates_progress_arguments(name, good, bad):
    schema = canonical_unity_read_tool_input_schema("vrcforge_progress_" + name)
    assert schema["properties"]
    assert validate_planner_tool_arguments(schema, good)["ok"]
    assert not validate_planner_tool_arguments(schema, bad)["ok"]
    if name in {"replace", "create", "update"}:
        invalid = {**good, "status": "invented"} if name != "replace" else {"items": [{"title": "Inspect", "status": "invented"}]}
        assert not validate_planner_tool_arguments(schema, invalid)["ok"]


def test_replace_keeps_alias_precedence_and_scoped_items(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    gateway.replace_agent_progress({"items": [{"title": "Other"}], "sessionId": "other"})
    result = gateway.replace_agent_progress({"items": [{"title": "Primary"}], "plan": [{"title": "Alias"}], "sessionId": "owner"})
    assert result["items"][0]["title"] == "Primary"
    result = gateway.replace_agent_progress({"items": [], "plan": [{"title": "Alias"}], "sessionId": "owner"})
    assert result["items"][0]["title"] == "Alias"
    gateway.replace_agent_progress({"items": [], "sessionId": "owner"})
    assert gateway.list_agent_progress(session_id="other")["items"][0]["title"] == "Other"


@pytest.mark.parametrize("count", [49, 50, 51])
@pytest.mark.parametrize("app_scope", [True, False])
def test_replace_verifies_full_scoped_snapshot_beyond_the_response_page(tmp_path, count, app_scope):
    config, audit = tmp_path / "config.json", tmp_path / "audit"
    gateway = AgentGateway(config, audit)
    project = str(tmp_path / "Project")
    scope = {"sessionId": "owner", "projectRoot": "" if app_scope else project}
    other_scopes = [
        {**scope, "sessionId": "other"},
        {**scope, "projectRoot": project if app_scope else ""},
    ]
    for other_scope in other_scopes:
        gateway.replace_agent_progress({**other_scope, "items": [{"id": "task-0", "title": "Do not touch", "order": -1}]})
    items = [{"id": f"task-{n}", "title": f"Task {n}", "order": n} for n in reversed(range(count))]
    result = gateway.replace_agent_progress({**scope, "items": items})
    reopened = AgentGateway(config, audit)
    saved = reopened._scoped_runtime_todos(scope["sessionId"], scope["projectRoot"])
    assert {item["progressId"] for item in saved} == {item["id"] for item in items}
    for other_scope in other_scopes:
        assert reopened._scoped_runtime_todos(other_scope["sessionId"], other_scope["projectRoot"])[0]["title"] == "Do not touch"
    assert all(item["projectRoot"] == scope["projectRoot"] for item in result["items"])
    assert result["items"] == reopened.list_agent_progress(
        limit=50, session_id=scope["sessionId"], project_root=scope["projectRoot"], exact_scope=True,
    )["items"]
    assert [item["order"] for item in result["items"]] == sorted(item["order"] for item in result["items"])
    assert result.get("readbackVerified") is True


@pytest.mark.parametrize("count", [49, 50, 51])
def test_replace_verifies_explicit_tombstone_alongside_active_items(tmp_path, count):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    scope = {"sessionId": "owner", "projectRoot": str(tmp_path)}
    tombstone = {"id": "removed", "title": "Removed", "order": count, "status": "deleted"}
    gateway.replace_agent_progress({**scope, "items": [
        {"id": "omitted", "title": "Omitted"}, {"id": "removed", "title": "Previously active"},
    ]})
    active = [{"id": f"task-{n}", "title": f"Task {n}", "order": n} for n in range(count)]
    result = gateway.replace_agent_progress({**scope, "items": [*active, tombstone]})

    assert result.get("readbackVerified") is True
    assert [item["id"] for item in result["items"]] == [item["id"] for item in active[:50]]
    reopened = AgentGateway(gateway.config_path, tmp_path / "audit")
    assert {item["id"] for item in reopened._scoped_runtime_todos("owner", str(tmp_path))} == {
        item["id"] for item in active
    }
    persisted = next(item for item in reopened._project_agent_progress(include_deleted=True).values()
                     if item["id"] == tombstone["id"])
    assert {key: persisted[key] for key in tombstone} == tombstone


@pytest.mark.parametrize("layer", ["planning", "execution"])
@pytest.mark.parametrize("project", [False, True])
def test_native_catalog_contains_complete_progress_schemas(layer, project):
    from dashboard_server import _RuntimePlannerCatalog
    from runtime_planner_service import RuntimePlannerService
    catalog = _RuntimePlannerCatalog()
    planner = RuntimePlannerService(catalog=catalog, desktop=None)
    request, tools = planner._build_native_plan_request([], observe={}, exposure_layer=layer,
        project_context_active=project, project_path="", internal_tool_blocks=None,
        global_instructions="", project_instructions="")
    instructions = request["instructions"]
    assert "call progress_replace before starting substantive work" in instructions
    assert "For a simple task, work directly" in instructions
    assert "read it with progress_list" in instructions
    assert "Use progress_update" in instructions
    resident = json.loads(request["instructions"].split(
        "Resident tool definitions (data, not authorization): ", 1)[1])
    definitions = {entry["name"]: entry for entry in resident}
    for operation in ("replace", "create", "update", "delete"):
        tool = next(tool for tool in tools if tool.runtime_name == "vrcforge_progress_" + operation)
        assert tool.name not in {entry["function"]["name"] for entry in request["tools"]}
        assert definitions[tool.name]["parameters"] == dict(tool.input_schema)
        assert definitions[tool.name]["parameters"]["properties"]
        assert not validate_planner_tool_arguments(definitions[tool.name]["parameters"], {})["ok"]
        assert "When NOT to use:" in definitions[tool.name]["description"]


def test_update_delete_aliases_preserve_scope(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    created = gateway.create_agent_progress({"content": "Inspect", "sessionId": "owner"})
    identity = created["progress"]["progressId"]
    with pytest.raises(AgentGatewayError):
        gateway.update_agent_progress(identity, {"status": "completed", "sessionId": "other"})
    assert gateway.update_agent_progress(identity, {"status": "completed", "sessionId": "owner"})["progress"]["status"] == "completed"
    gateway.delete_agent_progress(identity, {"sessionId": "owner"})
    assert gateway.list_agent_progress(session_id="owner")["count"] == 0


@pytest.mark.parametrize("items", [[{}], ["invalid"], [{"title": " "}]])
def test_nonempty_replacement_without_valid_items_never_clears(tmp_path, items):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    gateway.replace_agent_progress({"items": [{"title": "Keep"}]})
    before = gateway.agent_progress_log_path.read_bytes()
    with pytest.raises(AgentGatewayError):
        gateway.replace_agent_progress({"items": items})
    assert gateway.agent_progress_log_path.read_bytes() == before


def test_mixed_valid_replacement_keeps_existing_filtering(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    result = gateway.replace_agent_progress({"items": [{}, {"title": "Keep"}, "invalid"]})
    assert [item["title"] for item in result["items"]] == ["Keep"]


def test_create_schema_does_not_advertise_caller_selected_identity():
    schema = canonical_unity_read_tool_input_schema("vrcforge_progress_create")
    assert "progressId" not in schema["properties"] and "id" not in schema["properties"]


def test_native_todo_uses_earlier_receipts_and_completes_before_next_model_request(tmp_path):
    from tests.test_native_runtime_gateway import call, run, setup_gateway

    read = "vrcforge_read_text_file"
    snapshots = []

    def after_plan(_request):
        item = gateway.list_agent_progress(session_id="native-session")["items"][0]
        assert item["status"] == "in_progress"
        return call("scene", read, {"path": "scene.txt"})

    def after_scene(_request):
        return call("complete-todo", "vrcforge_progress_replace", {
            "items": [{"id": "inspect", "title": "Check both sources", "status": "completed"}],
        })

    gateway, model, _ = setup_gateway(tmp_path, [
        call("readme", read, {"path": "README.txt"}),
        call("todo", "vrcforge_progress_replace", {
            "items": [{"id": "inspect", "title": "Check both sources", "status": "in_progress"}],
        }),
        after_plan,
        after_scene,
        {"role": "assistant", "content": "Both sources checked."},
    ])
    gateway.register_tool(read, "When to use: read. When NOT to use: write.", "plan/preview",
                          lambda p: {"text": p["path"], "truncated": False, "bytes": len(p["path"].encode())}, write=False)
    gateway.register_tool("vrcforge_progress_replace", "When to use: plan. When NOT to use: write assets.",
                          "plan/preview", gateway.replace_agent_progress, effect="session")
    gateway._runtime_progress_changed = snapshots.append

    run(gateway, tmp_path)
    assert len(model.requests) == 5
    assert [snapshot["items"][0]["status"] for snapshot in snapshots] == ["in_progress", "completed"]
    reopened = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    assert reopened.list_agent_progress(session_id="native-session")["items"][0]["status"] == "completed"


def test_todo_only_counts_committed_verified_writes_and_explicit_visual_pass(tmp_path):
    from agent_progress_evidence import accepted_receipt

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    scope = {"projectRoot": str(tmp_path), "sessionId": "owner"}
    tool = "vrcforge_apply_blendshapes"
    checks = [
        {"tool": tool, "result": {"target": "face"}},
        {"tool": tool, "result": {"target": "body"}},
        {"tool": "vrcforge_ask_user", "result": {"question": "Appearance accepted?", "resolution": "pass"}},
    ]
    item = {"id": "inspect", "title": "Apply and accept the result", "completionChecks": checks}
    gateway.replace_agent_progress({**scope, "items": [{**item, "status": "in_progress"}]})
    gateway.replace_agent_progress({**scope, "sessionId": "other", "items": [item]})
    verified = {"status": "done", "readback": {"observed": True}}
    for receipt in [
        accepted_receipt(tool, "write", "preview", {}, {"target": "face", "preview": True}, verified, status="executed"),
        accepted_receipt(tool, "write", "pending", {}, {"target": "face"}, {"status": "needs_user_action"}, status="executed"),
        accepted_receipt(tool, "write", "partial", {}, {"target": "face", "committed": True},
                         {"status": "partial", "why": "Readback failed"}, status="partial"),
        accepted_receipt(tool, "write", "unverified", {}, {"target": "face", "committed": True},
                         {"status": "pending"}, status="pending"),
    ]:
        assert receipt is None
    face = accepted_receipt(tool, "write", "face", {}, {"target": "face", "committed": True}, verified, status="done")
    assert face is not None
    gateway._advance_runtime_todos("owner", str(tmp_path), [face])
    progress = gateway.list_agent_progress(session_id="owner")["items"][0]
    assert progress["status"] == "in_progress"
    assert progress["completionEvidence"] == {"0": "face"}

    approval = {"id": "approval", "taskContext": {**scope, "actionId": "body", "tool": tool}}
    gateway.resume_runtime_task_after_approval(approval, {"status": "approved", "outcome": verified})
    assert set(gateway.list_agent_progress(session_id="owner")["items"][0]["completionEvidence"]) == {"0"}
    gateway.resume_runtime_task_after_approval(approval, {
        "status": "done", "outcome": verified, "result": {"target": "body", "committed": True},
    })
    assert set(gateway.list_agent_progress(session_id="owner")["items"][0]["completionEvidence"]) == {"0", "1"}
    for resolution in ("fail", "pass"):
        question = gateway.questions.create({
            **scope, "kind": "visual_checkpoint", "question": "Appearance accepted?",
            "_runtimeTaskSeed": {"requestedTool": "vrcforge_ask_user", "requestedArguments": {}},
        })["question"]
        gateway.questions.answer(question["questionId"], {**scope, "answer": resolution, "resolution": resolution, "settleOnly": True})
        status = gateway.list_agent_progress(session_id="owner")["items"][0]["status"]
        assert status == ("completed" if resolution == "pass" else "in_progress")
    assert gateway.list_agent_progress(session_id="other")["items"][0]["status"] == "pending"


def test_visual_rejection_reopens_completed_todo_and_excludes_its_old_receipts(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    scope = {"sessionId": "owner", "projectRoot": str(tmp_path)}
    question_text = "Is the arm visible beneath the sleeve?"
    tool = "vrcforge_ask_user"
    capture = "vrcforge_capture_multi_screenshot"
    checks = [
        {"tool": capture, "result": {"avatarPath": "Avatar"}},
        {"tool": tool, "result": {"question": question_text, "resolution": "pass"}},
        {"tool": "vrcforge_set_property", "result": {"readbackVerified": True}},
    ]
    item = {"id": "arm", "title": "Verify the arm", "completionChecks": checks}
    unrelated = {"id": "shoe", "title": "Verify the shoes", "status": "completed", "completionChecks": [
        {"tool": tool, "result": {"question": "Are the shoes correct?", "resolution": "pass"}},
    ]}
    gateway.replace_agent_progress({**scope, "items": [item, unrelated]})
    old_view = {"tool": capture, "id": "old-full-view", "arguments": {}, "result": {"avatarPath": "Avatar"}}
    applied = {"tool": "vrcforge_set_property", "id": "applied", "arguments": {}, "result": {"readbackVerified": True}}
    gateway._advance_runtime_todos("owner", str(tmp_path), [old_view, applied])

    def review(answer, resolution, *, rechecks=""):
        question = gateway.questions.create({
            **scope, "kind": "visual_checkpoint", "question": "Is the arm visible in close-up?" if rechecks else question_text,
            **({"rechecksQuestionId": rechecks} if rechecks else {}),
            "_runtimeTaskSeed": {"requestedTool": "vrcforge_call_user" if rechecks else tool, "requestedArguments": {},
                                 "managedVisualCaptureActionIds": ["old-full-view"]},
        })["question"]
        gateway.questions.answer(question["questionId"], {
            **scope, "answer": answer, "resolution": resolution, "settleOnly": True,
        })
        return question["questionId"]

    def rows():
        return {row["progressId"]: row for row in gateway.list_agent_progress(**{
            "session_id": scope["sessionId"], "project_root": scope["projectRoot"],
        })["items"]}

    old_pass = review("Visible in the preview", "pass")
    assert rows()["arm"]["status"] == "completed"
    assert rows()["arm"]["completionEvidence"] == {"0": "old-full-view", "1": old_pass, "2": "applied"}
    veto = review("I can only see the sleeve. The arm is still missing.", "fail")
    current = rows()["arm"]
    assert current["status"] == "in_progress"
    assert current["completionEvidence"] == {"2": "applied"}
    assert current["pendingVisualReviewIds"] == [veto]
    assert "visualFeedbackHistory" not in current
    assert gateway.questions.get_public(veto)["answer"] == "I can only see the sleeve. The arm is still missing."
    assert rows()["shoe"]["status"] == "completed"

    stale = {"id": old_pass, "tool": tool, "arguments": {}, "result": {"question": question_text, "resolution": "pass"}}
    gateway._advance_runtime_todos("owner", str(tmp_path), [old_view, stale])
    update = gateway.update_agent_progress("arm", {**scope, "status": "completed"})
    assert update["progress"]["status"] == "in_progress"
    assert update["completionPending"][0]["questionId"] == veto
    replace = gateway.replace_agent_progress({**scope, "items": [{**item, "status": "completed"}, unrelated]})
    assert replace["readbackVerified"]
    assert rows()["arm"]["status"] == "in_progress"
    assert rows()["arm"]["completionEvidence"] == {"2": "applied"}

    gateway._advance_runtime_todos("owner", str(tmp_path), [{**old_view, "id": "new-detail-view"}])
    new_pass = review("I can now see the arm", "pass", rechecks=veto)
    current = rows()["arm"]
    assert current["status"] == "completed"
    assert current["completionEvidence"] == {"0": "new-detail-view", "1": new_pass, "2": "applied"}
    assert not current["pendingVisualReviewIds"]
    assert "visualFeedbackHistory" not in current


def test_custom_visual_feedback_reopens_only_bound_manual_todo(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    scope = {"sessionId": "owner", "projectRoot": str(tmp_path)}
    other_scope = {**scope, "sessionId": "other"}
    body = {"id": "arm", "title": "Verify the arm", "status": "completed"}
    shoe = {"id": "shoe", "title": "Verify the shoes", "status": "completed"}
    gateway.replace_agent_progress({**scope, "items": [body, shoe]})
    gateway.replace_agent_progress({**other_scope, "items": [body]})
    question = gateway.questions.create({
        **scope, "kind": "visual_checkpoint", "question": "Is the arm visible?", "reviewedTodoIds": ["arm"],
    })["question"]
    answer = gateway.questions.answer(question["questionId"], {
        **scope, "answer": "The arm is missing", "selectedOptionId": "custom",
    })["question"]
    assert not answer["resolution"]
    rows = gateway.list_agent_progress(session_id="owner", project_root=str(tmp_path))["items"]
    assert {row["progressId"]: row["status"] for row in rows} == {"arm": "in_progress", "shoe": "completed"}
    assert gateway.list_agent_progress(session_id="other", project_root=str(tmp_path))["items"][0]["status"] == "completed"
    pending = gateway.update_agent_progress("arm", {**scope, "status": "completed"})
    assert pending["progress"]["status"] == "in_progress"
    assert pending["completionPending"][0]["questionId"] == question["questionId"]


def test_visual_card_for_one_outfit_only_settles_its_todo_with_shared_question_selectors(tmp_path):
    from agent_progress_evidence import accepted_receipt

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    scope = {"sessionId": "owner", "projectRoot": str(tmp_path)}
    question_text = "Is the outfit visible?"
    tool = "vrcforge_ask_user"
    check = {"tool": tool, "result": {"question": question_text, "resolution": "pass"}}
    gateway.replace_agent_progress({**scope, "items": [
        {"id": outfit, "title": outfit, "status": "in_progress", "completionChecks": [check, {
            "tool": tool, "arguments": {"question": question_text}, "result": {"question": {"status": "answered"}}}]}
        for outfit in ("CoatA", "CoatB")]})

    def review(outfit, resolution, *, rechecks=""):
        arguments = {"kind": "visual_checkpoint", "reviewedTodoIds": [outfit],
            "question": "Is the arm visible in close-up?" if rechecks else question_text,
            **({"rechecksQuestionId": rechecks} if rechecks else {})}
        posted = gateway.questions.create({**scope, **arguments,
            "_runtimeTaskSeed": {"requestedTool": tool, "requestedArguments": arguments}})
        card = posted["question"]
        answered = gateway.questions.answer(card["questionId"], {**scope, "answer": resolution,
                                           "resolution": resolution, "settleOnly": True})
        # A card answered before its call returns also yields a tool receipt.
        receipt = accepted_receipt(tool, "skill", "answered-" + card["questionId"], arguments, answered,
                                   {"status": "ok"}, status="executed")
        gateway._advance_runtime_todos("owner", str(tmp_path), [receipt])
        return card["questionId"]

    def rows():
        return {item["progressId"]: item for item in gateway.list_agent_progress(session_id="owner")["items"]}

    accepted_a = review("CoatA", "pass")
    assert rows()["CoatA"]["completionEvidence"] == {"0": accepted_a, "1": "answered-" + accepted_a}
    assert rows()["CoatA"]["status"] == "completed"
    assert rows()["CoatB"]["status"] == "in_progress" and not rows()["CoatB"]["completionEvidence"]
    accepted_b = review("CoatB", "pass")
    veto_a = review("CoatA", "fail")
    assert rows()["CoatB"]["status"] == "completed" and rows()["CoatB"]["completionEvidence"]["0"] == accepted_b
    assert rows()["CoatA"]["pendingVisualReviewIds"] == [veto_a]
    rechecked = review("CoatA", "pass", rechecks=veto_a)
    assert rows()["CoatA"]["status"] == "completed" and rows()["CoatA"]["completionEvidence"]["0"] == rechecked


def test_reopens_existing_journal_without_requiring_the_verified_write_again(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    scope = {"sessionId": "owner", "projectRoot": str(tmp_path)}
    checks = [{"tool": "write", "arguments": {}, "result": {"readbackVerified": True}},
              {"tool": "capture", "arguments": {}, "result": {"avatarPath": "Avatar"}}]
    gateway.replace_agent_progress({**scope, "items": [{"id": "outfit", "title": "Outfit", "completionChecks": checks}]})
    gateway._append_jsonl(gateway.agent_progress_log_path, "vrcforge.agent_progress.v1", {
        **scope, "progressId": "outfit", "event": "progress_updated", "status": "in_progress",
        "completionEvidence": {}, "pendingVisualReviewIds": ["review"], "visualFeedbackHistory": [{
            "questionId": "review", "question": "Is the outfit visible?", "reviewedActionIds": ["old-view"],
            "previousCompletionChecks": checks, "previousCompletionEvidence": {"0": "write-done", "1": "old-view"},
        }],
    })
    current = gateway.list_agent_progress(session_id="owner")["items"][0]
    assert current["completionEvidence"] == {"0": "write-done"}
    assert current["rejectedVisualActionIds"] == ["old-view"]
    assert "visualFeedbackHistory" not in current


def test_new_appearance_difference_keeps_the_completed_readback(tmp_path):
    from runtime_planner_service import PlannerModelResult, PlannerTurnMetadata
    from tests.test_native_runtime_gateway import setup_gateway
    from tests.test_runtime_planner_service import FakeTurn

    gateway, _, _ = setup_gateway(tmp_path, [])
    scope = {"sessionId": "owner", "projectRoot": str(tmp_path)}
    tool = "vrcforge_read_text_file"
    gateway.replace_agent_progress({**scope, "items": [{"id": "arm", "title": "Read the original arm state", "completionChecks": [
        {"tool": tool, "arguments": {"path": "observation.txt"}, "result": {"text": "fixture-body"}},
    ]}]})

    class LegacyModel:
        def __init__(self):
            self.actions = iter([
                {"action": "skill", "skill_tool": tool, "skill_params": {"path": "observation.txt"}},
                {"action": "reply", "reply": "Read the observation."},
            ] * 2)

        def plan(self, _prompt):
            return PlannerModelResult(json.dumps(next(self.actions)))

    gateway.runtime_planner._model = LegacyModel()
    gateway.runtime_planner._turn = FakeTurn(PlannerTurnMetadata())
    for client_turn_id in ("old", "fresh"):
        gateway.runtime_message({**scope, "message": "Read the observation", "clientTurnId": client_turn_id})
        current, = gateway.list_agent_progress(session_id="owner", project_root=str(tmp_path))["items"]
        evidence = current["completionEvidence"]["0"]
        if client_turn_id == "old":
            assert current["status"] == "completed"
            old_evidence = evidence
            question = gateway.questions.create({
                **scope, "kind": "visual_checkpoint", "question": "Is the arm visible?", "reviewedTodoIds": ["arm"],
            })["question"]
            gateway.questions.answer(question["questionId"], {**scope, "resolution": "fail", "settleOnly": True})
        else:
            assert current["status"] == "completed"
            assert evidence == old_evidence


def test_native_read_todo_finishes_after_all_file_pages(tmp_path):
    from general_agent_tools import read_text_file
    from tests.test_native_runtime_gateway import call, run, setup_gateway

    tool = "vrcforge_read_text_file"
    path = tmp_path / "VERSION"
    path.write_bytes(b"1.11.0\n")
    arguments = {"path": str(path), "pageChars": 3}
    page = {}

    def next_page(call_id):
        def action(_request):
            assert gateway.list_agent_progress(session_id="native-session")["items"][0]["status"] != "completed"
            return call(call_id, tool, {**arguments, "textOffset": page["nextTextOffset"]})
        return action

    gateway, _, _ = setup_gateway(tmp_path, [
        call("plan", "vrcforge_progress_replace", {"items": [{"id": "read", "title": "Read VERSION", "completionChecks": [
            {"tool": tool, "arguments": {"path": str(path)}, "result": {"truncated": False}}]}]}),
        call("head", tool, {**arguments, "textOffset": 0}),
        next_page("middle"), next_page("tail"), {"role": "assistant", "content": "Read the complete version."},
    ])
    def read(params):
        page.update(read_text_file(params["path"], allowed_roots=[tmp_path], enable_source_paging=True,
                                   text_offset=params["textOffset"], page_chars=params["pageChars"]))
        return dict(page)

    gateway.register_tool(tool, "When to use: read. When NOT to use: write.", "read/debug", read, write=False)
    gateway.register_tool("vrcforge_progress_replace", "When to use: plan. When NOT to use: write assets.", "plan/preview",
                          gateway.replace_agent_progress, effect="session")
    run(gateway, tmp_path)
    assert gateway.list_agent_progress(session_id="native-session")["items"][0]["status"] == "completed"


def test_read_todo_collects_only_complete_same_snapshot_pages_across_restart(tmp_path):
    scope = {"sessionId": "owner", "projectRoot": str(tmp_path)}
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    gateway.replace_agent_progress({**scope, "items": [{"id": "read", "title": "Read the source"}]})
    assert gateway.list_agent_progress(session_id="owner")["items"][0]["status"] == "pending"
    gateway.update_agent_progress("read", {**scope, "status": "completed"})
    reopened = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    assert reopened.list_agent_progress(session_id="owner")["items"][0]["status"] == "completed"


def test_runtime_progress_replace_rejects_duplicate_ids_without_changing_plan(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    scope = {"sessionId": "progress-owner", "projectRoot": str(tmp_path)}
    gateway.replace_agent_progress({**scope, "items": [{"id": "keep", "title": "Keep me"}]})
    before = gateway.agent_progress_log_path.read_bytes()
    with pytest.raises(AgentGatewayError, match="duplicate progressId"):
        gateway.replace_agent_progress({**scope, "items": [
            {"id": "same", "title": "First"},
            {"progressId": "same", "title": "Second"},
        ]})
    assert gateway.agent_progress_log_path.read_bytes() == before
    assert gateway.list_agent_progress(session_id=scope["sessionId"])["items"][0]["title"] == "Keep me"


def test_unverified_todo_completion_reports_repairable_reason(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    scope = {"sessionId": "progress-owner", "projectRoot": str(tmp_path)}
    item = {"id": "inspect", "title": "Inspect the selected object", "status": "completed"}
    created = gateway.create_agent_progress({**scope, **item})
    replaced = gateway.replace_agent_progress({**scope, "items": [item]})
    updated = gateway.update_agent_progress("inspect", {**scope, "status": "completed"})
    for result in (created, replaced, updated):
        row = result.get("progress") or result["items"][0]
        assert row["status"] == "completed"
        assert "completionPending" not in result
    assert "completionPending" not in gateway.list_agent_progress(session_id=scope["sessionId"])["items"][0]


def test_native_todo_retry_can_bind_an_earlier_receipt_without_rerunning_the_tool(tmp_path):
    from tests.test_native_runtime_gateway import call, finish, run, setup_gateway

    read = "vrcforge_read_text_file"
    replace = "vrcforge_progress_replace"
    opened = []

    def finish_directly(request):
        saved = gateway.list_agent_progress(session_id="native-session")["items"][0]
        assert saved["status"] == "completed"
        return finish(request)

    gateway, _, _ = setup_gateway(tmp_path, [
        call("readme", read, {"path": "README.txt"}),
        call("todo", replace, {"items": [{"id": "inspect", "title": "Read the source", "status": "completed"}]}),
        finish_directly,
    ])
    gateway.register_tool(read, "When to use: read. When NOT to use: write.", "plan/preview",
                          lambda p: opened.append(p["path"]) or {"text": "source", "truncated": False, "bytes": 6}, write=False)
    gateway.register_tool(replace, "When to use: plan. When NOT to use: write.", "plan/preview",
                          gateway.replace_agent_progress, write=False)
    assert run(gateway, tmp_path)["plan"]["nextStep"] == "done"
    assert opened == ["README.txt"]


def test_progress_completion_is_owned_by_matching_receipts_across_replacement(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    scope = {"sessionId": "progress-owner", "projectRoot": str(tmp_path)}
    item = {"id": "inspect", "title": "Inspect the selected object"}
    completed = gateway.replace_agent_progress({**scope, "items": [{**item, "status": "completed"}]})["items"][0]
    assert completed["status"] == "completed"
    saved = gateway.replace_agent_progress({**scope, "items": [{**item, "status": "in_progress"}]})["items"][0]
    assert saved["status"] == "in_progress"
