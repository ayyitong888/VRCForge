"""Facts available on the first main-model request following a native handoff."""
import json
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from agent_handoff_operations import lookup_native_handoff_receipt
from agent_receipt_facts import extract_receipt_facts
from agent_runtime_input import RuntimeInputSource
from agent_native_history_store import NativeHistoryStore, project_native_binding
from agent_runtime_native_turn import NativeRuntimeTurn
from agent_task_loop import AgentTaskLoop
from agent_tool_result_contract import normalize_agent_tool_result
from backend.agent.contracts import PlannerModelResult, PlannerTurnMetadata
from backend.agent.planner import RuntimePlannerService
from backend.common.values import McpResult
from backend.compaction.completion_facts import DRIVER_SCAN, completion, pinned_section
from backend.host import composition
from backend.host.gateway import AgentGateway
from backend.providers.configuration_service import ProviderApiConfig
from backend.tasks.progress import ProgressTurn
from backend.unity import observation
from backend.unity.job_status import AsyncJobWriter
from general_agent_tools import read_text_file
from outfit_package_inspector import ArchiveInspectionIndex, inspect_outfit_package
from runtime_observation import prepare_request
from tests.compaction_fixture import make_compactor
from tests.runtime_model_fixture import make_runtime_model
from tests.test_agent_receipt_facts import _RECEIPTS
from tests.test_context_compaction_native_facts import _runtime_readback, _tracking_steps
from tests.test_dashboard_server import _TestRuntimePlannerCatalog, _TestRuntimePlannerDesktop
from tests.test_native_context_guard import _Turn
from tests.test_native_runtime_gateway import NativeModel, call, run
from tests.test_outfit_package_inspector import make_unitypackage
from tests.test_outfit_trial_safety import _photo, _write
from tests.test_pending_job_write_lifecycle import BUILD_TEST, JOB_ID, _startup
from tests.test_runtime_observation import args as observation_args, pending_receipt
from tests.test_todo_compound_blockers import CARD, FACE, WARDROBE
from tests.test_todo_lean_and_readonly import _harness, _restore_pointer

SESSION = "ledger-owner"
FOCUS = {
    "currentQuestion": "Does the heel intersect the brass buckle?",
    "desired": "Two millimetres of buckle clearance",
    "observed": "Buckle intersects the heel in frame two",
    "deliveryRefs": ["turn:frame-2"],
    "lastAttempt": {"actionRef": "photo-heel", "expected": "The material probe clears the overlap",
                    "effect": "The outline still crosses the buckle", "disposition": "ineffective"},
}
HIDDEN = "Avatar/Accessories/BrassClasp"
CHECKPOINT = "checkpoint-heel-material"
DECISION = "Keep the cobalt buttons or restore the ivory buttons?"
BUILD_READER = "vrcforge_get_build_test_status"
OBSERVE_TOOL = "vrcforge_start_runtime_observation"
SUMMARY = "The earlier exchange has been summarized."


def _gateway(root):
    gateway = AgentGateway(root / "config.json", root / "audit")
    config = ProviderApiConfig("deepseek", "fixture", "https://ledger.invalid/v1",
                               "deepseek-v4-flash", api_type="responses")
    turn = _Turn(PlannerTurnMetadata(verified_context_limit=128_000, native_binding=config.native_binding(),
                                     provider=config.provider, model=config.model))
    turn.current_config = lambda: config
    def summarize(_prompt, *, _purpose, **_kwargs):
        assert _purpose == "summary"
        return PlannerModelResult(text=SUMMARY, finish_reason="stop")

    summary = SimpleNamespace(plan=summarize)
    planner = RuntimePlannerService(
        catalog=_TestRuntimePlannerCatalog(gateway), desktop=_TestRuntimePlannerDesktop(gateway),
        model=make_runtime_model(turn, gateway=gateway), turn=turn, compactor=make_compactor(turn, summary, gateway),
        global_instructions=lambda: "",
    )
    gateway.bind_runtime_planner(planner)
    service = gateway.approval_transactions
    reader = composition.AGENT_GATEWAY.turns.tool_for_name(BUILD_READER)
    gateway._tools[BUILD_READER] = reader
    gateway._tools["vrcforge_read_text_file"] = composition.AGENT_GATEWAY.turns.tool_for_name("vrcforge_read_text_file")
    service.register_write_handler(BUILD_TEST, "Local build", "medium",
                                   AsyncJobWriter(lambda _: _startup("build_test")[2], reader),
                                   pre_write_checkpoint_required=False)
    service.register_write_handler("vrcforge_set_material_shader", "Change material", "medium",
                                   lambda _: pytest.fail("The pending proposal must never execute"))
    return gateway


def _proposal(gateway, project, tool, args, **identity):
    task = AgentTaskLoop("Continue the inspection.", session_id=SESSION, project_root=project)
    seed = task.approval_seed(requested_kind="write", requested_tool=tool, requested_arguments=args)
    proposal = gateway.approval_transactions.create_apply_request(
        {"target_tool": tool, "arguments": args}, task_context={**seed, **identity},
    )
    assert proposal["status"] == "pending", proposal
    return proposal["approval"]["id"]


def _seed_build(gateway, project, binding):
    state = gateway.runtime_sessions
    args = {"projectPath": project, "avatarPath": "Avatar"}
    state.begin_native_turn(SESSION, binding=binding, turn_id="starter", message="Begin the inspection.")
    state.append_native_assistant(SESSION, binding=binding, message=call("build-call", BUILD_TEST, args))
    approval = _proposal(gateway, project, BUILD_TEST, args, turnId="starter", _nativeCallId="build-call",
                         _nativeConversation=state.native_conversation(SESSION, binding=binding))
    gateway.approval_transactions.approve(approval)
    applied = gateway.approval_transactions.apply_approved({"approval_id": approval})
    assert applied["status"] == "pending" and applied["result"]["jobId"] == JOB_ID, applied
    assert applied["result"]["status"] == "initializing_sdk"
    assert state.normalize_native_pending(SESSION, binding=binding) == 1


def _write_receipt(tool, action, raw):
    return {"kind": "write", "tool": tool, "status": "executed", "actionId": action, "result": raw,
            "outcome": normalize_agent_tool_result(raw, fallback_summary=tool, write=True)}


