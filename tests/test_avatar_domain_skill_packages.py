from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from agent_runtime_session_state import NATIVE_RUNTIME_CONTEXT_PREFIX
from backend.host import composition
from backend.skills.catalog import RUNTIME_SKILL_SUPPORT_MAX_FILES, parse_skill_markdown
from skill_packages import SkillPackageService
from test_agent_configured_provider_loop import _configured_service, _isolated_gateway, _planner_loopback
from test_skill_package_projection_service import _projection
from test_external_installed_skill_registry import isolated_installed_skill_gateway


ROOT = Path(__file__).resolve().parents[1]
SOURCES = tuple(sorted(
    path.parent for pattern in ("artifacts/skills/vrcforge-avatar-*/manifest.json",
                                "examples/skill-packages/*/manifest.json")
    for path in ROOT.glob(pattern)
    if json.loads(path.read_text(encoding="utf-8")).get("execution") != "deterministic"
))
BOOTH_EVIDENCE_LOCAL_READ_TOOLS = {
    "vrcforge_list_directory",
    "vrcforge_find_files",
    "vrcforge_read_text_file",
}


def _json(path: Path) -> dict[str, object]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    return payload


def _install_sources(tmp_path, gateway, sources):
    store = SkillPackageService(tmp_path / "skill-packages", vrcforge_version="2.0.0")
    signer = store.generate_signing_keypair()
    store.trust_signer(signer.fingerprint, reason="isolated source package")
    projection = _projection(gateway.skills.user_skills_dir)
    for root in sources:
        package = store.export_release(root, tmp_path / f"{root.name}.vsk", signer.private_key_pem)
        installed = store.install(package.package_path, source="source-test")
        projection.project_installed(installed.installed_path, _json(root / "manifest.json"))


@pytest.fixture(scope="module")
def registered_tools():
    gateway = composition.AGENT_GATEWAY
    return set(gateway.registered_tool_names()) | {
        tool["name"] for tool in gateway.build_external_mcp_tools("execution", tool_blocks=["*"])
    }


@pytest.mark.parametrize("root", SOURCES, ids=lambda root: root.name)
def test_agentic_source_activation_and_reference_readback(tmp_path, root, registered_tools):
    manifest = _json(root / "manifest.json")
    parsed = parse_skill_markdown(root / "SKILL.md")
    assert manifest["skill_name"] == parsed["name"] == root.name
    assert manifest["execution"] == "agentic"
    assert not {"workflow", "executionPlan"}.intersection(manifest["entrypoints"])
    assert not list((root / "workflows").glob("*.json"))
    contract = SkillPackageService.validate_agentic_skill_contract(manifest, root)
    assert contract["readOnly"] == (parsed["permissionMode"] == "read_only")
    assert not parsed.get("allowedTools")
    assert set(parsed["recommendedTools"]) <= registered_tools
    assert 5 <= len(parsed["recommendedTools"]) <= 12
    assert set(parsed["supportFiles"]) == {value for key, value in manifest["entrypoints"].items() if key != "skill"}
    assert len(parsed["supportFiles"]) <= RUNTIME_SKILL_SUPPORT_MAX_FILES

    gateway = composition.AGENT_GATEWAY
    with isolated_installed_skill_gateway(tmp_path):
        if root.name not in {"vrcforge-docs", "vrcforge-first-run-guide"}:
            _install_sources(tmp_path, gateway, [root])
        loaded = gateway.runtime_skills.execute(root.name, {"activate": True}, "skill-test")
        assert loaded["status"] == "loaded", loaded
        payload = loaded["result"]
        assert payload["instructions"] == parsed["body"]
        assert payload["recommendedTools"] == parsed["recommendedTools"]
        assert payload["permissionMode"] == parsed["permissionMode"]
        paths = {item["path"]: item for item in payload["supportFiles"]}
        assert set(paths) == set(parsed["supportFiles"])
        for relative, item in paths.items():
            if relative.startswith("references/"):
                assert "content" not in item
            read = composition.EXTERNAL_INSTALLED_SKILL_REGISTRY.read_installed_skill(
                {"name": root.name, "file": relative}
            )
            assert read["content"] == (root / relative).read_text(encoding="utf-8")


