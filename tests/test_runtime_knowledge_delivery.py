import json
from concurrent.futures import CancelledError

import pytest

from knowledge_context import KnowledgeContext
from runtime_planner_service import PlannerModelResult
from tests.test_investigation_feedback import _workflow
from tests.test_native_context_compaction import runtime_contexts
from tests.test_native_runtime_gateway import run


def test_first_unlinked_user_correction_offers_active_investigation_to_selector(tmp_path, monkeypatch):
    gateway, requests = _workflow(tmp_path, True, [(None, {})])
    scope = {"sessionId": "native-session", "projectRoot": str(tmp_path)}
    summary = {"targetRefs": ["Avatar/OuterCoat"], "currentQuestion": "Which state controls the sleeve?",
               "observed": "The cuff changed after switching."}
    item = gateway.create_agent_progress({**scope, "title": "Inspect sleeve", "status": "in_progress",
                                          "investigation": summary})["progress"]
    gateway.create_agent_progress({**scope, "sessionId": "other", "title": "Another session", "status": "in_progress",
                                   "investigation": {"currentQuestion": "unrelated"}})
    prompts = []
    def select(prompt):
        prompts.append(json.loads(prompt.splitlines()[-1]))
        return PlannerModelResult("{}")
    monkeypatch.setattr(gateway.runtime_planner._model, "select_knowledge", select, raising=False)
    monkeypatch.setattr(gateway, "knowledge_context", lambda project_root="": KnowledgeContext(
        lambda: [{"name": "fit", "file": "SKILL.md", "version": "1"}]))
    run(gateway, tmp_path, clientTurnId="new-correction", message="这里还是不对", maxAgenticTurns=1)
    assert prompts[0]["currentInvestigation"] == [summary]
    assert prompts[0]["userIntent"] == "这里还是不对"
    assert "linkedProgressIds" not in runtime_contexts(requests[0], "investigationContext")[-1]
    saved, = gateway.list_agent_progress(session_id=scope["sessionId"], project_root=str(tmp_path))["items"]
    assert saved["progressId"] == item["progressId"] and saved["investigation"] == summary


@pytest.mark.parametrize("native", [True, False], ids=["native", "legacy"])
def test_combined_skill_and_clue_appear_once_per_final_request(tmp_path, monkeypatch, native):
    reader = "vrcforge_read_text_file"
    gateway, requests = _workflow(tmp_path, native, [(reader, {"path": p}) for p in ("one", "two")] + [(None, {})])
    gateway.register_tool(reader, "Inspect.", "read/debug", lambda _: {"ok": True}, write=False)
    body, observation = "Retained skill paragraph.", "Retained historical observation."
    related = {"sources": [{"name": "fit"}], "deliveries": [{"name": "fit", "file": "SKILL.md", "version": "1",
               "start": 0, "end": len(body), "totalChars": len(body), "text": body}],
               "historicalClues": [{"clueId": "fit-case", "revision": "r1", "details": {"observation": observation}}]}
    monkeypatch.setattr(gateway, "_runtime_related_knowledge", lambda *_: (related, None, []))
    assert run(gateway, tmp_path)["plan"]["nextStep"] == "done"
    texts = [request if isinstance(request, str) else json.dumps(request["messages"]) for request in requests]
    assert [text.count(body) for text in texts] == [1, 1, 1]
    assert [text.count(observation) for text in texts] == [1, 1, 1]


