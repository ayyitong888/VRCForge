from __future__ import annotations

import subprocess

import pytest

from backend.host import composition
from bounded_process import BoundedProcessResult


@pytest.fixture
def search(tmp_path, monkeypatch):
    tool = composition.AGENT_GATEWAY._tools["vrcforge_package_search"]
    cli = tmp_path / "vrc-get.exe"
    cli.touch()
    monkeypatch.setenv("VRCFORGE_VRC_GET_PATH", str(cli))

    def invoke(query, stdout="", *, code=0, truncated=False, error=None):
        def run(argv, **options):
            assert argv == [str(cli), "search", "--offline", "--", query]
            assert options["cwd"] == str(tmp_path)
            if error:
                raise error
            return BoundedProcessResult(code, stdout, "", truncated, False)

        monkeypatch.setattr("backend.workspace.package_search.run_bounded_process", run)
        return tool.handler({"query": query})

    return invoke


def test_package_search_returns_cli_ids_and_preserves_multiple_candidates(search):
    result = search("Manager", (
        "Avatars 3.0 Manager version 2.1.2\n(dev.vrlabs.av3manager)\n\n"
        "Gesture Manager version 3.9.9\n(vrchat.blackstartx.gesture-manager)\n"
        "Preview avatar animations.\nSecond line.\n\n"
    ))
    assert result["ok"] and result["offline"]
    assert [item["packageId"] for item in result["packages"]] == [
        "dev.vrlabs.av3manager", "vrchat.blackstartx.gesture-manager",
    ]
    assert result["packages"][1] == {
        "packageId": "vrchat.blackstartx.gesture-manager", "displayName": "Gesture Manager",
        "version": "3.9.9", "description": "Preview avatar animations.\nSecond line.",
    }


def test_search_keeps_packages_without_display_names(search):
    result = search("example", (
        "Example version 2.0.0\n(dev.example.named)\nFirst package.\n\n"
        "dev.example.unnamed version 1.2.3\nSecond package.\n\n"
    ))
    assert result["packages"][0]["description"] == "First package."
    assert result["packages"][1] == {
        "packageId": "dev.example.unnamed", "displayName": "", "version": "1.2.3",
        "description": "Second package.",
    }


def test_package_search_distinguishes_cache_miss_from_failed_search(search):
    empty = search("--help", "No matching package found!\n")
    assert empty["ok"] and empty["offline"] and empty["packages"] == []
    for failed in (
        search("name", code=1),
        search("name", "unexpected output"),
        search("name", "No matching package found!", truncated=True),
        search("name", error=subprocess.TimeoutExpired("vrc-get", 10)),
    ):
        assert not failed["ok"] and failed["error"]
        assert "packages" not in failed