def test_native_turn_can_consult_wardrobe_animation_and_menu_without_exiting(tmp_path, monkeypatch):
    sources = [ROOT / "artifacts/skills" / f"vrcforge-avatar-{suffix}"
               for suffix in ("wardrobe", "animation", "expression-menu")]
    monkeypatch.setenv("VRCFORGE_USER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NO_PROXY", "*")
    responses = [{"action": "skill", "skill_tool": "activate_skill",
                  "skill_params": {"name": path.name, "arguments": {"source": "explicit"}}}
                 for path in sources] + [{"assistant_text": "Reviewed the three guides."}]
    responses.insert(-1, {"action": "skill", "skill_tool": "vrcforge_exit_skill",
                          "skill_params": {"name": sources[-1].name, "reason": "The three guide reads are complete."}})
    records = []
    with _planner_loopback(responses, records, native=True) as url, _isolated_gateway(tmp_path) as gateway:
        _install_sources(tmp_path, gateway, sources)
        configured = _configured_service(tmp_path / "provider-config.json", url)
        project = tmp_path / "project"
        project.mkdir()
        with patch.object(composition._RUNTIME_PLANNER_TURN, "configuration", configured):
            result = gateway.turns.run_turn({
                "message": "Consult the wardrobe, animation and expression menu guides together.",
                "provider": "custom", "model": "loop-model", "projectPath": str(project),
                "sessionId": "three-guides", "clientTurnId": "consult", "maxAgenticTurns": 5,
            })
    assert [(step["tool"], step["status"]) for step in result["steps"]] == [
        *((path.name, "loaded") for path in sources), ("vrcforge_exit_skill", "executed"),
    ]
    # The first request exposes one activation entry while guide bodies remain lazy.
    descriptions = {
        tool["name"]: tool["description"]
        for message in records[0]["body"]["messages"]
        if str(message.get("content")).startswith(NATIVE_RUNTIME_CONTEXT_PREFIX)
        for tool in json.loads(message["content"][len(NATIVE_RUNTIME_CONTEXT_PREFIX):]).get("activatedToolDefinitions", [])
    }
    assert "activate_skill" in descriptions
    assert not {path.name for path in sources} & set(descriptions)
    inputs = [json.loads(message["content"])["observations"][0]["observation"]
              for message in records[-1]["body"]["messages"] if message.get("tool_call_id")]
    inputs = [text for text in inputs if any(parse_skill_markdown(path / "SKILL.md")["body"].splitlines()[0] in text
                                             for path in sources)]
    assert [text.replace("\r\n", "\n") for text in inputs] == [
        parse_skill_markdown(path / "SKILL.md")["body"].replace("\r\n", "\n") for path in sources
    ]


def test_read_only_audit_direct_invocation_resolves_the_registered_entrypoint(tmp_path, monkeypatch):
    gateway = composition.AGENT_GATEWAY
    root = ROOT / "examples/skill-packages/read-only-avatar-audit"
    dispatched = []

    def observe(tool, *_args):
        dispatched.append(tool.name)
        return {"ok": True, "avatars": []}

    with isolated_installed_skill_gateway(tmp_path):
        _install_sources(tmp_path, gateway, [root])
        executor = gateway.runtime_skills
        monkeypatch.setattr(executor, "_ports", replace(executor._ports, invoke_tool=observe))
        direct = executor.execute(root.name, {}, "audit")
    assert direct["status"] == "executed"
    assert dispatched == ["vrcforge_list_avatars"]


def test_booth_web_and_image_readers_are_internal_only_in_public_mcp_inventory() -> None:
    public = {
        tool["name"]
        for tool in composition.AGENT_GATEWAY.build_external_mcp_tools(
            "execution", tool_blocks=["*"]
        )
    }
    assert BOOTH_EVIDENCE_LOCAL_READ_TOOLS <= public
    assert not public & {
        "vrcforge_web_search", "vrcforge_web_fetch", "vrcforge_read_local_image"
    }