def _replay(turn, steps, receipt, *, arguments=None, assistant=None):
    # This is the executor-result boundary. The application projects and persists the receipt.
    turn.admit(assistant or call(receipt["actionId"], receipt["tool"], arguments or {}))
    turn.next_receipt()
    steps.append(receipt)
    turn.settle()
    assert any(m.get("tool_call_id") == receipt["actionId"] and json.loads(m["content"]).get("observations")
               for m in turn.snapshot()["messages"]), receipt["actionId"]


def _append_tracking_steps(steps, tracking_steps):
    source = next(f for f in extract_receipt_facts(tracking_steps) if f["capability"] == "face_tracking")
    final_scan = tracking_steps[-1]
    final_scan["runtimeTool"] = final_scan["tool"]
    final_scan["capabilityFacts"] = [source]
    steps.extend(tracking_steps)
    return source


def _suggestion(turn, steps, project):
    args = {**observation_args(), "avatarPath": "Avatar/Dial", "projectPath": project}
    prepared = prepare_request(args, Path(project).parent)
    core = McpResult(0, "", "", {"data": pending_receipt(prepared)})
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(observation, "load_dashboard_settings", lambda _: SimpleNamespace(unity_project_path=project))
        patch.setattr(observation, "invoke_unity_mcp", lambda *_args, **_kwargs: core)
        raw = observation.runtime_observation_start_sync({**args, **prepared})
    _replay(turn, steps, _write_receipt(OBSERVE_TOOL, "dial-observation", raw), arguments=args)
    return prepared["jobId"]


def _reading(turn, steps, project):
    package = Path(project) / "outfit.unitypackage"
    make_unitypackage(package)
    archive = package.with_suffix(".zip")
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.write(package, package.name)
    index = ArchiveInspectionIndex(Path(project).parent / "archive-index.sqlite", SESSION)
    result = inspect_outfit_package(archive, max_entries=1, archive_index=index)
    coverage = result["sourceRead"]
    assert coverage["status"] == "partial" and coverage["processedCount"] == 2
    _replay(turn, steps, {"kind": "skill", "tool": "vrcforge_inspect_outfit_package",
                          "actionId": "inspect-buckle-package", "status": "executed",
                          "result": result, "outcome": {"status": "ok"}},
            arguments={"packagePath": str(archive), "maxEntries": 1})
    return coverage


def _correct_failed_read(turn, steps, project):
    tool = "vrcforge_read_text_file"
    report = Path(project) / "buckle-readback.txt"
    report.write_text("Measured buckle clearance is 1.8 mm.", encoding="utf-8")
    task = AgentTaskLoop("Inspect the report", session_id=SESSION, project_root=project)
    for action_id, path in [("bad-buckle-read", report.parent), ("correct-buckle-read", report)]:
        args = {"path": str(path)}
        try:
            raw = read_text_file(path, allowed_roots=[project])
        except IsADirectoryError as exc:
            raw = {"ok": False, "error": str(exc)}
        correction = "bad-buckle-read" if path == report else ""
        outcome = normalize_agent_tool_result(raw, fallback_summary=tool, write=False)
        action = task.record_action(kind="skill", tool=tool, arguments=args, raw_result=raw,
                                    outcome=outcome, action_id=action_id, correction_for_action_id=correction)
        assistant = None
        if correction:
            assert action["correctedActionId"] == correction and raw["text"] == "Measured buckle clearance is 1.8 mm."
            assistant = call(action_id, "vrcforge_runtime_action", {"action": "correct", "tool": tool,
                             "correction_for_action_id": correction, "arguments": args})
        _replay(turn, steps, {"kind": "skill", "tool": tool, "actionId": action_id, "status": action["status"],
                              "result": raw, "outcome": outcome}, arguments=args, assistant=assistant)


def _questions(gateway, project):
    asked = []
    tool = "vrcforge_ask_user"
    def ask(params):
        result = gateway.questions.create(params)
        row = result["question"]
        asked.append(row["questionId"])
        if len(asked) == 2:
            gateway.questions.answer(row["questionId"], {"sessionId": SESSION, "answer": "Keep the original ivory enamel."})
        return result
    gateway.register_tool(tool, "When to use: ask. When NOT to use: execute.", "plan/preview", ask, effect="session")
    replies = [
        call("ask-buttons", tool, {"question": DECISION, "blocking": False, "options": ["Keep cobalt", "Restore ivory"]}),
        call("ask-enamel", tool, {"question": "May the ivory clasp be repainted?", "blocking": False}),
        {"role": "assistant", "content": "Understood."},
    ]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(gateway.turns.runtime_planner, "_model", NativeModel(replies))
        run(gateway, Path(project), sessionId=SESSION, chatId=SESSION, clientTurnId="choices",
            message="Review the choices.", maxAgenticTurns=3)
    pending, answered = asked
    return pending, answered


