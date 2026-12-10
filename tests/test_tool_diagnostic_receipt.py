import json
from pathlib import Path

import pytest
import vrcforge_runtime_paths as paths
from backend.diagnostics.tool_receipt import diagnostic_receipt


def test_oversized_evidence_keeps_exception_and_exact_archive(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "DATA_DIR", tmp_path)
    facts = {"rawOutput": "begin\n" + ("long text\n" * 2000) + "end",
             "exceptionItems": [{"entry": "Packages/com.example.package", "members": ["pathname"]}]}
    decision = {"status": "warning"}
    receipt = diagnostic_receipt(facts, decision)
    assert receipt["facts"]["exceptionItems"] == facts["exceptionItems"]
    assert receipt["facts"]["rawOutput"]["head"].startswith("begin\n")
    assert receipt["facts"]["rawOutput"]["tail"].endswith("end")
    assert json.loads(Path(receipt["fullOutputPath"]).read_text("utf-8")) == {
        "facts": facts, "decision": decision}


@pytest.mark.parametrize("asset_root", ["Assets", "Packages"])
def test_misconfigured_runtime_root_never_archives_into_unity(tmp_path, monkeypatch, asset_root):
    (tmp_path / "ProjectSettings").mkdir()
    monkeypatch.setattr(paths, "DATA_DIR", tmp_path / asset_root)
    monkeypatch.setattr(paths, "default_user_data_root", lambda: tmp_path / "user-data")
    receipt = diagnostic_receipt({"exception": "x" * 9000}, {"status": "failed"})
    assert Path(receipt["fullOutputPath"]).is_relative_to(tmp_path / "user-data" / "diagnostics")
    assert not (tmp_path / asset_root).exists()
