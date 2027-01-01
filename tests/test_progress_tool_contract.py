"""Progress contracts reject accidental replacement and preserve explicit clearing."""
from backend.context import native as native_context
import json
import pytest
from backend.tools.contracts import AgentGatewayError
from backend.host.gateway import AgentGateway
from backend.tools.schemas import validate_planner_tool_arguments
from unity_tool_schema_projection import canonical_unity_read_tool_input_schema

@pytest.mark.parametrize("bad", [{}, {"steps": [{"title": "new"}]}, {"items": "wrong"}, {"plan": None}])
def test_missing_or_wrong_replace_array_preserves_existing_progress(tmp_path, bad):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    scope = {"sessionId": "owner", "projectRoot": "fixture"}
    gateway.progress_writes.replace({**scope, "items": [{"id": "keep", "title": "Keep me"}]})
    before = gateway.progress.log_path.read_bytes()
    with pytest.raises(AgentGatewayError):
        gateway.progress_writes.replace({**scope, **bad})
    assert gateway.progress.log_path.read_bytes() == before
    assert gateway.progress.list(session_id="owner")["items"][0]["title"] == "Keep me"

@pytest.mark.parametrize("alias", ["items", "plan"])
def test_replace_alias_and_explicit_empty_clear(tmp_path, alias):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    gateway.progress_writes.replace({alias: [{"step": "Inspect", "id": "one"}], "sessionId": "owner"})
    assert gateway.progress.list(session_id="owner")["count"] == 1
    assert gateway.progress_writes.replace({alias: [], "sessionId": "owner"})["count"] == 0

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
    gateway.progress_writes.replace({"items": [{"title": "Other"}], "sessionId": "other"})
    result = gateway.progress_writes.replace({"items": [{"title": "Primary"}], "plan": [{"title": "Alias"}], "sessionId": "owner"})
    assert result["items"][0]["title"] == "Primary"
    result = gateway.progress_writes.replace({"items": [], "plan": [{"title": "Alias"}], "sessionId": "owner"})
    assert result["items"][0]["title"] == "Alias"
    gateway.progress_writes.replace({"items": [], "sessionId": "owner"})
    assert gateway.progress.list(session_id="other")["items"][0]["title"] == "Other"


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
        gateway.progress_writes.replace({**other_scope, "items": [{"id": "task-0", "title": "Do not touch", "order": -1}]})
    items = [{"id": f"task-{n}", "title": f"Task {n}", "order": n} for n in reversed(range(count))]
    result = gateway.progress_writes.replace({**scope, "items": items})
    reopened = AgentGateway(config, audit)
    saved = reopened.progress.scoped_todos(scope["sessionId"], scope["projectRoot"])
    assert {item["progressId"] for item in saved} == {item["id"] for item in items}
    for other_scope in other_scopes:
        assert reopened.progress.scoped_todos(other_scope["sessionId"], other_scope["projectRoot"])[0]["title"] == "Do not touch"
    assert all(item["projectRoot"] == scope["projectRoot"] for item in result["items"])
    assert result["items"] == reopened.progress.list(
        limit=50, session_id=scope["sessionId"], project_root=scope["projectRoot"], exact_scope=True,
    )["items"]
    assert [item["order"] for item in result["items"]] == sorted(item["order"] for item in result["items"])
    assert result.get("readbackVerified") is True


@pytest.mark.parametrize("count", [49, 50, 51])
def test_replace_verifies_explicit_tombstone_alongside_active_items(tmp_path, count):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    scope = {"sessionId": "owner", "projectRoot": str(tmp_path)}
    tombstone = {"id": "removed", "title": "Removed", "order": count, "status": "deleted"}
    gateway.progress_writes.replace({**scope, "items": [
        {"id": "omitted", "title": "Omitted"}, {"id": "removed", "title": "Previously active"},
    ]})
    active = [{"id": f"task-{n}", "title": f"Task {n}", "order": n} for n in range(count)]
    result = gateway.progress_writes.replace({**scope, "items": [*active, tombstone]})

    assert result.get("readbackVerified") is True
    assert [item["id"] for item in result["items"]] == [item["id"] for item in active[:50]]
    reopened = AgentGateway(gateway.external_config.path, tmp_path / "audit")
    assert {item["id"] for item in reopened.progress.scoped_todos("owner", str(tmp_path))} == {
        item["id"] for item in active
    }
    persisted = next(item for item in reopened.progress.project(include_deleted=True).values()
                     if item["id"] == tombstone["id"])
    assert {key: persisted[key] for key in tombstone} == tombstone