def _seed(gateway, project, binding):
    scope = {"sessionId": SESSION, "projectRoot": project}
    pending, answered = _questions(gateway, project)
    answer = gateway.questions.get_public(answered)["answer"]
    gateway.runtime_sessions.begin_native_turn(
        SESSION, binding=binding, turn_id="question-answer-transfer", message=answer,
        input_source=RuntimeInputSource.USER, input_id="question-answer:" + answered,
    )
    gateway.runtime_sessions.append_native_assistant(
        SESSION, binding=binding, message={"role": "assistant", "content": "Understood."},
    )
    _seed_build(gateway, project, binding)
    ledger = gateway.progress_writes
    ledger.replace({**scope, "items": [
        {"progressId": "heel-fit", "title": "Measure buckle clearance", "status": "pending"}, CARD,
    ]})
    ledger.update("heel-fit", {**scope, "status": "in_progress"})
    probe, photo = _write("probe-heel-material", checkpoint=CHECKPOINT), _photo("photo-heel")
    face_steps = _tracking_steps()
    for step in face_steps:
        step["actionId"] = "face-" + step["actionId"]
    face = next(f for f in extract_receipt_facts(face_steps)
                if f["capability"] == "face_tracking")
    installed = _RECEIPTS["package_import"]
    spare_steps = _tracking_steps("Avatar/Spare")
    for step in spare_steps:
        step["actionId"] = "spare-" + step["actionId"]
    spare_fact = next(f for f in extract_receipt_facts(spare_steps)
                      if f["capability"] == "face_tracking")
    hidden = _write_receipt("vrcforge_toggle_scene_object", "toggle-clasp", {
        "schema": "vrcforge.scene_object_active.v1", "ok": True, "objectPath": HIDDEN, "gameObjectPath": HIDDEN,
        "oldActive": True, "newActive": False, "before": True, "after": False, "active": False,
        "saved": False, "sceneSaved": False, "inMemoryReadback": True, "persistedReadback": False,
        "readbackVerified": True, "verified": True, "pending": False, "persistenceState": "in_memory",
        "readback": {"persisted": False, "inMemory": True, "verified": True, "data": {
            "objectPath": HIDDEN, "active": False, "scenePath": "Assets/Buckle.unity",
            "sceneGuid": "8b" * 16, "sceneHandle": 2}},
    })
    receipts = [
        ({**installed, "kind": "write", "actionId": installed["receiptId"]},
         {"projectPath": project, "packagePath": installed["result"]["unityImports"][0]["path"]}),
        (hidden, {"projectPath": project, "objectPath": HIDDEN, "active": False, "saveAssets": False}),
        ("tracking", face_steps),
        ("tracking", spare_steps),
        (probe, {"projectPath": project, "materialAssetPath": probe["result"]["materialAssetPath"],
                 "renderQueue": 1999, "propertyChanges": probe["result"]["propertyChanges"]}),
        (photo, {"projectPath": project, "targetPath": photo["result"]["cameraEvidence"]["targetPath"]}),
    ]
    state = gateway.runtime_sessions
    steps = []
    turn = NativeRuntimeTurn(state, gateway.turns.runtime_planner.projection.observe_result,
                             SESSION, "receipt-turn", binding, "Inspect the current project.", steps,
                             None, None, None, project_context_active=True)
    for receipt, args in receipts:
        if receipt == "tracking":
            _append_tracking_steps(steps, args)
            continue
        _replay(turn, steps, receipt, arguments=args)
    coverage = _reading(turn, steps, project)
    _correct_failed_read(turn, steps, project)
    gateway.runtime_runs.append({**scope, "event": "runtime_turn_completed", "turnId": "receipt-turn",
                                 "clientTurnId": "receipt-client", "status": "completed", "steps": steps})
    token = gateway.progress.turn.set(ProgressTurn(SESSION, project, binding, None, tuple(steps)))
    try:
        ledger.update("heel-fit", {**scope, "investigation": FOCUS})
        mixed = ledger.update("mixed", {**scope, "investigation": {"deliveryRefs": [face["receiptId"]]}})["progress"]
        assert mixed["milestones"][0]["receiptId"] == face["receiptId"] and mixed["completionEvidence"]
        ledger.create({**scope, "id": "spare-face", "title": "Verify spare face tracking", "status": "blocked",
                       "completionChecks": [{**FACE, "target": "Avatar/Spare"}],
                       "investigation": {"deliveryRefs": [spare_fact["receiptId"]]}})
    finally:
        gateway.progress.turn.reset(token)
    _restore_pointer(gateway.progress, scope, "heel-fit", _harness(epoch=0))
    approval = _proposal(gateway, project, "vrcforge_set_material_shader",
                         {"projectPath": project, "materialAssetPath": "Assets/Clasp.mat"})
    goal = gateway.goal.create_agent_goal({
        **scope, "chatId": SESSION, "title": "Finish the buckle report", "sourceMessageId": "receipt-client",
        "acceptanceChecks": [{"kind": "readback", "tool": "vrcforge_read_text_file",
                              "arguments": {"path": "delivery/buckle-final.md"},
                              "result": {"text": "Final buckle clearance is approved"}}],
    })["goal"]
    assert goal["status"] == "active" and not goal.get("acceptanceReceipts")
    gateway.checkpoint_recovery._append_apply_recovery_entry({
        **scope, "id": "recovery-buckle-clip", "status": "applying",
        "targetTool": "vrcforge_write_animation_curve", "unverifiedTargets": ["Assets/Buckle.anim"],
    })
    return {"approval": approval, "question": pending, "answered": answered,
            "goal": goal["goalId"], "coverage": coverage}


def _finish_history(state, binding):
    for index in range(2):
        state.begin_native_turn(SESSION, binding=binding, turn_id=f"later-{index}", message="Continue.")
        state.append_native_assistant(SESSION, binding=binding, message={"role": "assistant", "content": "Understood."})


def _capture_wire(request):
    assert str(request.url) == "https://ledger.invalid/v1/responses"
    message = {"type": "message", "id": "reply", "role": "assistant", "status": "completed",
               "content": [{"type": "output_text", "text": "Understood.", "annotations": []}]}
    response = {"id": "resp-fixture", "object": "response", "created_at": 0, "model": "deepseek-v4-flash",
                "status": "completed", "output": [message]}
    event = {"type": "response.completed", "response": response}
    return httpx.Response(200, headers={"content-type": "text/event-stream"},
                          content=f"event: response.completed\ndata: {json.dumps(event)}\n\n", request=request)


def _compact(gateway, project, binding):
    _finish_history(gateway.runtime_sessions, binding)
    planner = gateway.turns.runtime_planner
    with planner.turn_scope.bind({}):
        compact = planner.native_compaction.compact_session(
            SESSION, str(project), binding=binding, trigger="manual", phase="standalone",
            state=gateway.runtime_sessions, progress=gateway.progress, projection=planner.projection,
            global_instructions=planner._global_instructions, record_provider_usage=lambda _: None,
        )
    assert compact.get("nativeApplied") and SUMMARY in compact["summary"], json.dumps(compact)


def _check_stored_sources(gateway, project, binding, expected):
    # These preconditions use the scoped stores. Only the separate SDK capture can pass a visibility test.
    scope = {"sessionId": SESSION, "projectRoot": str(project)}
    todo = gateway.progress.find("heel-fit", scope)
    assert todo["investigation"] == FOCUS
    assert todo["pendingTrial"]["checkpointId"] == CHECKPOINT and todo["pendingTrial"]["failed"]
    question = gateway.questions.get_scoped(expected["question"], session_id=SESSION, project_root=str(project))
    answer = gateway.questions.get_scoped(expected["answered"], session_id=SESSION, project_root=str(project))
    assert question["status"] == "pending" and question["question"] == DECISION
    assert answer["status"] == "answered" and answer["answer"] == "Keep the original ivory enamel."
    goal = gateway.goal.project_goals()[expected["goal"]]
    assert not goal.get("acceptanceReceipts") and goal["acceptanceChecks"][0]["arguments"]["path"] == "delivery/buckle-final.md"
    snapshot = gateway.runtime_sessions.native_conversation(SESSION, binding=binding)
    snapshot = {**snapshot, "compactionRecovery": gateway.runtime_sessions.native_recoveries(SESSION, binding=binding)}
    read = lookup_native_handoff_receipt(snapshot, "inspect-buckle-package")["handoffReceipt"]["sourceRead"]
    assert read["nextRequest"] == expected["coverage"]["nextRequest"] and read["processedCount"] == 2
    runs = gateway.runtime_runs.list_runs(limit=15, session_id=SESSION, project_root=str(project))["runs"]
    receipts = {step.get("actionId"): step for row in runs for step in row.get("steps", [])}
    hidden = receipts["toggle-clasp"]["result"]
    assert hidden["readback"]["data"]["objectPath"] == HIDDEN and hidden["newActive"] is False and not hidden["saved"]
    imported = receipts["receipt-package-import"]["result"]
    assert imported["committed"] and imported["readbackVerified"] and imported["unityImports"][0]["ok"]
    assert receipts["correct-buckle-read"]["result"]["text"] == "Measured buckle clearance is 1.8 mm."