@pytest.mark.parametrize("native", [True, False])
def test_all_missing_ranges_reach_the_request_in_one_pass(tmp_path, monkeypatch, native):
    from agent_runtime_session_state import NATIVE_RUNTIME_CONTEXT_PREFIX, native_runtime_observation
    from tests.test_native_context_compaction import fixture
    source = {"name": "method", "file": "SKILL.md", "version": "1"}
    body = "0123456789abcdefghij"
    page = {**source, "start": 0, "end": len(body), "text": body, "totalChars": len(body)}
    related = {"sources": [source], "deliveries": [page]}
    def message(start, end):
        part = {**page, "start": start, "end": end, "text": body[start:end]}
        return NATIVE_RUNTIME_CONTEXT_PREFIX + json.dumps({"relatedContext": {"deliveries": [part]}})
    history = [message(start, end) for start, end in ((0, 3), (6, 9), (14, 20))]
    if native:
        _, planner, model, turn = fixture(prior=False, limit=64_000)
        full = message(0, len(body))
        original, _ = turn.request_history()
        turn.persist_request_context([*original, *(native_runtime_observation(msg) for msg in [*history, full])])
        import runtime_planner_service
        project = runtime_planner_service.native_model_history
        # A whole earlier page is omitted from the final conversation projection.
        monkeypatch.setattr(runtime_planner_service, "native_model_history", lambda rows, **kw: [
            row for row in project(rows, **kw) if row.get("content") != full])
        with planner.bind_turn({}):
            planner.plan_agent_turn("Continue checking", {}, {"relatedContext": related}, native_turn=turn)
        view = runtime_contexts(model.requests[-1], "relatedContext")[-1]
    else:
        gateway, requests = _workflow(tmp_path, False, [(None, {})])
        planner = gateway.runtime_planner
        with planner.bind_turn({}):
            planner.plan_agent_turn("Continue checking", {}, {"relatedContext": related}, [
                {"role": "runtime", "_deliveredKnowledge": True, "text": text} for text in history])
        view = json.JSONDecoder().raw_decode(requests[-1].partition("Related sources (quoted reference data): ")[2])[0]
    assert [(p["start"], p["end"], p["text"]) for p in view["deliveries"]] == [(3, 6, "345"), (9, 14, "9abcd")]


@pytest.mark.parametrize("native", [True, False])
def test_pointer_without_read_does_not_pin_the_next_turn(tmp_path, monkeypatch, native):
    gateway, requests = _workflow(tmp_path, native, [(None, {})] * 2)
    attempts = []
    def select(prompt):
        attempts.append(prompt)
        return PlannerModelResult('{"name":"method"}')
    monkeypatch.setattr(gateway.runtime_planner._model, "select_knowledge", select, raising=False)
    monkeypatch.setattr(gateway, "knowledge_context", lambda project_root="": KnowledgeContext(
        lambda: [{"name": "method", "file": "SKILL.md", "version": "1"}],
        lambda _: {"ok": False, "error": "Registry entry vanished."}))
    gateway.replace_agent_progress({"sessionId": "native-session", "projectRoot": str(tmp_path), "items": [
        {"id": "inspect", "title": "Inspect coat", "status": "in_progress",
         "investigation": {"targetRefs": ["Avatar/Coat"], "feedbackRefs": ["one", "two"]}}]})
    for turn in ("one", "two"):
        run(gateway, tmp_path, clientTurnId=turn, message="看看这件。", maxAgenticTurns=1)
    assert len(attempts) == len(requests) == 2
    assert '"failed"' in str(requests[0])


@pytest.mark.parametrize(("response", "status"), [("{}", "no_match"), ("broken JSON", "failed"), (CancelledError(), "cancelled")])
def test_selector_outcome_is_observable(tmp_path, monkeypatch, response, status):
    gateway, requests = _workflow(tmp_path, True, [(None, {})])
    def select(_prompt):
        if isinstance(response, Exception):
            raise response
        return PlannerModelResult(response)
    monkeypatch.setattr(gateway.runtime_planner._model, "select_knowledge", select, raising=False)
    monkeypatch.setattr(gateway, "knowledge_context", lambda project_root="": KnowledgeContext(
        lambda: [{"name": "method", "file": "SKILL.md"}], lambda _: pytest.fail("unexpected read")))
    outcome = run(gateway, tmp_path, message="看看。")
    assert outcome["plan"]["nextStep"] == "done"
    view = runtime_contexts(requests[0], "relatedContext")[-1]
    assert any(d["stage"] == "selection" and d["status"] == status for d in view["diagnostics"])


def test_user_stop_during_selection_prevents_the_planner_request(tmp_path, monkeypatch):
    gateway, requests = _workflow(tmp_path, True, [(None, {})])
    def stop(_prompt):
        gateway.request_runtime_cancel({"sessionId": "native-session", "clientTurnId": "native-turn"})
        raise CancelledError()
    monkeypatch.setattr(gateway.runtime_planner._model, "select_knowledge", stop, raising=False)
    monkeypatch.setattr(gateway, "knowledge_context", lambda project_root="": KnowledgeContext(lambda: [{"name": "method"}]))
    result = run(gateway, tmp_path)
    assert result["plan"]["nextStep"] == "cancelled" and not requests


