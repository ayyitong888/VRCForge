from backend.context import assembly as context_assembly
from backend.context import observations
from backend.context.observations import RuntimePlannerDesktopObservation
import json
from pathlib import Path

import dashboard_server
from backend.agent.planner import RuntimePlannerService
import pytest
from backend.tools.contracts import EXPOSURE_LAYER_PLANNING


NAMES = {
    "list_directory",
    "read_text_file",
    "find_files",
    "search_text",
}

INTERNAL_NAMES = {f"vrcforge_{name}" for name in NAMES}


def test_line_range_reads_complete_function_beyond_planner_prefix(tmp_path: Path) -> None:
    from backend.context.observations import planner_read_output_evidence

    target = tmp_path / "source.py"
    body = "def inspect():\n    value = 42\n    return value\n"
    target.write_text("# padding\n" * 800 + body, encoding="utf-8", newline="\n")
    tool = dashboard_server.AGENT_GATEWAY._tools["vrcforge_read_text_file"]
    result = tool.handler({"path": str(target), "startLine": 801, "endLine": 803,
                           "_generalAllowedRoots": [str(target)]})
    evidence = planner_read_output_evidence("vrcforge_read_text_file", result)
    assert evidence["text"] == body
    assert evidence["startLine"] == 801 and evidence["endLine"] == 803
    assert evidence["truncated"] is False


def test_line_range_preserves_redaction_and_rejects_invalid_ranges(tmp_path: Path) -> None:
    import pytest
    from general_agent_tools import read_text_file

    target = tmp_path / "source.txt"
    target.write_text("intro\npassword=super-secret\nlast\n", encoding="utf-8")
    from dashboard_server import DIAGNOSTICS
    result = read_text_file(target, allowed_roots=[target], start_line=2, end_line=3)
    assert result["text"].encode("utf-8") == b"".join(target.read_bytes().splitlines(keepends=True)[1:3])
    exported = DIAGNOSTICS.archive.redact_support_payload(result)
    assert "super-secret" not in exported["text"] and "last" in exported["text"]
    for start, end in ((0, 2), (3, 2), (True, 2), (1, False), (99, 100)):
        with pytest.raises(ValueError):
            read_text_file(target, allowed_roots=[target], start_line=start, end_line=end)
    target.write_text("-----BEGIN PRIVATE KEY-----\nZml4dHVyZS1vbmx5\n-----END PRIVATE KEY-----\nlast\n", encoding="utf-8")
    assert read_text_file(target, allowed_roots=[target], start_line=4, end_line=4)["text"].strip() == "last"
    local_block = read_text_file(target, allowed_roots=[target], start_line=1, end_line=3)
    assert "Zml4dHVyZS1vbmx5" in local_block["text"]
    exported_block = DIAGNOSTICS.archive.redact_support_payload(local_block)["text"]
    assert "Zml4dHVyZS1vbmx5" not in exported_block
    assert "[REDACTED]" in exported_block


def test_general_filesystem_tools_are_registered_read_only() -> None:
    registered = {name: dashboard_server.AGENT_GATEWAY._tools[name] for name in INTERNAL_NAMES}
    assert set(registered) == INTERNAL_NAMES
    assert all(tool.write is False for tool in registered.values())
    assert all("when-to-use:" in tool.description for tool in registered.values())
    assert all("when-NOT-to-use:" in tool.description for tool in registered.values())


def test_general_filesystem_tools_are_visible_without_unity_project() -> None:
    catalog = dashboard_server.create_runtime_planner_catalog().read(
        EXPOSURE_LAYER_PLANNING,
        project_context_active=False,
    )
    visible = {tool.name: tool for tool in catalog.visible_tools}
    assert NAMES <= set(visible)
    assert all(visible[name].write is False for name in NAMES)
    assert {visible[name].runtime_name for name in NAMES} == INTERNAL_NAMES
    assert {name for name in visible if name.startswith("unity_")} == {
        "unity_project_create_plan", "unity_project_lifecycle_status",
    }
    assert not visible["unity_project_create_plan"].write
    assert not visible["unity_project_lifecycle_status"].write


def test_general_filesystem_handlers_work_with_camel_case_bounds(tmp_path: Path) -> None:
    (tmp_path / "note.txt").write_text("hello", encoding="utf-8")
    result = dashboard_server.AGENT_GATEWAY._tools["vrcforge_read_text_file"].handler(
        {"path": str(tmp_path / "note.txt"), "maxBytes": 3, "pageChars": 3,
         "_generalAllowedRoots": [str(tmp_path)]}
    )
    assert result["text"] == "hel"
    assert result["hasMore"] is True and result["nextTextOffset"] == 3


def test_general_search_returns_a_model_visible_semantic_summary(tmp_path: Path) -> None:
    (tmp_path / "note.txt").write_text("encryption marker", encoding="utf-8")

    result = dashboard_server.AGENT_GATEWAY._tools["vrcforge_search_text"].handler(
        {"path": str(tmp_path), "query": "encryption", "_generalAllowedRoots": [str(tmp_path)]}
    )

    assert "note.txt" in result["summary"]
    assert "encryption marker" in result["summary"]


def test_over_inline_limit_read_pages_complete_same_authorized_file(tmp_path: Path) -> None:
    from backend.context.observations import planner_read_output_evidence

    target = tmp_path / "fixture.txt"
    content = "padding\n" * 20000 + "EVIDENCE_TAIL = amber-lattice-946\n"
    target.write_text(content, encoding="utf-8", newline="\n")
    roots = [str(target)]
    tools = dashboard_server.AGENT_GATEWAY._tools
    parts, offset = [], 0
    while True:
        result = tools["vrcforge_read_text_file"].handler({"path": str(target), "maxBytes": 131072,
            "textOffset": offset, "pageChars": 32000, "_generalAllowedRoots": roots})
        evidence = planner_read_output_evidence("vrcforge_read_text_file", result)
        assert evidence["text"] == result["text"]
        assert result["textOffset"] == offset
        parts.append(result["text"])
        if not result["hasMore"]:
            break
        assert result["nextTextOffset"] > offset
        offset = result["nextTextOffset"]
    assert "".join(parts) == content
    denied = tmp_path / "not-authorized.txt"
    denied.write_text("must not read", encoding="utf-8")
    with pytest.raises(PermissionError):
        tools["vrcforge_read_text_file"].handler({"path": str(denied), "_generalAllowedRoots": roots})


def test_directory_listing_directs_the_loop_to_materially_new_evidence(tmp_path: Path) -> None:
    for index in range(40):
        (tmp_path / f"very-long-evidence-candidate-{index:02d}.txt").write_text("hello", encoding="utf-8")

    result = dashboard_server.AGENT_GATEWAY._tools["vrcforge_list_directory"].handler(
        {"path": str(tmp_path), "_generalAllowedRoots": [str(tmp_path)]}
    )

    assert "Do not repeat" in result["notice"]
    assert "find_files" in result["notice"]
    assert "vrcforge_" not in result["notice"]
    planner = RuntimePlannerService(
        catalog=dashboard_server.create_runtime_planner_catalog(),
        desktop=RuntimePlannerDesktopObservation(dashboard_server.AGENT_GATEWAY.desktop.desktop_action_observation),
    )
    observation = observations.llm_loop_step_observation(context_assembly.complete_model_information, planner.projection,
        {
            "tool": "vrcforge_list_directory",
            "kind": "skill",
            "status": "executed",
            "result": result,
            "outcome": {
                "status": "ok",
                "summary": result["summary"],
                "verification": {"state": "not_required", "checks": []},
            },
        }
    )
    assert "Do not repeat" in observation