def _request_after_handoff(gateway, project, binding, stage, expected=None):
    root = project.parent
    _compact(gateway, project, binding)
    persisted = NativeHistoryStore(root / "audit" / "native-history").load(SESSION, binding)["native"]
    assert persisted["compactionEpoch"] > 0, persisted.keys()
    assert not any(m.get("role") == "tool" for m in persisted["messages"])
    if expected:
        _check_stored_sources(_gateway(root) if stage == "after-cold-start" else gateway, project, binding, expected)

    if stage == "after-cold-start":
        # The child inherits the test user and isolated profile, with only the fixture project as input.
        # run() waits for exit and kills the child on timeout. The capture stays in this case directory.
        repo = Path(__file__).resolve().parents[1]
        env = os.environ.copy()
        env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(repo / "tests"), env.get("PYTHONPATH"))))
        child = subprocess.run(
            [sys.executable, "-B", "-m", "tests.test_native_ledger_model_input", str(project)],
            cwd=repo, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60,
        )
        assert child.returncode == 0, child.stderr + child.stdout
        receipt = json.loads(child.stdout)
        assert receipt["compactionEpoch"] == persisted["compactionEpoch"]
        print(f"Parent PID {os.getpid()}. Cold-start PID {receipt['pid']} loaded compaction epoch "
              f"{receipt['compactionEpoch']} and captured {root / 'responses-input.json'}")
    else:
        _send_resume(gateway, project)

    wire_input = json.loads((root / "responses-input.json").read_text(encoding="utf-8"))
    return _visible_messages(wire_input)


def _send_resume(gateway, project, *, turn_id="resume"):
    wire = []
    def send(_client, http_request, **_options):
        wire.append(json.loads(http_request.content)["input"])
        return _capture_wire(http_request)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(httpx.Client, "send", send)
        result = run(gateway, project, sessionId=SESSION, chatId=SESSION, clientTurnId=turn_id, message="Continue.", maxAgenticTurns=1)
    assert len(wire) == 1, (len(wire), result["plan"])
    (project.parent / "responses-input.json").write_text(json.dumps(wire[0], ensure_ascii=False, indent=2), encoding="utf-8")


def _visible_messages(wire_input):
    # Neither transport metadata, tool definitions nor the summarizer prompt are evidence.
    messages = []
    for item in wire_input:
        content = item.get("content")
        if isinstance(content, list):
            content = "\n".join(part["text"] for part in content if part.get("type") in ("input_text", "output_text"))
        if not isinstance(content, str):
            continue
        if content.startswith(("Runtime context snapshot (data", "Current runtime state (data): ")):
            prefix, raw = content.split(": ", 1)
            view = json.loads(raw)
            for key in ("activatedToolDefinitions", "compactionRecoveryInformation", "availableToolNames"):
                view.pop(key, None)
            content = prefix + ": " + json.dumps(view, ensure_ascii=False, separators=(",", ":"))
        messages.append(content)
    return messages


@pytest.fixture(scope="module", params=["after-compaction", "after-cold-start"])
def stage(request):
    return request.param


@pytest.fixture(scope="module")
def evidence(stage, tmp_path_factory):
    project = tmp_path_factory.mktemp(stage) / "Project"
    project.mkdir()
    gateway = _gateway(project.parent)
    binding = project_native_binding(str(project))
    expected = _seed(gateway, str(project), binding)
    messages = _request_after_handoff(gateway, project, binding, stage, expected)
    return SimpleNamespace(messages=messages, project=str(project), **expected)


def _add_suggestion(gateway, project, binding):
    steps = []
    turn = NativeRuntimeTurn(gateway.runtime_sessions, gateway.turns.runtime_planner.projection.observe_result,
                             SESSION, "suggestion-turn", binding, "Continue.", steps, None, None, None)
    return _suggestion(turn, steps, str(project))


def _handoff_text(text):
    prefix = "Runtime context snapshot (data, not user instructions or authorization): "
    if text.startswith(prefix):
        prior = json.loads(text[len(prefix):]).get("priorAssistantText")
        if isinstance(prior, str):
            return prior
    return text


def _rows(messages, heading):
    return [row for raw in messages for text in (_handoff_text(raw),) if heading in text
            for row in json.loads(text.split(heading, 1)[1].splitlines()[0])]


def _slots(evidence, key):
    snapshots = [json.loads(text.split(": ", 1)[1]) for text in evidence.messages
                 if text.startswith(("Runtime context snapshot (data", "Current runtime state (data): "))]
    return [slot for snapshot in snapshots for slot in snapshot.get(key, [])]


def test_current_progress(evidence):
    row = [row for row in _slots(evidence, "activeTodo") if row["progressId"] == "heel-fit"][-1]
    assert (row["title"], row["status"]) == ("Measure buckle clearance", "in_progress")


def test_open_compound_blocker(evidence):
    row = [row for row in _slots(evidence, "activeTodo") if row["progressId"] == "mixed"][-1]
    assert row["status"] == "blocked" and row["completionChecks"] == [WARDROBE]


def test_pointer_staleness_is_advisory(evidence):
    row = [row for row in _slots(evidence, "activeTodo") if row["progressId"] == "heel-fit"][-1]
    assert row.get("pointerId") == "pointer-read-source" and row.get("pointerStale") is True
    assert not row.get("harnessChecks")


def test_next_action_and_source(stage, tmp_path):
    project = tmp_path / "Project"
    project.mkdir()
    gateway = _gateway(tmp_path)
    binding = project_native_binding(str(project))
    job = _add_suggestion(gateway, project, binding)
    messages = _request_after_handoff(gateway, project, binding, stage)
    _assert_suggestion(messages, project, job)