def test_running_turn_uses_the_installed_revision_and_the_new_observed_tool(tmp_path, monkeypatch):
    first_tool = "vrcforge_read_text_file"
    next_tool = "vrcforge_list_agent_todos"
    gateway, requests = _workflow(tmp_path, True, [(first_tool, {"path": "sample.txt"}), (next_tool, {}), (None, {})])
    entries = [{"name": "fitting", "file": "SKILL.md", "version": "1"},
               {"name": "lighting", "file": "SKILL.md", "version": "1", "allowedTools": [next_tool]}]
    def read(args):
        row = next(row for row in entries if row["name"] == args["name"])
        return {"ok": True, "version": row["version"], "instructions": row["name"] + " revision " + row["version"]}
    monkeypatch.setattr(gateway, "knowledge_context", lambda project_root="": KnowledgeContext(lambda: entries, read))
    monkeypatch.setattr(gateway.runtime_planner._model, "select_knowledge",
                        lambda _: PlannerModelResult('{"name":"fitting"}'), raising=False)
    def upgrade(_):
        entries[0] = {**entries[0], "version": "2"}
        return {"ok": True, "text": "Updated."}
    gateway.register_tool(first_tool, "Inspect.", "plan/preview", upgrade, write=False)
    gateway.register_tool(next_tool, "Inspect renderer.", "plan/preview",
                          lambda _: {"ok": True, "rendererPath": "Avatar/Lighting"}, write=False)
    assert run(gateway, tmp_path)["plan"]["nextStep"] == "done"
    contexts = [runtime_contexts(request, "relatedContext")[-1] for request in requests]
    assert [row["deliveries"][0]["text"] for row in contexts] == [
        "fitting revision 1", "fitting revision 2", "lighting revision 1"]


@pytest.mark.parametrize("native", [True, False], ids=["native", "legacy"])
def test_user_words_select_an_installed_page_and_new_receipt_identifies_the_renderer(tmp_path, monkeypatch, native):
    reader = "vrcforge_read_text_file"
    gateway, requests = _workflow(tmp_path, native, [(reader, {"path": "observations.txt"}), (None, {})])
    rows = [{"name": name, "file": "SKILL.md", "title": name, "scope": label, "version": "1",
             "supportFiles": ["references/method.md"]} for name, label in (("fitting", "Garment fit"), ("lights", "Lighting"))]
    body = "Fixture method: check the changing renderer binding."
    page = tmp_path / "method.md"
    page.write_text(body, encoding="utf-8")
    reads = []
    def read(args):
        reads.append(args)
        return {"ok": True, "content": page.read_text(encoding="utf-8"), "version": "1"}

    monkeypatch.setattr(gateway, "knowledge_context", lambda project_root="": KnowledgeContext(lambda: rows, read))
    selections = []
    def choose(prompt):
        selections.append(prompt)
        return PlannerModelResult(json.dumps({"name": "fitting", "file": "references/method.md", "query": "renderer"}))
    monkeypatch.setattr(gateway.runtime_planner._model, "select_knowledge", choose, raising=False)
    gateway.register_tool(reader, "Read the renderer observation.", "plan/preview",
                          lambda _: {"ok": True, "rendererPath": "Avatar/Coat/Mesh", "propertyName": "blendShape.Fit"},
                          write=False)

    intent = "刚调好，换回去又有问题。"
    outcome = run(gateway, tmp_path, message=intent)
    assert outcome["plan"]["nextStep"] == "done"
    assert len(selections) == 1 and intent in selections[0] and body not in selections[0]
    assert reads == [{"name": "fitting", "file": "references/method.md"}]
    if native:
        first = runtime_contexts(requests[0], "relatedContext")[-1]
        last = runtime_contexts(requests[-1], "relatedContext")[-1]
        assert sum(row["content"].count(body) for row in requests[-1]["messages"] if isinstance(row.get("content"), str)) == 1
    else:
        marker = "Related sources (quoted reference data): "
        first, last = [json.JSONDecoder().raw_decode(prompt.partition(marker)[2])[0] for prompt in requests]
        assert requests[-1].count(body) == 1
    offered, = first["deliveries"]
    assert "替换现场值" in offered["examplePolicy"]
    assert {k: v for k, v in offered.items() if k != "examplePolicy"} == {
        "name": "fitting", "file": "references/method.md", "version": "1",
        "start": 0, "end": len(body), "totalChars": len(body), "text": body}
    assert any(ref["kind"] == "rendererPath" and ref["value"] == "Avatar/Coat/Mesh" for ref in last["objects"])


