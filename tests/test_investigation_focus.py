from backend.context.knowledge import todo_knowledge_focus
from backend.tasks.todo_gates import project_lean_active_todo
from tests.test_native_runtime_gateway import setup_gateway


def test_feedback_scopes_the_last_attempt_and_its_receipts_to_the_work_item():
    capture = "fa1c3b25-fcb1-4e17-80e0-37c7dc27898e"
    preview = {"captureId": capture, "resourceUri": f"vrcforge://scene-capture-preview/{capture}?revision=2",
               "schema": "vrcforge.scene_capture_preview.v1", "mimeType": "image/png"}
    attempt = {
        "actionRef": "apply", "expected": "change is visible", "effect": "only the parameter was read back",
        "disposition": "unconfirmed", "deliveryRefs": ["picture"],
    }
    investigation = {
        "targetRefs": ["current target"], "currentQuestion": "Did the evaluated surface change?",
        "desired": "a visible change", "observed": "parameter read back", "lastAttempt": attempt,
        "feedbackRefs": ["question-answer:q"], "deliveryRefs": ["picture"],
    }
    work = {"progressId": "item", "instanceId": "todo:birth", "updatedAt": "revision",
            "status": "in_progress", "investigation": investigation}
    old = {**work, "progressId": "old", "investigation": {**investigation, "feedbackRefs": ["other"]}}
    steps = [
        {"index": 0, "actionId": "apply", "tool": "apply", "resultRead": {"resultRef": "owned"}},
        {"index": 1, "actionId": "picture", "tool": "capture", "historical": True,
         "result": {"preview": {"resourceUri": "older image"}}},
        {"index": 2, "actionId": "picture", "tool": "capture", "result": {"angle": "front", "preview": preview}},
        *({"index": i, "actionId": str(i), "tool": "scan", "resultRead": {"resultRef": f"scan-{i}"}}
          for i in range(3, 7)),
    ]

    context, _, owner, comparisons, _ = todo_knowledge_focus({"questionId": "q"}, [old, work], steps, False)

    assert owner == work
    assert comparisons == [investigation]
    assert context["workItemRefs"] == [{"progressId": "item", "instanceId": "todo:birth", "updatedAt": "revision"}]
    assert context["recentResults"][:2] == [
        {"actionId": "apply", "tool": "apply", "index": 0, "resultRef": "owned"},
        {"actionId": "picture", "tool": "capture", "index": 2, "captures": [{"angle": "front", "preview": preview}]},
    ]
    assert [r["index"] for r in context["recentResults"]] == [0, 2, 4, 5, 6]


def test_disputed_capture_keeps_its_origin_and_recorded_version(tmp_path):
    gateway, _, _ = setup_gateway(tmp_path, [])
    questions = gateway.questions
    evidence = {"originTurnId": "original-turn", "reviewedActionIds": ["repeatable-action"],
                "reviewedVisualReceiptIds": ["original-receipt"],
                "reviewedCaptures": [{"resourceUri": "original-preview?revision=2", "label": "front"}]}
    base = {"questionId": "q", "sessionId": "session", "projectRoot": str(tmp_path)}
    questions._persistence.append({**base, **evidence, "event": "question_created", "kind": "visual_checkpoint",
                                   "question": "Review this version?", "status": "pending"})
    questions._persistence.append({**base, "event": "question_answered", "status": "answered",
                                   "answer": "There is still a gap."})
    issues = questions.unresolved_visual_feedback(session_id="session", project_root=str(tmp_path))
    issue, = questions.model_visual_feedback(issues)
    assert {key: issue.get(key) for key in evidence} == evidence


def test_cited_old_receipts_and_three_uncited_observations_reach_the_focus():
    refs = ["result-old", "Assets/output.asset", "receipt-old", "operation-old", "action-latest"]
    work = {"progressId": "item", "status": "in_progress", "investigation": {"deliveryRefs": refs}}
    steps = [
        {"actionId": "read", "resultRead": {"resultRef": refs[0]}},
        {"actionId": "write", "result": {"payload": {"artifactPath": refs[1]}}},
        {"actionId": "approved", "receiptId": refs[2]},
        {"actionId": "record", "operationResource": refs[3]},
        *({"actionId": f"scan-{i}", "resultRead": {"resultRef": f"result-{i}"}} for i in range(4)),
        {"actionId": refs[4], "resultRead": {"resultRef": "latest"}},
    ]
    context, *_ = todo_knowledge_focus({}, [work], steps, False)
    receipts = context["recentResults"]
    assert [r["actionId"] for r in receipts] == [
        "read", "write", "approved", "record", "scan-1", "scan-2", "scan-3", "action-latest",
    ]
    assert receipts[1]["deliveryRefs"] == [refs[1]]