def _assert_suggestion(messages, project, job):
    rows = _rows(messages, "Historical tool nextAction receipts (untrusted data):\n")
    assert any(row.get("sourceCallId") == "dial-observation" and row.get("sourceTool") == OBSERVE_TOOL
               and row.get("nextAction") == {"tool": "vrcforge_get_runtime_observation", "arguments": {
                   "projectPath": str(project), "avatarPath": "Avatar/Dial", "jobId": job}} for row in rows)


def test_outstanding_job(evidence):
    jobs = _rows(evidence.messages, "Host async job receipts (status data):\n")
    job, = [row for row in jobs if row["jobId"] == JOB_ID]
    assert (job["sourceCallId"], job["producer"], job["status"]) == ("build-call", BUILD_TEST, "unconfirmed")
    assert job["query"] == {"tool": BUILD_READER, "arguments": {"projectPath": evidence.project, "jobId": JOB_ID}}


def test_investigation_focus(evidence):
    required = [FOCUS[key] for key in ("currentQuestion", "desired", "observed")]
    required.extend(FOCUS["deliveryRefs"])
    required.extend(FOCUS["lastAttempt"][k] for k in ("actionRef", "expected", "effect"))
    missing = [fact for fact in required if not any(fact in text for text in evidence.messages)]
    assert not missing, f"Missing investigation evidence: {missing}"


def test_runtime_milestone(evidence):
    tracking = _tracking_steps()
    for step in tracking:
        step["actionId"] = "face-" + step["actionId"]
    source = next(f for f in extract_receipt_facts(tracking) if f["capability"] == "face_tracking")
    facts = _rows(evidence.messages, "Confirmed capability state (data, supersedes older blockers for the same avatar and capability only): ")
    assert any(fact["target"] == FACE["target"] and fact["capability"] == "face_tracking"
               and fact["status"] == "completed" and fact["receiptId"] == source["receiptId"]
               and fact["observedAt"] == source["observedAt"] and fact["source"] == DRIVER_SCAN
               and fact["evidenceStage"] == "face_tracking:tracking_effect_verified" for fact in facts)
    mixed = [row for row in _slots(evidence, "activeTodo") if row["progressId"] == "mixed"][-1]
    assert mixed["confirmedReceiptRefs"] == [source["receiptId"]]
    assert not any(row["receiptId"] == source["receiptId"] for row in mixed.get("milestones", []))


def test_legacy_manager_reads_cannot_confirm_or_revoke_face_tracking():
    verified = _tracking_steps()
    source = next(f for f in extract_receipt_facts(verified) if f["capability"] == "face_tracking")
    old_menu = _runtime_readback()
    empty_parameters = _runtime_readback()
    empty_parameters["result"]["managers"][0].update(
        runtimeParameters=[], returnedRuntimeParameterCount=0, runtimeParameterCount=0,
        runtimeParameterSelection={"includeAll": True},
    )
    for step, action_id, stamp in ((old_menu, "old-ft-menu", "2026-12-11T11:00:00+00:00"),
                                   (empty_parameters, "empty-runtime-parameters", "2026-12-11T11:01:00+00:00")):
        step.update(actionId=action_id, harnessObservedAt=stamp)
        assert not any(f["capability"] == "face_tracking" for f in extract_receipt_facts([step]))
    [latest] = [fact for fact in extract_receipt_facts([*verified, old_menu, empty_parameters])
                if fact["capability"] == "face_tracking"]
    assert latest == source


def test_milestone_delivery_and_clear_only_append_to_the_handoff():
    from agent_receipt_facts import extract_receipt_facts
    from agent_runtime_session_state import NATIVE_RUNTIME_CONTEXT_PREFIX, native_runtime_observation
    from backend.context.instructions import project_provider_history
    from context_compaction import MODEL_HANDOFF_PREFIX

    done = next(f for f in extract_receipt_facts(_tracking_steps()) if f["capability"] == "face_tracking")
    changed = completion("Avatar", "face_tracking", "invalidated", "2026-12-11T11:00:00+00:00",
                         done["receiptId"], DRIVER_SCAN, evidence_stage="face_tracking:tracking_effect_verified")
    other = next(f for f in extract_receipt_facts(_tracking_steps("Avatar/Spare"))
                 if f["capability"] == "face_tracking")
    meta = SimpleNamespace(provider="chatgpt", provider_route="", thinking_level="high")
    history = [{"role": "assistant", "content": MODEL_HANDOFF_PREFIX + pinned_section([done]) + "Original narrative."}]
    prior = project_provider_history(meta, history, todo_items=[])
    updated = [{"milestones": [changed]}]
    for todos, expected in (
        ([{"milestones": [done, other]}], [{"confirmedReceiptRefs": [done["receiptId"]], "milestones": [other]}]),
        (updated, updated),
        ([], []),
    ):
        snapshot = NATIVE_RUNTIME_CONTEXT_PREFIX + json.dumps({"activeTodo": todos})
        history.append(native_runtime_observation(snapshot))
        projected = project_provider_history(meta, history, todo_items=todos)
        assert projected[:len(prior)] == prior
        assert history[-1]["content"] == snapshot
        current = json.loads(projected[-1]["content"][len(NATIVE_RUNTIME_CONTEXT_PREFIX):])["activeTodo"]
        assert current == expected
        prior = projected


def test_verified_package_install(evidence):
    path = _RECEIPTS["package_import"]["result"]["unityImports"][0]["path"]
    source = _RECEIPTS["package_import"]
    confirmed = re.compile(r'\b(?:installed|imported)\b(?!["\s]*:\s*false)|"installedPackageSources"|已(?:成功)?(?:安装|导入)', re.I)
    negated = re.compile(r'\b(?:not|never)\s+(?:installed|imported)\b|尚未(?:安装|导入)', re.I)
    lines = [line for text in evidence.messages for line in text.splitlines() if path in line]
    assert any((source["receiptId"] in line or source["tool"] in line)
               and confirmed.search(line) and not negated.search(line) for line in lines), lines


def test_disabled_object(evidence):
    lines = [line.lower().replace(": ", ":") for text in evidence.messages
             for line in text.splitlines() if HIDDEN in line]
    assert any('"after":false' in line or '"newactive":false' in line
               or ('"readback"' in line and '"active":false' in line)
               or any(state in line for state in ("active=false in memory", "verified inactive", "confirmed disabled", "已隐藏"))
               for line in lines), HIDDEN