def test_same_turn_compaction_restores_the_selected_body_to_the_provider():
    from tests.test_native_context_compaction import Compactor, fixture
    compactor = Compactor()
    _, planner, model, turn = fixture(compactor, old_context_repeats=25_000, limit=64_000)
    body = "Keep the measured original setting."
    source = {"name": "fitting", "file": "SKILL.md", "version": "1"}
    related = {"sources": [source], "deliveries": [{**source, "text": body, "start": 0, "end": len(body), "totalChars": len(body)}]}
    related["historicalClues"] = [{"clueId": "fit", "revision": "2", "details": {"observation": "Fit readback."}}]
    from agent_runtime_session_state import NATIVE_RUNTIME_CONTEXT_PREFIX, native_runtime_observation
    messages, _ = turn.request_history()
    turn.persist_request_context([*messages, native_runtime_observation(
        NATIVE_RUNTIME_CONTEXT_PREFIX + json.dumps({"relatedContext": related}))])
    with planner.bind_turn({}):
        planner.plan_agent_turn("Continue checking", {}, {"relatedContext": related}, native_turn=turn)
    assert turn.compaction["applied"]
    pages = [page for context in runtime_contexts(model.requests[-1], "relatedContext") for page in context.get("deliveries", ())]
    assert pages == related["deliveries"]
    clues = [clue for ctx in runtime_contexts(model.requests[-1], "relatedContext") for clue in ctx.get("historicalClues", ())]
    assert clues == related["historicalClues"]


def test_legacy_compaction_reoffers_a_clue_when_its_delivery_leaves_history(tmp_path):
    from agent_runtime_session_state import NATIVE_RUNTIME_CONTEXT_PREFIX
    from tests.test_native_context_compaction import Compactor, fixture

    gateway, requests = _workflow(tmp_path, False, [(None, {})])
    planner = gateway.runtime_planner
    _, compressor, _, _ = fixture(Compactor("Earlier work summarized."), limit=10_000)
    clue = {"clueId": "earlier", "revision": "r1", "details": {"observation": "Earlier binding readback."}}
    related = {"historicalClues": [clue]}
    history = [{"role": "user", "text": "Original task"},
               {"role": "runtime", "_deliveredKnowledge": True, "text": NATIVE_RUNTIME_CONTEXT_PREFIX
                + json.dumps({"relatedContext": related})},
               {"role": "agent", "text": "older observations " * 5000},
               {"role": "user", "text": "Recent input"}, {"role": "agent", "text": "Recent reply"},
               {"role": "user", "text": "Latest input"}, {"role": "agent", "text": "Latest reply"}]
    observe = {"relatedContext": related}
    with compressor.bind_turn({}):
        retained, metadata, blocked = compressor.maybe_compact_runtime_history(
            message="continue", params={}, observe=observe,
            history=history, loop_state=[], context_usage={})
    assert metadata["applied"] and not blocked
    assert not any(row.get("_deliveredKnowledge") for row in retained)
    with planner.bind_turn({}):
        planner.plan_agent_turn("continue", {}, observe, retained)
    assert requests[-1].count(clue["details"]["observation"]) == 1


def test_native_knowledge_dedup_preserves_one_question_and_todo_and_updates_archive_visibility():
    from agent_runtime_session_state import NATIVE_RUNTIME_CONTEXT_PREFIX, native_runtime_observation
    from tests.test_native_context_compaction import fixture
    _, planner, model, turn = fixture(prior=False, limit=64_000)
    body = "Inspect the affected renderer."
    source = {"name": "method", "file": "SKILL.md", "version": "1"}
    observe = {"relatedContext": {"sources": [source], "deliveries": [
        {**source, "start": 0, "end": len(body), "totalChars": len(body), "text": body}]},
        "activeTodo": [{"progressId": "fit", "title": "Recheck arm"}],
        "questionTask": {"questionId": "arm", "resolution": "revise"}}
    messages, _ = turn.request_history()
    turn.persist_request_context([*messages, native_runtime_observation(NATIVE_RUNTIME_CONTEXT_PREFIX + json.dumps({
        "archivedGuidanceReads": [{**source, "archiveId": "history", "bodyVisible": False}]}))])
    with planner.bind_turn({}):
        for _ in range(2):
            planner.plan_agent_turn("Continue checking", {}, observe, native_turn=turn)
    for request in model.requests:
        assert runtime_contexts(request, "activeTodo") == [observe["activeTodo"]]
        assert runtime_contexts(request, "questionTask") == [observe["questionTask"]]
        assert runtime_contexts(request, "archivedGuidanceReads")[-1][0]["bodyVisible"] is True
        assert sum(p["text"] == body for ctx in runtime_contexts(request, "relatedContext")
                   for p in ctx.get("deliveries", ())) == 1


