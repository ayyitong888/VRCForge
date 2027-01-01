"""Only immutable package data may cross the wait for the approved Unity job."""

import io
import json
import tarfile
import zipfile
from dataclasses import replace
from pathlib import Path
from threading import Event, get_ident
from types import SimpleNamespace

import pytest

from backend.diagnostics.dispatch_timing import dispatch_clock
from approved_unity_execution import current_approved_unity_execution
from tests.test_batch_writes import group
from tests.test_native_batch_approval import setup_group
from tests.test_native_call_batch import batch_result
from tests.test_unity_edit_transaction import transaction_service
from tests.test_native_runtime_gateway import run
from tests.test_prepared_outfit_import_writes import (
    _approved, _completed_import, _pending_import, _prepare, _project, build_outfit_import_plan, composition,
)


@pytest.mark.parametrize("scenario", ["manual", "stop", "failure", "shared", "late", "duplicate", "manual_duplicate"])
def test_imports_keep_their_own_authority_and_checkpoint(group, tmp_path, monkeypatch, scenario):
    project, owner = group["project"], group["owner"]
    requests, events = [], []
    for name in ("first", "second"):
        package = tmp_path / (name + ".unitypackage")
        guid = ("f" if name == "first" else "a") * 32
        with tarfile.open(package, "w:gz") as archive:
            for leaf, data in (("pathname", f"Assets/{name}.cs"), ("asset", name), ("asset.meta", f"guid: {guid}\n")):
                member = tarfile.TarInfo(guid + "/" + leaf)
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data.encode()))
        requests.append({"id": name, "tool": "unity_import_outfit_package",
                         "arguments": {"packagePath": str(package), "projectPath": str(project)}})
        if scenario == "shared":
            requests[-1]["atomicityGroup"] = "combined"
    if scenario.endswith("duplicate"):
        requests[1]["arguments"] = requests[0]["arguments"].copy()
    if scenario == "late":
        requests[0]["arguments"]["waitForResult"] = True

    def prepare(args, _):
        assert "waitForResult" not in args
        path = Path(args["packagePath"])
        events.append(("prepare", path.stem, (project / "Assets/first.cs").exists()))
        return _prepare(tmp_path, build_outfit_import_plan(path, project_path=project), args)

    def invoke(_, name, args, **kwargs):
        current_approved_unity_execution().claim(name, args, project).complete()
        if name == "vrc_refresh_asset_database":
            events.append(("refresh",))
            return composition.backend_values.McpResult(0, "", "", {"ok": True})
        path = Path(args["unityPackagePath"])
        events.append(("dispatch", path.stem))
        if scenario == "failure":
            raise RuntimeError("Lost the response after dispatch")
        if scenario == "late":
            submitted.update(args)
            return _pending_import(args, "e" * 32)
        (project / args["expectedAssetPaths"][0]).write_text(path.stem, encoding="utf8")
        if scenario == "stop":
            gateway.turns.cancellation.request_runtime_cancel({"sessionId": "native-session"})
        return _completed_import(args, ("a" if path.stem == "first" else "b") * 32)

    submitted = {}

    def read(args):
        assert not any(lock.locked() for lock in owner._project_write_locks.values())
        assert args == {"jobId": "e" * 32, "projectPath": str(project)}
        events.append(("read", args["jobId"]))
        return _completed_import(submitted, args["jobId"]).payload

    key = "vrcforge_import_outfit_package"
    registered = composition.AGENT_GATEWAY.approval_transactions.registered_write_handler(key)
    owner._ports.state.write_handlers[key] = replace(
        registered, handler=_approved(timeout_seconds=0).execute, request_preparer=prepare, verification_profile="",
        verification_finalize_handler=None, checkpoint_prepare_handler=lambda *_: {"ok": True},
    )
    monkeypatch.setattr(composition, "invoke_unity_mcp", invoke)
    monkeypatch.setattr(composition, "load_dashboard_settings", lambda _: SimpleNamespace(unity_mcp_timeout_seconds=30))
    mode = "approval" if scenario.startswith("manual") else "roslyn_full_auto"

    def propose(steps):
        steps[:] = requests

    gateway, model = setup_group(group, monkeypatch, mode, propose=propose)
    gateway.register_tool("vrcforge_get_unitypackage_import_status", "Read the submitted job.", "read/debug",
                          read, write=False, polling=True)
    run(gateway, project, message="Import both selected packages in order.", maxAgenticTurns=3)
    if scenario == "shared":
        assert not events and not gateway._approvals
        assert "invalid_group" in str(batch_result(model))
        return
    if scenario.endswith("duplicate"):
        if scenario == "manual_duplicate":
            pending, = [a for a in gateway._approvals.values() if a["status"] == "pending"]
            owner.approve(pending["id"])
            gateway.continuations.resume_runtime_task_after_approval(
                pending, owner.apply_approved({"approval_id": pending["id"]}))
        wire = batch_result(model)
        assert wire["batch"]["committedStepIds"] == ["first"]
        assert wire["batch"]["notExecuted"] == ["second"]
        assert not wire["batch"].get("failedStepIds") and not wire["batch"].get("failureKind")
        assert wire["batch"]["stopped"] == "suppressed"
        assert "first" in str(wire["observations"][-1])
    if scenario == "manual":
        for index in range(2):
            pending, = [a for a in gateway._approvals.values() if a["status"] == "pending"]
            assert sum(e[0] == "dispatch" for e in events) == index
            owner.approve(pending["id"])
            applied = owner.apply_approved({"approval_id": pending["id"]})
            gateway.continuations.resume_runtime_task_after_approval(pending, applied)
        assert len({a["checkpoint"]["id"] for a in gateway._approvals.values()}) == 2
        assert batch_result(model)["batch"]["committedStepIds"] == ["first", "second"]
    expected = [("prepare", "first", False), ("dispatch", "first")]
    if scenario == "late":
        expected.append(("read", "e" * 32))
        receipt = batch_result(model, call_id="group")
        assert receipt["batch"]["notExecuted"] == ["second"]
        assert not any("batch" in json.loads(message["content"]) for message in model.requests[-1]["messages"]
                       if message.get("tool_call_id") == "final")
    elif scenario != "failure":
        expected.append(("refresh",))
    if scenario == "manual":
        expected.extend([("prepare", "second", True), ("dispatch", "second"), ("refresh",)])
    assert events == expected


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