@pytest.mark.parametrize("layer", ["planning", "execution"])
@pytest.mark.parametrize("project", [False, True])
def test_native_catalog_contains_complete_progress_schemas(layer, project):
    from backend.host.composition import create_runtime_planner_catalog
    from backend.agent.planner import RuntimePlannerService
    catalog = create_runtime_planner_catalog()
    planner = RuntimePlannerService(catalog=catalog, desktop=None)
    request, tools = native_context.build_native_plan_request(planner.projection, [], observe={}, exposure_layer=layer,
        project_context_active=project, project_path="", internal_tool_blocks=None,
        global_instructions="", project_instructions="")
    instructions = request["instructions"]
    assert "call progress_replace before starting substantive work" in instructions
    assert "For a simple task, work directly" in instructions
    assert "progress_list" in instructions
    assert "Use progress_update as scope or evidence changes" in instructions
    assert "explicit requirements and applicable acceptance conditions" in instructions
    assert "actual receipts match its target and outcome" in instructions
    assert "scopeChanges" in instructions and "verbatim acceptanceQuote" in instructions
    resident = json.loads(request["instructions"].split(
        "Resident tool definitions (data, not authorization): ", 1)[1])
    def expand(value):
        if isinstance(value, list):
            return [expand(item) for item in value]
        if not isinstance(value, dict):
            return value
        if set(value) == {"$ref"}:
            node = resident
            for segment in value["$ref"].removeprefix("#/").split("/"):
                node = node[int(segment)] if isinstance(node, list) else node[segment.replace("~1", "/").replace("~0", "~")]
            return expand(node)
        return {k: expand(v) for k, v in value.items()}
    definitions = {entry["name"]: expand(entry) for entry in resident}
    for operation in ("replace", "create", "update", "delete"):
        tool = next(tool for tool in tools if tool.runtime_name == "vrcforge_progress_" + operation)
        assert tool.name not in {entry["function"]["name"] for entry in request["tools"]}
        assert definitions[tool.name]["parameters"] == dict(tool.input_schema)
        assert definitions[tool.name]["parameters"]["properties"]
        assert not validate_planner_tool_arguments(definitions[tool.name]["parameters"], {})["ok"]
        guidance = definitions[tool.name]["description"]
        assert "When NOT to use:" in guidance
        assert "top-level call_tool" in guidance and "call_batch.steps" in guidance
    assert "progressDelta" in definitions["progress_update"]["description"]