def test_legacy_ordinary_skill_read_supplies_the_body_once(tmp_path, monkeypatch):
    name, tool, body = "fit", "vrcforge_read_installed_skill", "Check the measured coat setting."
    gateway, requests = _workflow(tmp_path, False, [(tool, {"name": name}), (None, {})])
    read = {"ok": True, "schema": "vrcforge.installed_skill.v1", "name": name, "version": "1", "instructions": body}
    gateway.register_tool(tool, "Read an installed Skill.", "read/debug", lambda _: read, write=False)
    monkeypatch.setattr(gateway, "knowledge_context", lambda project_root="": KnowledgeContext(lambda: [
        {"name": name, "file": "SKILL.md", "version": "1"}], lambda _: read))
    monkeypatch.setattr(gateway.runtime_planner._model, "select_knowledge",
                        lambda _: PlannerModelResult(json.dumps({"name": name})), raising=False)
    assert run(gateway, tmp_path)["plan"]["nextStep"] == "done"
    assert len(requests) == 2 and "installedSkillRead=" in requests[-1]
    assert [prompt.count(body) for prompt in requests] == [1, 1]


@pytest.mark.parametrize("native", [True, False], ids=["native", "legacy"])
def test_same_todo_reuses_its_section_and_new_work_can_choose_again(tmp_path, monkeypatch, native):
    gateway, requests = _workflow(tmp_path, native, [(None, {})] * 4)
    sources = [{"name": name, "file": "SKILL.md", "version": "1"} for name in ("fitting", "lights")]
    monkeypatch.setattr(gateway, "knowledge_context", lambda project_root="": KnowledgeContext(
        lambda: sources, lambda args: {"ok": True, "version": "1", "instructions": "Method for " + args["name"]}))
    selected = []
    def choose(prompt):
        name = "lights" if "灯" in prompt or "Avatar/Light" in prompt else "fitting"
        selected.append(name)
        return PlannerModelResult(json.dumps({"name": name}))
    monkeypatch.setattr(gateway.runtime_planner._model, "select_knowledge", choose, raising=False)
    scope = {"sessionId": "native-session", "projectRoot": str(tmp_path)}
    todo = {"id": "work", "title": "检查", "status": "in_progress",
            "investigation": {"targetRefs": ["Avatar/Coat"], "feedbackRefs": ["one", "two"]}}
    gateway.replace_agent_progress({**scope, "items": [todo]})
    for turn, message in (("one", "切回来就有个缺口。"), ("two", "这件再看一眼。"), ("unrelated", "屋里的灯怎么调？"),
                          ("new-target", "现在看这个。")):
        if turn == "new-target":
            gateway.replace_agent_progress({**scope, "items": [{**todo, "id": "new-work",
                "investigation": {"targetRefs": ["Avatar/Light"], "feedbackRefs": [turn]}}]})
        run(gateway, tmp_path, clientTurnId=turn, message=message, maxAgenticTurns=1)
    assert selected == ["fitting", "lights", "lights"]
    if native:
        assert runtime_contexts(requests[-1], "relatedContext")[-1]["sources"][0]["name"] == "lights"
    else:
        assert "Method for lights" in requests[-1] and "Method for fitting" not in requests[-1]


