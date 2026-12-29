"""Only immutable package data may cross the wait for the approved Unity job."""

import io
import tarfile
import zipfile
from dataclasses import replace
from pathlib import Path
from threading import Event, get_ident
from types import SimpleNamespace

import pytest

from backend.diagnostics.dispatch_timing import dispatch_clock
from tests.test_prepared_outfit_import_writes import (
    _approved, _completed_import, _pending_import, _prepare, _project, build_outfit_import_plan, composition,
)


@pytest.mark.parametrize("outcome", ["complete", "nested", "changed", "poll_failure"])
def test_only_source_scan_overlaps_pending_job(tmp_path, monkeypatch, outcome):
    project = _project(tmp_path)
    package = tmp_path / "source.unitypackage"
    path = "Assets/Example.txt"
    target = project / path
    data = b"Example"
    meta = b"guid: " + b"a" * 32 + b"\n"
    with tarfile.open(package, "w:gz") as archive:
        for leaf, body in (("asset", data), ("asset.meta", meta), ("pathname", path.encode())):
            member = tarfile.TarInfo("a" * 32 + "/" + leaf)
            member.size = len(body)
            archive.addfile(member, io.BytesIO(body))
    selected = None
    if outcome == "nested":
        selected = package.name
        bundle = tmp_path / "source.zip"
        with zipfile.ZipFile(bundle, "w") as archive:
            archive.write(package, selected)
        package = bundle
    plan = build_outfit_import_plan(package, project_path=project, dependency_mode="selected_only",
                                    selected_unitypackage=selected)
    prepared, _ = _prepare(tmp_path, plan, {"packagePath": str(package), "projectPath": str(project)})
    opened, polled = Event(), Event()
    reads = []
    submitted = {}
    original = tarfile.open
    owner = get_ident()

    def observe(*args, **kwargs):
        reads.append(get_ident())
        opened.set()
        assert polled.wait(3)
        return original(*args, **kwargs)

    def start(_, args):
        assert not reads
        submitted.update(args)
        return _pending_import(args).payload

    def poll(_, job_id):
        assert opened.wait(3), "source scan must begin before Unity completes"
        assert not target.exists()
        polled.set()
        if outcome == "poll_failure":
            raise RuntimeError("lost terminal")
        return _completed_import(submitted, job_id).payload

    def refresh(*_):
        assert get_ident() == owner
        target.write_bytes(data)
        target.with_suffix(".txt.meta").write_bytes(meta)
        if outcome == "changed":
            with package.open("ab") as stream:
                stream.write(b"changed")
        return {"ok": True}

    monkeypatch.setattr(tarfile, "open", observe)
    service = _approved(poll_seconds=0, verify_imported_asset_content=(
        composition.PREPARED_OUTFIT_IMPORT_APPROVED_WRITE._ports.verify_imported_asset_content))
    service._ports = replace(service._ports, load_settings=lambda _: SimpleNamespace(unity_mcp_timeout_seconds=30),
                             start_import=start, poll_import=poll, refresh_assets=refresh)
    with dispatch_clock() as clock:
        result = service.execute(prepared)
    assert len(reads) == 1 and reads[0] != owner
    begin, end = clock.intervals["importSourceRead"][0]
    wait, = clock.job_waits
    assert max(begin, wait["startMs"]) < min(end, wait["endMs"])
    if outcome in {"complete", "nested"}:
        assert result["ok"] and result["contentReadback"]["packageBytesMatch"]
        assert clock.intervals["importDiskReadback"][0][0] >= clock.intervals["importRefresh"][0][1]
        assert package.is_file()
        if outcome == "nested":
            assert not Path(submitted["unityPackagePath"]).exists()
    else:
        assert not result["ok"] and result["checkpointRecoveryRequired"]
        if outcome == "poll_failure":
            assert not target.exists() and result["commitState"] == "unknown"
            assert "lost terminal" in result["error"]
        else:
            assert result["failureLayer"] == "unitypackage_content_readback"


def test_stopped_wait_releases_reader_before_its_temporary_source(tmp_path, monkeypatch):
    from contextlib import ExitStack
    from backend.unity.import_readback import finish_source_read, start_source_read
    from outfit_package_inspector import UnityPackageSourceReader
    from unity_mcp_core_client import bind_runtime_core_dispatch

    path = tmp_path / "temp.unitypackage"
    path.write_bytes(b"pending")
    started, released = Event(), Event()

    original = UnityPackageSourceReader.read

    def wait_for_stop(reader, size=-1):
        started.set()
        try:
            for _ in range(300):
                if reader._cancelled():
                    return original(reader, size)
                released.wait(0.01)
            pytest.fail("The active source reader was never stopped")
        finally:
            released.set()

    monkeypatch.setattr(UnityPackageSourceReader, "read", wait_for_stop)
    with bind_runtime_core_dispatch(lambda **_: False), ExitStack() as scope:
        future = start_source_read(scope, str(path), ["Assets/Target.txt"], "a" * 64)
        assert started.wait(3)
        with pytest.raises(RuntimeError, match="Stopped"):
            finish_source_read(future)
    assert released.is_set() and future.done()
    assert "cancelled" in str(future.exception())
    assert path.read_bytes() == b"pending"
