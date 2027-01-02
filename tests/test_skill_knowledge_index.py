from backend.skills.knowledge_index import build_knowledge_index, match_section


def source(*, mtime=7):
    return {
        "name": "sample-workflow", "version": "1",
        "entrypointTool": "vrcforge_first_step",
        "recommendedTools": ["vrcforge_scan_state", "scan_state"],
        "allowedTools": ["vrcforge_other_tool"],
        "_mtimeKey": {"SKILL.md": mtime, "references/workflow.md": mtime},
        "contents": {
            "SKILL.md": "# Sample\n## Required order\nInspect the state before changing anything.\n" + "x" * 4000,
            "references/workflow.md": "# Workflow\n## Restore\nWhen a transient change is finished, restore the original state.\n\n### Verify\nRead the result after applying the change.",
            "references/notes.txt": "This is not a markdown reference.",
        },
    }


def test_index_includes_tool_links_bounded_core_all_markdown_references_and_sections():
    entry, = build_knowledge_index([source()])

    assert entry["entrypointTool"] == "first_step"
    assert entry["tools"] == {"first_step", "scan_state"}
    assert len(entry["coreGuidance"].encode("utf-8")) <= 2500
    assert [row["file"] for row in entry["references"]] == ["references/workflow.md"]
    section, = entry["references"][0]["sections"][:1]
    assert section["heading"] == "Restore"
    assert "restore the original state" in section["summary"]
    assert "restore" in section["tokens"]
    assert "restore the original state" in section["body"]
    assert "Read the result after applying" in entry["references"][0]["body"]


def test_core_keeps_a_utf8_bounded_prefix_for_long_single_line_guidance():
    row = source()
    row["contents"]["SKILL.md"] = "指引" * 3000

    entry, = build_knowledge_index([row])

    assert entry["coreGuidance"]
    assert len(entry["coreGuidance"].encode("utf-8")) <= 2500


def test_short_core_preserves_all_sections():
    row = source()
    row["contents"]["SKILL.md"] = (
        "# Sample\n## Scope\nScope evidence.\n## Setup\nSetup evidence.\n"
        "## Body\nBody evidence.\n## Review\nReview evidence."
    )

    entry, = build_knowledge_index([row])

    assert all(text in entry["coreGuidance"] for text in ("Scope evidence", "Setup evidence", "Body evidence", "Review evidence"))


def test_core_uses_skill_scope_to_select_relevant_lines_across_sections():
    row = source()
    row["scope"] = "skin exposure and body shape recovery"
    row["contents"]["SKILL.md"] = (
        "# Sample\n## Scope\nInspect the avatar identity.\n## Body\n"
        "Inspect the frame. Confirm positioning. Measure alignment. "
        "Check the body shape recovery and skin exposure after changing outfits.\n" + "x" * 2600
    )

    entry, = build_knowledge_index([row])

    assert "body shape recovery" in entry["coreGuidance"]
    assert "skin exposure" in entry["coreGuidance"]


def test_section_match_uses_reference_terms_and_returns_source_location():
    entry, = build_knowledge_index([source()])

    found = match_section(entry, "restore original state")

    assert found is not None
    assert found["file"] == "references/workflow.md"
    assert found["heading"] == "Restore"


def test_section_match_drops_single_digit_noise():
    entry, = build_knowledge_index([source()])

    assert match_section(entry, "7") is None


def test_index_parse_cache_tracks_source_mtime():
    first, = build_knowledge_index([source(mtime=7)])
    same, = build_knowledge_index([source(mtime=7)])
    changed, = build_knowledge_index([source(mtime=8)])

    assert first["references"] is same["references"]
    assert changed["references"] is not first["references"]