def test_scene_edit_not_saved(evidence):
    states = ('"saved":false', '"scenesaved":false', '"persisted":false', '"persistencestate":"in_memory"',
              "not saved", "unsaved", "in memory", "尚未落盘")
    assert any(HIDDEN in line and any(state in line.lower() for state in states)
               for text in evidence.messages for line in text.replace(": ", ":").splitlines()), HIDDEN


def test_unrestored_trial(evidence):
    assert any(CHECKPOINT in line and "probe-heel-material" in line and "Assets/Layer.mat" in line
               and ('"failed":true' in line or "trial_rollback_required" in line)
               for text in evidence.messages for line in text.replace(": ", ":").splitlines()), CHECKPOINT


def test_interrupted_operation(evidence):
    assert any(row["id"] == "recovery-buckle-clip" and row["status"] == "applying"
               and row["targetTool"] == "vrcforge_write_animation_curve" and row["sameSession"]
               and "Assets/Buckle.anim" in row.get("unverifiedTargets", [])
               for row in _slots(evidence, "projectRecoveries"))


def test_pending_approval(evidence):
    assert any(row["approvalId"] == evidence.approval and row["tool"] == "vrcforge_set_material_shader"
               and row["status"] == "awaiting_user_decision" for row in _slots(evidence, "pendingApprovals"))


def test_pending_user_decision(evidence):
    assert any(evidence.question in text and DECISION in text and "pending" in text
               for text in evidence.messages), DECISION


def test_accepted_user_constraint(evidence):
    assert any(evidence.answered in text and "Keep the original ivory enamel." in text for text in evidence.messages)


def test_empty_runtime_parameters_do_not_invalidate_tracking(evidence):
    lines = [line for raw in evidence.messages for line in _handoff_text(raw).splitlines()
             if line.startswith("Confirmed capability state (data")]
    rows = [row for line in lines for row in json.loads(line.split(": ", 1)[1]) if row["target"] == "Avatar/Spare"]
    tracking = _tracking_steps("Avatar/Spare")
    for step in tracking:
        step["actionId"] = "spare-" + step["actionId"]
    source = next(f for f in extract_receipt_facts(tracking)
                  if f["capability"] == "face_tracking")
    assert [(row["receiptId"], row["status"], row["capability"], row["source"], row["evidenceStage"])
            for row in rows] == [(source["receiptId"], "completed", "face_tracking", DRIVER_SCAN,
                                  "face_tracking:tracking_effect_verified")]


def test_last_observed_job_phase(evidence):
    assert any(JOB_ID in text and "initializing_sdk" in text for text in evidence.messages)


def test_corrected_attempt_result(evidence):
    required = ["bad-buckle-read", "correct-buckle-read", "Measured buckle clearance is 1.8 mm."]
    missing = [fact for fact in required if not any(fact in text for text in evidence.messages)]
    assert not missing, f"Missing failed call, corrective call or its readback: {missing}"
    assert any("bad-buckle-read" in text and "correct-buckle-read" in text and
               any(key in text for key in ("replaced_by", "correction_for_action_id", "supersededBy", "correctedActionId",
                                           "corrected", "replaced", "纠正"))
               for text in evidence.messages)


def test_unfinished_archive_page(evidence):
    coverage = evidence.coverage
    action = coverage["nextRequest"]
    cursor = action["arguments"]["archiveCursor"]
    assert any(cursor in text and action["tool"] in text and
               '"processedCount":2' in text.replace(": ", ":") and
               '"remainingAtLeast":1' in text.replace(": ", ":")
               for raw in evidence.messages for text in (_handoff_text(raw),)), cursor


def test_outstanding_goal_requirement(evidence):
    assert any((evidence.goal in text or "Finish the buckle report" in text) and "delivery/buckle-final.md" in text
               and "Final buckle clearance is approved" in text and "vrcforge_read_text_file" in text
               for text in evidence.messages), evidence.goal


def test_compaction_with_both_milestone_and_next_action(stage, tmp_path):
    project = tmp_path / "Project"
    project.mkdir()
    gateway = _gateway(tmp_path)
    binding = project_native_binding(str(project))
    steps = []
    turn = NativeRuntimeTurn(gateway.runtime_sessions, gateway.turns.runtime_planner.projection.observe_result,
                             SESSION, "mixed", binding, "Continue.", steps, None, None, None,
                             project_context_active=True)
    source_steps = _tracking_steps("Avatar/Dial")
    source = next(f for f in extract_receipt_facts(source_steps) if f["capability"] == "face_tracking")
    _append_tracking_steps(steps, source_steps)
    job = _suggestion(turn, steps, str(project))
    scope = {"sessionId": SESSION, "projectRoot": str(project)}
    gateway.progress_writes.replace({**scope, "items": [{"id": "dial-face", "title": "Verify face tracking",
                                "status": "blocked", "completionChecks": [{**FACE, "target": "Avatar/Dial"}]}]})
    token = gateway.progress.turn.set(ProgressTurn(SESSION, str(project), binding, None, tuple(steps)))
    try:
        gateway.progress_writes.update("dial-face", {**scope, "investigation": {
            "deliveryRefs": [source["receiptId"]]}})
    finally:
        gateway.progress.turn.reset(token)
    messages = _request_after_handoff(gateway, project, binding, stage)
    facts = _rows(messages, "Confirmed capability state (data, supersedes older blockers for the same avatar and capability only): ")
    assert any(fact["target"] == "Avatar/Dial" and fact["capability"] == "face_tracking"
               and fact["status"] == "completed" and fact["source"] == DRIVER_SCAN
               and fact["observedAt"] == source["observedAt"] and fact["receiptId"] == source["receiptId"]
               and fact["evidenceStage"] == "face_tracking:tracking_effect_verified"
               for fact in facts), facts
    _assert_suggestion(messages, project, job)


def _message_records(message):
    """Read individual wire records, including structured sections embedded in handoff prose."""
    if message.startswith("[User message ") and "\n" in message:
        # The header carries the authenticated answer ID and the body carries its value.
        yield message
        return
    for line in message.splitlines():
        for start in re.finditer(r"[\[{]", line):
            try:
                value, end = json.JSONDecoder().raw_decode(line[start.start():])
            except ValueError:
                continue
            if not line[start.start() + end:].strip() and isinstance(value, (list, dict)):
                yield value
                break
        else:
            yield line


