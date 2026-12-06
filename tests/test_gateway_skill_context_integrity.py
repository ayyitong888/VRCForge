"""Regression for the gateway producer's loaded-skill context fidelity."""

import json
import shutil
from pathlib import Path
from unittest.mock import patch

import pytest

import dashboard_server
from agent_gateway import parse_skill_markdown
from agent_runtime_session_state import NATIVE_RUNTIME_CONTEXT_PREFIX
from test_agent_configured_provider_loop import _configured_service, _isolated_gateway, _planner_loopback
from test_agent_loop_p0 import AgentLoopP0Tests as _AgentLoopP0Tests

_AgentLoopP0Tests.__test__ = False


def test_loaded_skill_context_carries_scope_and_reader_without_positional_excerpts() -> None:
    fixture = _AgentLoopP0Tests("test_loaded_skill_instructions_reenter_planning_without_becoming_completion_evidence")
    fixture.setUp()
    try:
        gateway = fixture.gateway
        instruction = "HEAD|" + ("x" * 7000) + "|TAIL-SENTINEL"
        planner_calls = []

        def plan_next(_message, _params, _observe, _history=None, *, loop_state=None, **_kwargs):
            planner_calls.append(list(loop_state or []))
            if len(planner_calls) == 1:
                return {
                    "summary": "Load the installed workflow instructions.",
                    "reply": "",
                    "planner": "llm",
                    "skillNeeded": True,
                    "skillTool": "fixture-guidance",
                    "skillParams": {},
                    "writeNeeded": False,
                    "shellNeeded": False,
                    "continueLoop": False,
                    "nextStep": "call_skill",
                }
            return {
                "summary": "No real tool action was executed.",
                "reply": "I still need to execute the instructed tool.",
                "planner": "llm",
                "continueLoop": False,
                "nextStep": "done",
                "completionClaim": {"satisfied": True, "evidenceActionIds": []},
            }

        loaded = {
            "ok": True,
            "status": "loaded",
            "tool": "fixture-guidance",
            "result": {
                "name": "fixture-guidance",
                "skillType": "package",
                "source": "user",
                "instructions": instruction,
                "description": "Inspect health.",
                "allowedTools": ["vrcforge_health"],
                "disallowedTools": ["vrcforge_shell_process"],
            },
            "outcome": {
                "status": "ok",
                "summary": "Skill instructions loaded.",
                "verification": {"state": "not_required", "checks": []},
            },
        }
        with patch.object(gateway.runtime_planner, "plan_agent_turn", side_effect=plan_next), patch.object(
            type(gateway.runtime_skills), "execute", autospec=True, return_value=loaded
        ):
            gateway.runtime_message({"message": "use fixture guidance", "session_id": "long-skill-session"})

        assert len(planner_calls) == 2
        skill_context = planner_calls[1][0]["skillContext"]
        assert skill_context["scope"] == "Inspect health."
        assert not {"instructions", "constraints", "coverage"}.intersection(skill_context)
        assert "TAIL-SENTINEL" not in str(skill_context)
        assert skill_context["source"]["read"]["arguments"] == {"name": "fixture-guidance"}
    finally:
        fixture.tearDown()