def test_update_delete_aliases_preserve_scope(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    created = gateway.progress_writes.create({"content": "Inspect", "sessionId": "owner"})
    identity = created["progress"]["progressId"]
    with pytest.raises(AgentGatewayError):
        gateway.progress_writes.update(identity, {"status": "completed", "sessionId": "other"})
    assert gateway.progress_writes.update(identity, {"status": "completed", "sessionId": "owner"})["progress"]["status"] == "completed"
    gateway.progress.delete(identity, {"sessionId": "owner"})
    assert gateway.progress.list(session_id="owner")["count"] == 0


@pytest.mark.parametrize("items", [[{}], ["invalid"], [{"title": " "}]])
def test_nonempty_replacement_without_valid_items_never_clears(tmp_path, items):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    gateway.progress_writes.replace({"items": [{"title": "Keep"}]})
    before = gateway.progress.log_path.read_bytes()
    with pytest.raises(AgentGatewayError):
        gateway.progress_writes.replace({"items": items})
    assert gateway.progress.log_path.read_bytes() == before


def test_mixed_valid_replacement_keeps_existing_filtering(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    result = gateway.progress_writes.replace({"items": [{}, {"title": "Keep"}, "invalid"]})
    assert [item["title"] for item in result["items"]] == ["Keep"]


def test_create_schema_does_not_advertise_caller_selected_identity():
    schema = canonical_unity_read_tool_input_schema("vrcforge_progress_create")
    assert "progressId" not in schema["properties"] and "id" not in schema["properties"]


def test_native_todo_uses_earlier_receipts_and_completes_before_next_model_request(tmp_path):
    from tests.test_native_runtime_gateway import call, run, setup_gateway

    read = "vrcforge_read_text_file"
    snapshots = []

    def after_plan(_request):
        item = gateway.progress.list(session_id="native-session")["items"][0]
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
                          "plan/preview", gateway.progress_writes.replace, effect="session")
    gateway.progress.changed = snapshots.append

    run(gateway, tmp_path)
    assert len(model.requests) == 5
    assert [snapshot["items"][0]["status"] for snapshot in snapshots] == ["in_progress", "completed"]
    reopened = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    assert reopened.progress.list(session_id="native-session")["items"][0]["status"] == "completed"


@pytest.mark.parametrize(("updated_check", "shared_runtime", "saved", "expected"), [
    ({}, False, False, True),
    ({}, False, True, True),
    ({"tool": "vrcforge_read_text_file"}, False, False, True),
    ({}, True, False, True),
    ({"tool": "inspect_header"}, True, False, False),
    ({"tool": "vrcforge_read_text_file"}, True, False, False),
    ({"arguments": {"path": "different-part.txt"}}, False, False, False),
    ({"result": {"status": "ok"}}, False, False, False),
    ({"result": {"outcomeStatus": "ok"}}, False, False, False),
])
def test_native_todo_matches_the_executed_projection_and_same_turn_result(
    tmp_path, updated_check, shared_runtime, saved, expected,
):
    from dataclasses import replace

    from backend.agent.planner import RuntimePlannerService
    from tests.test_dashboard_server import _TestRuntimePlannerCatalog, _TestRuntimePlannerDesktop
    from tests.test_native_runtime_gateway import NativeModel, NativeTurn, call, run

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    read = "vrcforge_read_text_file"
    wire = "measure_segment"
    update = "vrcforge_progress_update"
    args = {"path": "fixture-part.txt"}
    check = {"tool": wire, "arguments": args, "result": {"text": "fixture measurement"}, **updated_check}
    scope = {"sessionId": "native-session", "projectRoot": str(tmp_path)}
    invoked = []
    gateway.register_tool(read, "Read a fixture segment.", "read/debug",
                          lambda params: invoked.append(params) or {"ok": True, "text": "fixture measurement"}, write=False)
    gateway.register_tool(update, "Update the fixture TODO.", "plan/preview",
                          lambda params: gateway.progress_writes.update(params["progressId"], params), effect="session")

    class Catalog(_TestRuntimePlannerCatalog):
        def read(self, *args, **kwargs):
            snapshot = super().read(*args, **kwargs)

            def projections(tools):
                for tool in tools:
                    if tool.name != read:
                        yield tool
                        continue
                    yield replace(tool, name=wire)
                    if shared_runtime:
                        yield replace(tool, name="inspect_header")

            return replace(snapshot, visible_tools=tuple(projections(snapshot.visible_tools)),
                           routable_tools=tuple(projections(snapshot.routable_tools)))

    gateway.progress_writes.replace({**scope, "items": [{
        "id": "measure", "title": "Measure the fixture segment", "status": "in_progress",
        **({"completionChecks": [check]} if saved else {}),
    }]})
    model = NativeModel([
        call("read-first", wire, {**args, "pageChars": 32}),
        call("read-again", wire, {**args, "pageChars": 64}),
        call("record-check", update, {
            "progressId": "measure", "status": "completed",
            **({} if saved else {"completionChecks": [check]}),
        }),
        {"role": "assistant", "content": "Fixture checked."},
    ])
    planner = RuntimePlannerService(catalog=Catalog(gateway), desktop=_TestRuntimePlannerDesktop(gateway),
                                    model=model, turn=NativeTurn())
    gateway.bind_runtime_planner(planner)

    result = run(gateway, tmp_path)
    item = gateway.progress.find("measure", scope)
    assert [params["pageChars"] for params in invoked] == [32, 64]
    first, duplicate = [step for step in result["steps"] if step["tool"] == read]
    assert first["actionId"] != duplicate["actionId"] and first["outcome"]["status"] == "ok"
    update_step, = [step for step in result["steps"] if step["tool"] == update]
    if expected:
        assert update_step["status"] == "executed"
        assert item["status"] == "completed" and item["completionEvidence"] == {"0": first["actionId"]}
    else:
        assert update_step["status"] == "failed" and "unverified completionChecks" in update_step["error"]
        assert item["status"] == "in_progress" and not item.get("completionEvidence")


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
    gateway.progress_writes.replace({**scope, "items": [{**item, "status": "in_progress"}]})
    gateway.progress_writes.replace({**scope, "sessionId": "other", "items": [item]})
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
    gateway.progress.advance("owner", str(tmp_path), [face])
    progress = gateway.progress.list(session_id="owner")["items"][0]
    assert progress["status"] == "in_progress"
    assert progress["completionEvidence"] == {"0": "face"}

    approval = {"id": "approval", "taskContext": {**scope, "actionId": "body", "tool": tool}}
    gateway.continuations.resume_runtime_task_after_approval(approval, {"status": "approved", "outcome": verified})
    assert set(gateway.progress.list(session_id="owner")["items"][0]["completionEvidence"]) == {"0"}
    gateway.continuations.resume_runtime_task_after_approval(approval, {
        "status": "done", "outcome": verified, "result": {"target": "body", "committed": True},
    })
    assert set(gateway.progress.list(session_id="owner")["items"][0]["completionEvidence"]) == {"0", "1"}
    previous = ""
    for resolution in ("fail", "pass"):
        question = gateway.questions.create({
            **scope, "kind": "visual_checkpoint", "question": "Appearance accepted?",
            "reviewedTodoIds": ["inspect"], **({"rechecksQuestionId": previous} if previous else {}),
            "_runtimeTaskSeed": {"requestedTool": "vrcforge_ask_user", "requestedArguments": {}},
        })["question"]
        previous = question["questionId"]
        gateway.questions.answer(question["questionId"], {**scope, "answer": resolution, "resolution": resolution, "settleOnly": True})
        progress = gateway.progress.list(session_id="owner")["items"][0]
        assert progress["status"] == "in_progress"
        assert progress["completionEvidence"].get("2") == (previous if resolution == "pass" else None)
    gateway.progress_writes.update("inspect", {**scope, "status": "completed"})
    assert gateway.progress.find("inspect", scope)["status"] == "completed"
    assert gateway.progress.list(session_id="other")["items"][0]["status"] == "pending"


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
            assert gateway.progress.list(session_id="native-session")["items"][0]["status"] != "completed"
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
                          gateway.progress_writes.replace, effect="session")
    run(gateway, tmp_path)
    assert gateway.progress.list(session_id="native-session")["items"][0]["status"] == "completed"