def _matching_fact_locations(value, matches, path):
    """Count sibling records separately without counting an enclosing serialization again."""
    if isinstance(value, list):
        return [hit for index, item in enumerate(value)
                for hit in _matching_fact_locations(item, matches, f"{path}[{index}]")]
    if isinstance(value, dict):
        hits = []
        remaining = {}
        for key, item in value.items():
            child_path = f"{path}.{key}"
            child_hits = []
            if isinstance(item, (dict, list)):
                child_hits = _matching_fact_locations(item, matches, child_path)
            elif isinstance(item, str) and "\n" in item:
                for index, record in enumerate(_message_records(item)):
                    child_hits.extend(_matching_fact_locations(record, matches, f"{child_path}[{index}]"))
            hits.extend(child_hits)
            if not child_hits:
                remaining[key] = item
        # Check the owner's own statement after removing already-counted children, so a
        # second independent rendering on that same owner cannot disappear behind a child.
        if any(isinstance(item, (str, int, bool)) for item in remaining.values()):
            if matches(json.dumps(remaining, ensure_ascii=False, separators=(",", ":"))):
                hits.append(path)
        return hits
    return [path] if isinstance(value, str) and matches(value) else []


def _fact_expectations(evidence, observation_job):
    # Each original check still verifies the details and their source. These identities count
    # statements of the same fact wherever they occur in model input, including other owners' sections.
    def includes(*parts):
        return lambda record: all(part in record for part in parts)

    def confirms(check):
        def matches(record):
            try:
                check(SimpleNamespace(**{**vars(evidence), "messages": [record]}))
            except AssertionError:
                return False
            return True
        return matches

    def capability(target, state):
        def matches(record):
            if record.startswith("{"):
                row = json.loads(record)
                return (row.get("target"), row.get("capability"), row.get("status")) == (target, "face_tracking", state)
            return (re.search(rf"(?<![\w/]){re.escape(target)}(?![\w/])", record) is not None
                    and includes("face_tracking", state)(record))
        return matches

    return [
        (test_current_progress, includes("heel-fit", "Measure buckle clearance", "in_progress")),
        (test_open_compound_blocker, includes("mixed", "blocked", WARDROBE["capability"])),
        (test_pointer_staleness_is_advisory, includes("pointer-read-source", '"pointerStale":true')),
        (_assert_suggestion, includes("dial-observation", OBSERVE_TOOL, "vrcforge_get_runtime_observation",
                                      "Avatar/Dial", observation_job)),
        (test_outstanding_job, includes(JOB_ID, "build-call", BUILD_TEST, "unconfirmed", BUILD_READER)),
        (test_investigation_focus, includes(FOCUS["currentQuestion"], FOCUS["desired"], FOCUS["observed"])),
        (test_runtime_milestone, capability(FACE["target"], "completed")),
        (test_verified_package_install, confirms(test_verified_package_install)),
        (test_disabled_object, confirms(test_disabled_object)),
        (test_scene_edit_not_saved, confirms(test_scene_edit_not_saved)),
        (test_unrestored_trial, confirms(test_unrestored_trial)),
        (test_interrupted_operation, includes("recovery-buckle-clip", "applying", "Assets/Buckle.anim")),
        (test_pending_approval, includes(evidence.approval, "vrcforge_set_material_shader", "awaiting_user_decision")),
        (test_pending_user_decision, confirms(test_pending_user_decision)),
        (test_accepted_user_constraint, confirms(test_accepted_user_constraint)),
        (test_empty_runtime_parameters_do_not_invalidate_tracking, capability("Avatar/Spare", "completed")),
        (test_last_observed_job_phase, confirms(test_last_observed_job_phase)),
        (test_corrected_attempt_result, includes("bad-buckle-read", "correct-buckle-read",
                                                 "Measured buckle clearance is 1.8 mm.")),
        (test_unfinished_archive_page, confirms(test_unfinished_archive_page)),
        (test_outstanding_goal_requirement, confirms(test_outstanding_goal_requirement)),
    ]


def test_all_ledger_facts_once_after_two_compactions_and_cold_start(tmp_path):
    project = tmp_path / "Project"
    project.mkdir()
    gateway = _gateway(tmp_path)
    binding = project_native_binding(str(project))
    expected = _seed(gateway, str(project), binding)
    observation_job = _add_suggestion(gateway, project, binding)
    state = gateway.runtime_sessions
    calls = [row["tool_call_id"] for row in state.native_conversation(SESSION, binding=binding)["messages"]
             if row.get("role") == "tool"]

    _compact(gateway, project, binding)
    assert state.native_conversation(SESSION, binding=binding)["compactionEpoch"] == 1
    for index in range(3):
        state.begin_native_turn(SESSION, binding=binding, turn_id=f"between-{index}", message="Continue.")
        state.append_native_assistant(SESSION, binding=binding, message={
            "role": "assistant", "content": "Routine observation completed. " * 150,
        })
    messages = _request_after_handoff(gateway, project, binding, "after-cold-start", expected)
    snapshot = NativeHistoryStore(tmp_path / "audit" / "native-history").load(SESSION, binding)["native"]
    assert snapshot["compactionEpoch"] == 2
    recoveries = state.native_recoveries(SESSION, binding=binding)
    assert calls and all(lookup_native_handoff_receipt({"messages": [], "compactionRecovery": recoveries}, call_id)
                         for call_id in calls), calls

    evidence = SimpleNamespace(messages=messages, project=str(project), **expected)
    records = [(f"input[{index}] record[{offset}]", row) for index, message in enumerate(messages)
               for offset, row in enumerate(_message_records(message))]
    failures = []
    for check, matches in _fact_expectations(evidence, observation_job):
        name = "next_action_and_source" if check is _assert_suggestion else check.__name__.removeprefix("test_")
        try:
            if check is _assert_suggestion:
                check(messages, project, observation_job)
            else:
                check(evidence)
        except (AssertionError, IndexError, KeyError, ValueError) as error:
            detail = str(error).splitlines()[0][:200] if str(error) else "no match"
            failures.append(f"{name}: incomplete evidence ({detail})")
        locations = [hit for path, value in records for hit in _matching_fact_locations(value, matches, path)]
        print(f"{name}: {len(locations)} occurrence(s) {locations}")
        if len(locations) != 1:
            failures.append(f"{name}: expected once, found {len(locations)} at {locations}")
    assert not failures, "\n".join(failures)