@pytest.mark.parametrize(("source_dir", "paged", "parameter"), [
    ("artifacts/skills/vrcforge-avatar-wardrobe", False, ""),
    ("artifacts/skills/vrcforge-avatar-wardrobe", True, ""),
    ("examples/skill-packages/outfit-naming-helper", False, ""),
    ("examples/skill-packages/outfit-naming-helper", False, "Coat"),
], ids=["real-wardrobe", "paged-wardrobe-fixture", "short-skill", "parameterized"])
def test_activation_delivers_actual_skill_body_only_on_the_first_native_http_request(tmp_path, monkeypatch, source_dir, paged, parameter):
    source = Path(__file__).resolve().parents[1] / source_dir
    name = source.name
    instructions = parse_skill_markdown(source / "SKILL.md")["body"]
    wardrobe = name == "vrcforge-avatar-wardrobe"
    monkeypatch.setenv("VRCFORGE_USER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NO_PROXY", "*")
    installed = tmp_path / "skills" / name
    shutil.copytree(source, installed)
    if wardrobe:
        # Preserve the actual body and support files; exercise the instruction-only
        # branch by removing the Unity entrypoint from this isolated projection.
        skill_file = installed / "SKILL.md"
        skill_file.write_text(skill_file.read_text(encoding="utf-8").replace(
            "entrypoint-tool: vrcforge_list_avatars\n", "", 1), encoding="utf-8")
    skill_file = installed / "SKILL.md"
    assert parse_skill_markdown(skill_file)["body"] == instructions
    if parameter:
        with skill_file.open("a", encoding="utf-8") as stream:
            stream.write("\n\nInspect $ARGUMENTS.\n")
        instructions = parse_skill_markdown(skill_file)["body"]
    if paged:
        extra = "\n\n## Extended examples\n\n" + "Inspect the named target before applying an example.\n" * 260
        skill_file.write_text(skill_file.read_text(encoding="utf-8").rstrip() + extra, encoding="utf-8")
        instructions = parse_skill_markdown(skill_file)["body"]

    browse = {"action": "skill", "skill_tool": "load_internal_tool_block", "skill_params": {"tools": []}}
    records = []
    responses = [
        {"action": "skill", "skill_tool": name, "skill_params": {"rawArguments": parameter} if parameter else {}},
        browse,
        {"assistant_text": "Finished reviewing the activated Skill."},
        {"action": "skill", "skill_tool": "load_internal_tool_block", "skill_params": {
            "block": "project_environment/files", "tools": ["read_installed_skill"]}},
        {"action": "skill", "skill_tool": "read_installed_skill", "skill_params": {"name": name}},
        {"assistant_text": "Finished reading the installed Skill."},
    ]
    with _planner_loopback(responses, records, native=True) as base_url, _isolated_gateway(tmp_path) as gateway:
        configured = _configured_service(tmp_path / "provider-config.json", base_url)
        project = tmp_path / "project"
        project.mkdir()
        params = {"provider": "custom", "model": "loop-model", "projectPath": str(project), "maxAgenticTurns": 4}
        offered_pages = []
        with patch.object(dashboard_server, "PROVIDER_CONFIGURATION", configured):
            def select_after_activation(service, _intent, _investigation, steps, prior, *_args):
                if any(step.get("status") == "loaded" for step in steps):
                    selection = service.resolve(selection={"name": name, "file": "SKILL.md"}, expand=True)
                    [offered] = selection["deliveries"]
                    offered_pages.append(offered)
                    return selection, None, None
                return prior, None, None

            with patch.object(gateway, "_runtime_related_knowledge", side_effect=select_after_activation):
                activated = gateway.runtime_message({**params, "message": f"Activate the {name} Skill for this inspection.",
                    "sessionId": f"activation-{name}", "clientTurnId": "activate"})
            read = gateway.runtime_message({**params, "message": f"Only read the installed {name} Skill.",
                "sessionId": f"ordinary-read-{name}", "clientTurnId": "read"})

    assert [step["tool"] for step in activated["steps"]] == [name, "vrcforge_load_internal_tool_block"]
    assert activated["steps"][0]["status"] == "loaded"
    assert [step["tool"] for step in read["steps"]] == ["vrcforge_load_internal_tool_block", "vrcforge_read_installed_skill"]
    assert read["steps"][-1]["status"] == "executed"
    assert len(records) == len(responses)

    def scope(record):
        snapshots = [json.loads(message["content"][len(NATIVE_RUNTIME_CONTEXT_PREFIX):])
                     for message in record["body"]["messages"]
                     if str(message.get("content")).startswith(NATIVE_RUNTIME_CONTEXT_PREFIX)]
        return [snapshot for snapshot in snapshots if "skillContext" in snapshot][-1]

    def observation(record, call_id):
        [message] = [message for message in record["body"]["messages"] if message.get("tool_call_id") == call_id]
        [result] = json.loads(message["content"])["observations"]
        return result

    first_scope, later_scope = scope(records[1]), scope(records[2])
    selected = [json.loads(message["content"][len(NATIVE_RUNTIME_CONTEXT_PREFIX):])["relatedContext"]
                for message in records[1]["body"]["messages"] if message.get("role") == "system"
                and str(message.get("content")).startswith(NATIVE_RUNTIME_CONTEXT_PREFIX) and '"relatedContext"' in message["content"]][-1]
    assert selected["sources"][0]["name"] == name
    additional_pages = selected.get("deliveries", [])
    for current in (first_scope, later_scope):
        assert current["skillPolicy"]["name"] == name
        assert current["skillPolicy"]["allowedTools"]
        context = current["skillContext"]
        assert context["status"] == "active" and context["name"] == name
        assert context["scope"] == parse_skill_markdown(skill_file)["description"]
        assert not {"constraints", "coverage", "instructions"}.intersection(context)
        assert context["source"]["read"]["arguments"] == {"name": name}
        assert context["source"]["receipt"]["arguments"]["receiptId"].startswith("skill-activation:")
    assert scope(records[-1])["skillContext"] == {"status": "inactive"}
    assert "skillPolicy" not in scope(records[-1])

    activation = observation(records[1], "call-1")
    if parameter:
        assert "skillActivationSource" not in activation
        assert "Inspect Coat." in activation["observation"]
        assert any("Inspect $ARGUMENTS." in page["text"] for page in additional_pages)
        return
    origin = activation["skillActivationSource"]
    assert (origin["name"], origin["file"], origin.get("version"), origin["paged"]) == (
        name, "SKILL.md", selected["sources"][0].get("version"), paged)
    [offered] = offered_pages
    first = activation["observation"]
    later = observation(records[2], "call-1")["observation"]
    ordinary = observation(records[-1], "call-5")
    if paged:
        marker = "交付外观确实依赖尚未明确的默认选择时"
        assert "modelInformationPage=" in first
        page_text = first.split("modelInformationPage=", 1)[1]
        page, _ = json.JSONDecoder().raw_decode(page_text)
        expected = activated["steps"][0]["modelInformationRead"]["page"]
        assert page == {**expected, "nextRequest": {**expected["nextRequest"], "tool": "read_tool_result"}}
        [item] = page["items"]
        assert page["textOffset"] == 0 < len(item["value"]) < page["textTotalChars"]
        assert page["nextRequest"]["arguments"]["textOffset"] == len(item["value"])
        overlap = min(len(offered["text"]), len(item["value"]))
        assert offered["text"][:overlap] == item["value"][:overlap]
        assert offered["totalChars"] == page["textTotalChars"]
        assert all(p["start"] >= len(item["value"]) for p in additional_pages)
        assert marker in item["value"]
        assert "modelInformationPage=" in later
        assert marker in json.dumps(ordinary, ensure_ascii=False)
    else:
        assert not additional_pages
        assert first.startswith(offered["text"])
        assert first.replace("\r\n", "\n") == instructions.replace("\r\n", "\n")
        assert instructions.replace("\r\n", "\n") in later.replace("\r\n", "\n")
        if wardrobe:
            assert "交付外观确实依赖尚未明确的默认选择时" in json.dumps(ordinary, ensure_ascii=False)
        else:
            ordinary_text = ordinary["observation"].split("installedSkillRead=", 1)[1]
            ordinary_body, _ = json.JSONDecoder().raw_decode(ordinary_text)
            assert ordinary_body["instructions"].replace("\r\n", "\n") == instructions.replace("\r\n", "\n")





