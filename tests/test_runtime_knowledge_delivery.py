import json

import pytest

from knowledge_context import KnowledgeContext
from runtime_planner_service import PlannerModelResult
from tests.test_investigation_feedback import _workflow
from tests.test_native_context_compaction import runtime_contexts
from tests.test_native_runtime_gateway import run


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

    monkeypatch.setattr(gateway, "knowledge_context", lambda: KnowledgeContext(lambda: rows, read))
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
    assert first["deliveries"] == [{"name": "fitting", "file": "references/method.md", "version": "1",
                                    "start": 0, "end": len(body), "totalChars": len(body), "text": body}]
    assert any(ref["kind"] == "rendererPath" and ref["value"] == "Avatar/Coat/Mesh" for ref in last["objects"])


def test_same_turn_compaction_restores_the_selected_body_to_the_provider():
    from tests.test_native_context_compaction import Compactor, fixture
    compactor = Compactor()
    _, planner, model, turn = fixture(compactor, old_context_repeats=25_000, limit=64_000)
    body = "Keep the measured original setting."
    source = {"name": "fitting", "file": "SKILL.md", "version": "1"}
    related = {"sources": [source], "deliveries": [{**source, "text": body, "start": 0, "end": len(body), "totalChars": len(body)}]}
    from agent_runtime_session_state import NATIVE_RUNTIME_CONTEXT_PREFIX, native_runtime_observation
    messages, _ = turn.request_history()
    turn.persist_request_context([*messages, native_runtime_observation(
        NATIVE_RUNTIME_CONTEXT_PREFIX + json.dumps({"relatedContext": related}))])
    with planner.bind_turn({}):
        planner.plan_agent_turn("Continue checking", {}, {"relatedContext": related}, native_turn=turn)
    assert turn.compaction["applied"]
    pages = [page for context in runtime_contexts(model.requests[-1], "relatedContext") for page in context.get("deliveries", ())]
    assert pages == related["deliveries"]


@pytest.mark.parametrize("native", [True, False], ids=["native", "legacy"])
def test_same_todo_reuses_its_section_and_reused_id_with_a_new_target_can_choose_again(tmp_path, monkeypatch, native):
    gateway, requests = _workflow(tmp_path, native, [(None, {})] * 4)
    sources = [{"name": name, "file": "SKILL.md", "version": "1"} for name in ("fitting", "lights")]
    monkeypatch.setattr(gateway, "knowledge_context", lambda: KnowledgeContext(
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
            gateway.update_agent_progress("work", {**scope, "status": "in_progress",
                                                   "investigation": {"targetRefs": ["Avatar/Light"], "feedbackRefs": [turn]}})
        run(gateway, tmp_path, clientTurnId=turn, message=message, maxAgenticTurns=1)
    assert selected == ["fitting", "lights", "lights"]
    if native:
        assert runtime_contexts(requests[-1], "relatedContext")[-1]["sources"][0]["name"] == "lights"
    else:
        assert "Method for lights" in requests[-1] and "Method for fitting" not in requests[-1]


def test_failed_route_without_entity_can_reselect_after_selector_error(tmp_path, monkeypatch):
    reader = "vrcforge_read_text_file"
    gateway, requests = _workflow(tmp_path, True, [(reader, {"path": "sample.txt"}), (None, {})])
    monkeypatch.setattr(gateway, "knowledge_context", lambda: KnowledgeContext(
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
    monkeypatch.setattr(gateway, "knowledge_context", lambda: KnowledgeContext(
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