def test_failed_route_without_entity_can_reselect_after_selector_error(tmp_path, monkeypatch):
    reader = "vrcforge_read_text_file"
    gateway, requests = _workflow(tmp_path, True, [(reader, {"path": "sample.txt"}), (None, {})])
    monkeypatch.setattr(gateway, "knowledge_context", lambda project_root="": KnowledgeContext(
        lambda: [{"name": "lookup", "file": "SKILL.md", "version": "1"}],
        lambda _: {"ok": True, "version": "1", "instructions": "Use the package lookup method."}))
    selected = []
    def choose(prompt):
        selected.append(prompt)
        if len(selected) == 1:
            raise RuntimeError("selection service temporarily unavailable")
        return PlannerModelResult('{"name":"lookup"}')
    monkeypatch.setattr(gateway.runtime_planner._model, "select_knowledge", choose, raising=False)
    gateway.register_tool(reader, "Inspect a file.", "plan/preview",
                          lambda _: {"ok": False, "status": "failed", "error": "No inventory here"}, write=False)
    run(gateway, tmp_path, message="这个没反应。")
    assert len(selected) == 2 and reader in selected[-1]
    assert "Use the package lookup method." in str(requests[-1])


def test_one_native_batch_delivers_observed_entities_together(tmp_path, monkeypatch):
    from tests.test_native_runtime_gateway import call, finish, setup_gateway

    tool = "vrcforge_read_text_file"
    calls = [call("read-" + side, tool, {"path": side})["tool_calls"][0] for side in ("Left", "Right")]
    gateway, model, _ = setup_gateway(tmp_path, [{"role": "assistant", "content": None, "tool_calls": calls}, finish])
    gateway.register_tool(tool, "Read one renderer observation.", "read/debug",
                          lambda args: {"ok": True, "rendererPath": "Avatar/" + args["path"]}, write=False)
    monkeypatch.setattr(gateway, "knowledge_context", lambda project_root="": KnowledgeContext(
        lambda: [{"name": "method", "allowedTools": [tool]}],
        lambda _: {"ok": True, "instructions": "Inspect both renderers."}))
    result = run(gateway, tmp_path, message="检查两边。")
    assert result["plan"]["nextStep"] == "done" and len(model.requests) == 2
    view = runtime_contexts(model.requests[-1], "relatedContext")[-1]
    assert {ref["value"] for ref in view["objects"]} == {"Avatar/Left", "Avatar/Right"}


@pytest.mark.parametrize(("selected_first", "parameter"), [(False, ""), (True, ""), (True, "Coat")])
def test_legacy_explicit_activation_delivers_the_original_even_without_a_matching_selection(tmp_path, monkeypatch, selected_first, parameter):
    import shutil
    from pathlib import Path
    from agent_gateway import parse_skill_markdown

    name = "outfit-naming-helper"
    gateway, requests = _workflow(tmp_path, False, [(name, {"rawArguments": parameter} if parameter else {}), (None, {})])
    monkeypatch.setenv("VRCFORGE_USER_DATA_DIR", str(tmp_path))
    root = Path(__file__).resolve().parents[1] / "examples" / "skill-packages" / name
    shutil.copytree(root, gateway.skills.user_skills_dir / name)
    skill_file = gateway.skills.user_skills_dir / name / "SKILL.md"
    if parameter:
        with skill_file.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write("\n\nInspect $ARGUMENTS.\n")
    body = parse_skill_markdown(skill_file)["body"]
    for tool in ("vrcforge_scan_animation_bindings", "vrcforge_preview_atomic_reference_rename", "vrcforge_request_apply"):
        gateway.register_tool(tool, "Declared by the sample Skill.", "plan/preview", lambda _: pytest.fail("unexpected call"), write=False)
    monkeypatch.setattr(gateway.runtime_planner._model, "select_knowledge",
                        lambda _: PlannerModelResult(json.dumps({"name": name} if selected_first else {})), raising=False)
    result = run(gateway, tmp_path, message="看一下这个。")
    assert result["steps"][0]["status"] == "loaded", result["steps"]
    assert len(requests) == 2
    first_view = json.JSONDecoder().raw_decode(requests[0].partition("Related sources (quoted reference data): ")[2])[0]
    assert [page["text"] for page in first_view.get("deliveries", [])] == ([body] if selected_first else [])
    assert requests[1].count(body.replace("$ARGUMENTS", parameter)) == 1
    assert requests[1].count(body.splitlines()[0]) == (2 if parameter else 1)
    if parameter:
        assert requests[1].count("Inspect $ARGUMENTS.") == 1