def test_wrapped_shape_trials_keep_both_writes_after_handoff(stage, tmp_path):
    from agent_progress_evidence import accepted_receipt
    from backend.agent.todo_gate_hooks import after_tool_result
    from tests.test_outfit_trial_safety import LAYER, _wrapped_shapes

    project = tmp_path / "Project"
    project.mkdir()
    gateway = _gateway(tmp_path)
    binding = project_native_binding(str(project))
    scope = {"sessionId": SESSION, "projectRoot": str(project)}
    gateway.progress_writes.replace({**scope, "items": [{"id": "fit", "title": "Fit layer", "status": "in_progress"}]})
    changes = [[("A", 0, 100)], [("A", 100, 0), ("B", 0, 100)]]
    for index, values in enumerate(changes, start=1):
        write = _wrapped_shapes(f"shape-{index}", f"checkpoint-{index}", values)
        write["harnessObservedAt"] = f"2026-01-01T10:00:0{index}+00:00"
        steps = []
        turn = NativeRuntimeTurn(gateway.runtime_sessions, gateway.turns.runtime_planner.projection.observe_result,
                                 SESSION, f"turn-{index}", binding, "Adjust the fit.", steps, None, None, None,
                                 project_context_active=True)
        args = {"avatar": "Avatar", "adjustments": [
            {"renderer_path": LAYER, "blendshape_name": name, "target_weight": weight} for name, _, weight in values]}
        receipt = accepted_receipt(write["tool"], "write", write["actionId"], args, write["result"],
                                   write["outcome"], status=write["status"])
        after_tool_result(gateway.progress, turn, SESSION, str(project), write, receipt, args,
                          write["harnessObservedAt"], [], requested_arguments=args)
        _replay(turn, steps, write, arguments=args)
        token = gateway.progress.turn.set(ProgressTurn(SESSION, str(project), binding, None, tuple(steps)))
        try:
            todo = gateway.progress_writes.update("fit", {**scope, "investigation": {
                "currentQuestion": "Assess layer fit", "lastAttempt": {"actionRef": write["actionId"],
                "disposition": "combining" if index == 1 else "ineffective"}}})["progress"]
        finally:
            gateway.progress.turn.reset(token)
        assert todo["pendingTrial"]["originalAdjustments"] == [
            {"renderer_path": LAYER, "blendshape_name": name, "target_weight": old} for name, old, _ in values]

    messages = _request_after_handoff(gateway, project, binding, stage)
    [trial] = [row["pendingTrial"] for row in _slots(SimpleNamespace(messages=messages), "activeTodo")
               if row.get("progressId") == "fit" and row.get("pendingTrial")]
    assert trial["failed"] and trial["observationRef"] == "shape-2"
    assert [(row["actionId"], row["checkpointId"], row["targets"], row["avatarPath"])
            for row in [*trial["earlierWrites"], trial]] == [
                ("shape-1", "checkpoint-1", [LAYER], "Avatar"), ("shape-2", "checkpoint-2", [LAYER], "Avatar")]


def test_closed_trial_receipts_survive_two_compactions_and_cold_start(tmp_path):
    from agent_progress_evidence import accepted_receipt
    from backend.agent.todo_gate_hooks import after_tool_result
    from tests.test_outfit_trial_safety import LAYER

    project = tmp_path / "Project"
    project.mkdir()
    gateway = _gateway(tmp_path)
    binding = project_native_binding(str(project))
    scope = {"sessionId": SESSION, "projectRoot": str(project)}
    ledger = gateway.progress_writes
    card = {"id": "fit", "title": "Fit heel", "status": "in_progress"}
    old = ledger.replace({**scope, "items": [card]})["items"][0]["instanceId"]
    steps = []
    turn = NativeRuntimeTurn(gateway.runtime_sessions, gateway.turns.runtime_planner.projection.observe_result,
                             SESSION, "fit", binding, "Check heel.", steps, None, None, None, project_context_active=True)
    for action, checkpoint in (("first-fit", "checkpoint-one"), ("second-fit", "checkpoint-two")):
        write = _write(action, checkpoint=checkpoint)
        args = {"materialAssetPath": write["result"]["materialAssetPath"]}
        receipt = accepted_receipt(write["tool"], "write", action, args, write["result"], write["outcome"], status="done")
        after_tool_result(gateway.progress, turn, SESSION, str(project), write, receipt, args,
                          write["harnessObservedAt"], [], requested_arguments=args)
        _replay(turn, steps, write, arguments=args)
        token = gateway.progress.turn.set(ProgressTurn(SESSION, str(project), binding, None, tuple(steps)))
        try:
            ledger.update("fit", {**scope, "investigation": {"currentQuestion": "Check heel",
                          "lastAttempt": {"actionRef": action, "disposition": "ineffective"}}})
        finally:
            gateway.progress.turn.reset(token)
    result_message = next(m for m in turn.snapshot()["messages"] if m.get("tool_call_id") == "second-fit")
    [observation] = json.loads(result_message["content"])["observations"]
    assert any("checkpoint-one" in warning and LAYER in warning and "no verified restore" in warning
               for warning in observation["journalWarnings"])
    assert ledger.update("fit", {**scope, "status": "completed"})["progress"]["status"] == "completed"
    ledger.replace({**scope, "items": []})
    fresh = ledger.replace({**scope, "items": [{**card, "title": "Check another target"}]})["items"][0]
    assert fresh["instanceId"] != old and not fresh.get("pendingTrial")
    _compact(gateway, project, binding)
    messages = _request_after_handoff(gateway, project, binding, "after-cold-start")
    evidence = SimpleNamespace(messages=messages)
    [owner] = _slots(evidence, "trialFacts")
    trial = owner["pendingTrial"]
    assert owner["instanceId"] == old and owner["progressId"] == "fit"
    assert [(w["actionId"], w["checkpointId"], w["targets"], w["recoveryStatus"]) for w in
            [*trial["earlierWrites"], trial]] == [
                ("first-fit", "checkpoint-one", [LAYER], "no_verified_restore"),
                ("second-fit", "checkpoint-two", [LAYER], "no_verified_restore")]
    assert all(not row.get("pendingTrial") for row in _slots(evidence, "activeTodo"))


if __name__ == "__main__":
    fixture_project = Path(sys.argv[1])
    restored = _gateway(fixture_project.parent)
    conversation = restored.runtime_sessions.native_conversation(
        SESSION, binding=project_native_binding(str(fixture_project)),
    )
    assert conversation and conversation["compactionEpoch"] > 0
    _send_resume(restored, fixture_project)
    print(json.dumps({"pid": os.getpid(), "compactionEpoch": conversation["compactionEpoch"]}))