def test_read_todo_collects_only_complete_same_snapshot_pages_across_restart(tmp_path):
    scope = {"sessionId": "owner", "projectRoot": str(tmp_path)}
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    gateway.progress_writes.replace({**scope, "items": [{"id": "read", "title": "Read the source"}]})
    assert gateway.progress.list(session_id="owner")["items"][0]["status"] == "pending"
    gateway.progress_writes.update("read", {**scope, "status": "completed"})
    reopened = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    assert reopened.progress.list(session_id="owner")["items"][0]["status"] == "completed"


def test_runtime_progress_replace_rejects_duplicate_ids_without_changing_plan(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    scope = {"sessionId": "progress-owner", "projectRoot": str(tmp_path)}
    gateway.progress_writes.replace({**scope, "items": [{"id": "keep", "title": "Keep me"}]})
    before = gateway.progress.log_path.read_bytes()
    with pytest.raises(AgentGatewayError, match="duplicate progressId"):
        gateway.progress_writes.replace({**scope, "items": [
            {"id": "same", "title": "First"},
            {"progressId": "same", "title": "Second"},
        ]})
    assert gateway.progress.log_path.read_bytes() == before
    assert gateway.progress.list(session_id=scope["sessionId"])["items"][0]["title"] == "Keep me"


def test_unverified_todo_completion_reports_repairable_reason(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    scope = {"sessionId": "progress-owner", "projectRoot": str(tmp_path)}
    item = {"id": "inspect", "title": "Inspect the selected object", "status": "completed"}
    created = gateway.progress_writes.create({**scope, **item})
    replaced = gateway.progress_writes.replace({**scope, "items": [item]})
    updated = gateway.progress_writes.update("inspect", {**scope, "status": "completed"})
    for result in (created, replaced, updated):
        row = result.get("progress") or result["items"][0]
        assert row["status"] == "completed"
        assert "completionPending" not in result
    assert "completionPending" not in gateway.progress.list(session_id=scope["sessionId"])["items"][0]


def test_native_todo_retry_can_bind_an_earlier_receipt_without_rerunning_the_tool(tmp_path):
    from tests.test_native_runtime_gateway import call, finish, run, setup_gateway

    read = "vrcforge_read_text_file"
    replace = "vrcforge_progress_replace"
    opened = []

    def finish_directly(request):
        saved = gateway.progress.list(session_id="native-session")["items"][0]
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
                          gateway.progress_writes.replace, write=False)
    assert run(gateway, tmp_path)["plan"]["nextStep"] == "done"
    assert opened == ["README.txt"]


def test_progress_completion_is_owned_by_matching_receipts_across_replacement(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    scope = {"sessionId": "progress-owner", "projectRoot": str(tmp_path)}
    item = {"id": "inspect", "title": "Inspect the selected object"}
    completed = gateway.progress_writes.replace({**scope, "items": [{**item, "status": "completed"}]})["items"][0]
    assert completed["status"] == "completed"
    saved = gateway.progress_writes.replace({**scope, "items": [{**item, "status": "in_progress"}]})["items"][0]
    assert saved["status"] == "in_progress"
