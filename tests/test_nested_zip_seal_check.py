from pathlib import Path
from zipfile import ZipFile

from prepared_unity_execution import install_prepared_calls
from tests.test_import_asset_checkpoint_scope import _nested_package_fixture, _prepare


def test_selected_member_is_read_from_current_archive_for_checkpoint(tmp_path: Path):
    project, source, staging, calls, evidence = _nested_package_fixture(tmp_path)
    with ZipFile(source, "a") as archive:
        archive.writestr("companion.txt", "changed since approval")
    receipt = _prepare(project, install_prepared_calls({}, calls, evidence))
    assert receipt["ok"] is True, receipt
    assert "Assets/Outfits/Dress.prefab" in receipt["assetFootprint"]["archiveAbsentFiles"]
    assert not list(staging.iterdir())


def test_unavailable_selected_member_identifies_the_failure_without_writing(tmp_path: Path):
    project, source, staging, calls, evidence = _nested_package_fixture(tmp_path)
    with ZipFile(source, "w") as archive:
        archive.writestr("other.unitypackage", "different selection")
    receipt = _prepare(project, install_prepared_calls({}, calls, evidence))
    assert receipt["ok"] is False and receipt["mutationStarted"] is False
    assert "Selected archive member" in receipt["error"]
    assert not list(staging.iterdir())