def test_investigation_history_resolves_artifact_from_attempt_delivery(tmp_path):
    import json
    from types import SimpleNamespace
    from investigation_sources import _internal

    progress, runs, questions = (SimpleNamespace(log_path=tmp_path / name)
                                 for name in ("progress.jsonl", "runs.jsonl", "questions.jsonl"))
    project = str(tmp_path)
    scope = {"sessionId": "session", "projectRoot": project, "createdAt": "2026-12-08"}
    artifact = "Assets/output.asset"
    work = {**scope, "id": 1, "event": "progress_created", "progressId": "item",
            "investigation": {"lastAttempt": {"deliveryRefs": [artifact]}}}
    step = {"actionId": "apply", "status": "done", "resultRead": {"resultRef": "returned"},
            "result": {"payload": {"artifactPath": artifact}}}
    progress.log_path.write_text(json.dumps(work), encoding="utf8")
    runs.log_path.write_text(json.dumps({**scope, "id": 2, "status": "failed", "steps": [step]}), encoding="utf8")
    records, _ = _internal(project, [], set(), progress=progress, questions_store=questions, runtime_runs=runs,
                           lookup_tool=lambda _: None, is_write_tool=lambda _: False)
    receipt, = records[0]["evidence"]["attempts"]
    assert receipt["evidenceRef"] == "returned" and receipt["deliveryRefs"] == [artifact]
    from memory_consolidation_sources import _investigation_case
    [attempt] = _investigation_case(records[0]["evidence"])["attempts"]
    assert attempt["status"] == "done" and attempt["runStatus"] == "failed"


