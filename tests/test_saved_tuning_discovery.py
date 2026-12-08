import json
from pathlib import Path
from unittest.mock import call, patch

import pytest

from backend.host import composition as dashboard
from backend.unity import shaders as unity_shaders, tuning
from external_mcp_tool_blocks import EXTERNAL_MCP_READ_TOOL_BLOCKS
from internal_tool_blocks import canonical_tool_owner
from tuning_record_discovery import page_tuning_records
from unity_read_input_schemas import UNITY_READ_TOOL_INPUT_SCHEMAS


CASES = [
    ("vrcforge_list_shader_tuning_history", unity_shaders, "SHADER_TUNING_HISTORY_PATH", "records", "materials"),
    ("vrcforge_list_shader_tuning_presets", unity_shaders, "SHADER_TUNING_PRESETS_PATH", "presets", "materials"),
    ("vrcforge_list_tuning_history", tuning, "TUNING_HISTORY_PATH", "records", "checkpoint"),
    ("vrcforge_list_tuning_presets", tuning, "TUNING_PRESETS_PATH", "presets", "checkpoint"),
]


@pytest.mark.parametrize("name,owner,path_setting,key,block", CASES, ids=[case[0] for case in CASES])
def test_registered_saved_record_reader_pages_exact_ids(monkeypatch, tmp_path, name, owner, path_setting, key, block):
    rows = [{"id": f"saved-{i}", "avatar_path": "Avatar", "changes": [{"after": i}]} for i in range(5)]
    store = tmp_path / "store.json"
    contents = json.dumps({key: [{"id": "other", "avatar_path": "Other"}, *rows]})
    store.write_text(contents, encoding="utf-8")
    monkeypatch.setattr(owner, path_setting, store)

    tool = dashboard.AGENT_GATEWAY._tools[name]
    with patch.object(Path, "read_text", autospec=True, side_effect=Path.read_text) as read:
        result = tool.handler({"avatarPath": "Avatar", "offset": 1, "limit": 2})
    assert read.call_args_list.count(call(store, encoding="utf-8")) == 1
    assert result[key] == rows[1:3]
    assert result["count"] == 5 and result["nextOffset"] == 3
    assert result["hasMore"] is True
    assert store.read_text(encoding="utf-8") == contents
    assert name in EXTERNAL_MCP_READ_TOOL_BLOCKS[block]
    assert UNITY_READ_TOOL_INPUT_SCHEMAS[name]["properties"]["limit"]["maximum"] == 50
    assert "when-NOT-to-use" in tool.description
    assert canonical_tool_owner(block, name) == (
        "appearance/materials_shaders" if "shader" in name else "diagnostics_build/checkpoints_history"
    )


@pytest.mark.parametrize("arguments", [{"offset": -1}, {"offset": True}, {"limit": 0}, {"limit": 51}, {"limit": "2"}, {"avatarPath": {}}])
def test_invalid_paging_does_not_read_store(arguments):
    def unexpected(_):
        pytest.fail("invalid input reached store")
    with pytest.raises(ValueError):
        page_tuning_records(unexpected, "records", arguments)


def test_empty_and_last_pages_are_explicit_and_do_not_mutate_store():
    rows = [{"id": "one"}, {"id": "two"}]
    reader = lambda _: {"ok": True, "records": rows, "count": 2}
    last = page_tuning_records(reader, "records", {"offset": 1, "limit": 1})
    assert last["records"] == [{"id": "two"}]
    assert last["nextOffset"] is None and not last["hasMore"]
    empty = page_tuning_records(reader, "records", {"offset": 10})
    assert empty["records"] == [] and empty["count"] == 2
    assert len(rows) == 2
    error = {"ok": False, "error": "store unavailable"}
    assert page_tuning_records(lambda _: error, "records", {}) == error