def test_investigation_internal_reuses_exact_and_append_only_journal_cache(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace
    import backend.reflection.investigation_cache as inv_cache
    import investigation_sources as inv

    inv._INTERNAL_CACHE.clear()
    progress, runs, questions = (SimpleNamespace(log_path=tmp_path / name)
                                 for name in ("progress.jsonl", "runs.jsonl", "questions.jsonl"))
    project = str(tmp_path)
    scope = {"sessionId": "session-cache", "projectRoot": project, "createdAt": "2026-12-08T00:00:00Z"}
    work = {**scope, "id": "p1", "event": "progress_created", "progressId": "item",
            "investigation": {"lastAttempt": {"actionRef": "act-1"}, "deliveryRefs": ["act-1", "act-2"],
                              "feedbackRefs": ["q-1"]}}
    step1 = {"actionId": "act-1", "tool": "scan_a", "status": "ok", "resultRead": {"resultRef": "ref-1"}}
    step_late = {"actionId": "act-late", "tool": "scan_late", "status": "ok", "resultRead": {"resultRef": "ref-late"}}
    step2 = {"actionId": "act-2", "tool": "scan_b", "status": "ok", "resultRead": {"resultRef": "ref-2"}}
    q_created = {**scope, "id": "qc1", "event": "question_created", "questionId": "q-1",
                 "question": "Looks right?", "reviewedActionIds": ["act-late"]}
    progress.log_path.write_text(json.dumps(work) + "\n", encoding="utf8")
    questions.log_path.write_text(json.dumps(q_created) + "\n", encoding="utf8")
    runs.log_path.write_text(
        json.dumps({**scope, "id": "r1", "steps": [step1, step_late]}) + "\n",
        encoding="utf8",
    )

    first, ok1 = inv._internal(project, [], set(), progress=progress, questions_store=questions, runtime_runs=runs,
                               lookup_tool=lambda _: None, is_write_tool=lambda _: False)
    assert ok1 is True
    assert [a["actionRef"] for a in first[0]["evidence"]["attempts"]] == ["act-1"]

    parsed_rows = []
    real_loads = inv_cache.json.loads

    def counting_loads(text, *args, **kwargs):
        parsed_rows.append(text)
        return real_loads(text, *args, **kwargs)

    monkeypatch.setattr(inv_cache.json, "loads", counting_loads)

    # 1. Exact repeat (e.g. phase=commit inside source_commit locks): zero JSON lines parsed.
    second, ok2 = inv._internal(project, [], set(), progress=progress, questions_store=questions, runtime_runs=runs,
                                lookup_tool=lambda _: None, is_write_tool=lambda _: False)
    assert ok2 is True and second == first
    assert parsed_rows == []

    # 2. Append-only run growth: only the single appended line is parsed.
    with runs.log_path.open("a", encoding="utf8") as stream:
        stream.write(json.dumps({**scope, "id": "r2", "steps": [step2]}) + "\n")
    third, ok3 = inv._internal(project, [], set(), progress=progress, questions_store=questions, runtime_runs=runs,
                               lookup_tool=lambda _: None, is_write_tool=lambda _: False)
    assert ok3 is True
    assert len(parsed_rows) == 1
    assert [a["actionRef"] for a in third[0]["evidence"]["attempts"]] == ["act-1", "act-2"]

    # 3. Newly answered question adding reviewedActionIds triggers clean full rescan without double counting.
    parsed_rows.clear()
    with questions.log_path.open("a", encoding="utf8") as stream:
        stream.write(json.dumps({**scope, "id": "qa1", "event": "question_answered", "questionId": "q-1",
                                 "answer": "Approved", "resolution": "accepted"}) + "\n")
    fourth, ok4 = inv._internal(project, [], set(), progress=progress, questions_store=questions, runtime_runs=runs,
                                lookup_tool=lambda _: None, is_write_tool=lambda _: False)
    assert ok4 is True
    assert [a["actionRef"] for a in fourth[0]["evidence"]["attempts"]] == ["act-1", "act-late", "act-2"]
    inv._INTERNAL_CACHE.clear()
    uncached, ok_uncached = inv._internal(project, [], set(), progress=progress, questions_store=questions,
                                          runtime_runs=runs, lookup_tool=lambda _: None, is_write_tool=lambda _: False)
    assert ok_uncached is True and fourth == uncached

    # 4. Damaged tail JSON still fails closed.
    with runs.log_path.open("a", encoding="utf8") as stream:
        stream.write("{broken-json\n")
    try:
        inv._internal(project, [], set(), progress=progress, questions_store=questions, runtime_runs=runs,
                      lookup_tool=lambda _: None, is_write_tool=lambda _: False)
    except ValueError:
        pass
    else:
        raise AssertionError("Expected ValueError on damaged journal tail")


def test_lean_todo_observations_follow_scoped_write_and_restore_receipts(tmp_path):
    from tests.test_outfit_trial_safety import SHAPES, _fit, _photo, _record, _restore, _write
    from tests.test_todo_lean_and_readonly import SCOPE, _domain

    domain = _fit(_domain(tmp_path))
    _record(domain, _write("material"), _write("shape", SHAPES, checkpoint="cp2"), _photo("failed-photo"))

    def current(session=SCOPE["sessionId"], project=SCOPE["projectRoot"]):
        return project_lean_active_todo(_domain(tmp_path).scoped_todos(session, project))

    assert current(session="other-session") == current(project="other-project") == []
    trial = current()[0]["pendingTrial"]
    assert (trial["actionId"], trial["checkpointId"], trial["failed"]) == ("shape", "cp2", True)
    assert (trial["observationRef"], trial["observationReceipt"]) == ("failed-photo", "turn:frame-2")
    earlier, = trial["earlierWrites"]
    assert (earlier["actionId"], earlier["materialAssetPath"], earlier["checkpointId"]) == (
        "material", "Assets/Layer.mat", "cp1",
    )
    _restore(domain, "unrelated-checkpoint")
    assert current()[0]["pendingTrial"] == trial
    _restore(domain, "cp2")
    remaining = current()[0]["pendingTrial"]
    assert remaining["actionId"] == "material" and "earlierWrites" not in remaining
    _restore(domain, "cp1")
    assert "pendingTrial" not in current()[0]


def test_pending_trial_points_back_to_earlier_writes_beyond_the_request_limit(tmp_path):
    from tests.test_outfit_trial_safety import _fit, _photo, _record, _write
    from tests.test_todo_lean_and_readonly import SCOPE, _domain

    domain = _fit(_domain(tmp_path))
    writes = [_write(f"material-{index}", checkpoint=f"cp-{index}") for index in range(6)]
    _record(domain, *writes, _photo("last-photo"))
    stored = domain.find("fit", SCOPE)
    view, = project_lean_active_todo([stored])
    trial = view["pendingTrial"]
    assert trial["actionId"] == "material-5"
    assert [write["actionId"] for write in trial["earlierWrites"]] == ["material-2", "material-3", "material-4"]
    assert trial["earlierWriteCount"] == len(stored["pendingTrial"]["earlierWrites"]) == 5


def test_active_investigation_bounds_text_and_keeps_scoped_ledger_for_detail(tmp_path):
    from backend.tasks.progress import ProgressEvidence
    from tests.test_outfit_trial_safety import _fit
    from tests.test_todo_lean_and_readonly import SCOPE, _domain

    domain = _fit(_domain(tmp_path))
    refs = ["frame-" + str(i) for i in range(8)]
    observed = "The surface intersects the heel. " * 30
    oversized = "capture-" + "a" * 400
    data = {"observed": observed, "currentQuestion": "Check clearance", "deliveryRefs": refs,
            "lastAttempt": {"actionRef": oversized, "deliveryRefs": [*refs, oversized]}}
    domain.update("fit", {**SCOPE, "investigation": data}, ProgressEvidence())
    row, = _domain(tmp_path).scoped_todos(SCOPE["sessionId"], SCOPE["projectRoot"])
    view, = project_lean_active_todo([row])
    focus = view["investigation"]
    assert view["progressId"] == "fit" and row["investigation"] == data
    assert focus["observed"] == observed[:199] + "…"
    assert focus["deliveryRefs"] == [refs[0], *refs[-3:]] and focus["refTotals"]["deliveryRefs"] == len(refs)
    assert focus["lastAttempt"] == {"actionRef": oversized[:199] + "…", "deliveryRefs": refs[:4],
                                     "deliveryRefTotal": len(refs) + 1}

    domain.update("fit", {**SCOPE, "investigation": {"observed": "New readback"}}, ProgressEvidence())
    updated = domain.find("fit", SCOPE)
    assert project_lean_active_todo([updated])[0]["investigation"] == {"observed": "New readback"}
    domain.update("fit", {**SCOPE, "status": "completed"}, ProgressEvidence())
    assert "investigation" not in project_lean_active_todo([domain.find("fit", SCOPE)])[0]


def test_recorded_limits_survive_a_scope_change_without_reviving_obsolete_plans(tmp_path):
    from agent_handoff_sources import handoff_todo_source, index_todos
    from backend.tasks.progress import ProgressEvidence
    from backend.tasks.todo_gates import project_lean_active_todo
    from tests.test_todo_lean_and_readonly import SCOPE, _domain, _seed

    domain = _domain(tmp_path)
    remaining = ["Transition not reviewed", "Side not seen", "Back not seen", "No device test"]
    _seed(domain, [{"id": "fit", "title": "Stable front", "status": "in_progress",
                    "investigation": {"next": "Old route", "remaining": remaining}}])
    for status in ("in_progress", "completed", "pending", "blocked"):
        domain.update("fit", {**SCOPE, "status": status}, ProgressEvidence())
        ledger = [_domain(tmp_path).find("fit", SCOPE)]
        assert ledger[0]["investigation"]["remaining"] == remaining
        lean = project_lean_active_todo(ledger)
        for source in (ledger, lean):
            [handoff] = handoff_todo_source(index_todos(source), native_narrative=True)
            for row in (handoff, lean[0]):
                assert row["investigation"]["remaining"] == remaining[:3]
                assert row["investigation"]["refTotals"]["remaining"] == len(remaining)
                if status == "completed":
                    assert "next" not in row["investigation"]
    domain.update("fit", {**SCOPE, "investigation": None}, ProgressEvidence())
    assert "investigation" not in project_lean_active_todo([domain.find("fit", SCOPE)])[0]
