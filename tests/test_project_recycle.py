from backend.workspace import readiness as workspace_readiness
import hashlib
import hmac
import io
import json
import os
import threading
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from backend.application import projects as project_application
from backend.sessions import attachments, project_index, transcripts as chat_transcripts
from backend.workspace import projects as workspace_projects
from backend.workspace import selection as workspace_selection
from backend.host import composition as server
from backend.workspace import processes as workspace_processes
import project_recycle
from project_catalog_registration_service import ProjectCatalogRegistrationService
from project_recycle import ProjectRemoval, validate_project


def unity_project(path):
    (path / "Assets").mkdir(parents=True)
    (path / "Packages").mkdir()
    (path / "Packages" / "manifest.json").write_text("{}")
    (path / "ProjectSettings").mkdir()
    (path / "ProjectSettings" / "ProjectVersion.txt").write_text("m_EditorVersion: 2022.3.22f1")
    return path


def test_recycle_target_requires_real_unity_folder_and_rejects_protected_ancestor(tmp_path):
    project = unity_project(tmp_path / "project")
    assert validate_project(str(project), ()) == project.resolve()
    with pytest.raises(ValueError, match="parent"):
        validate_project(str(project), (project / "program",))
    with pytest.raises(ValueError, match="complete Unity project"):
        validate_project(str(tmp_path), ())


@pytest.mark.skipif(os.name != "nt", reason="Windows project action")
def test_recycle_reads_real_running_ledger_after_memory_review_source_commit(
    tmp_path, monkeypatch,
):
    project = tmp_path / "project"
    project.mkdir()
    gateway = server.AGENT_GATEWAY
    monkeypatch.setattr(gateway.audit, "path", tmp_path / "audit" / "approvals.jsonl")
    gateway.runtime_runs.append({
        "event": "runtime_turn_started", "status": "running", "sessionId": "recycle-session",
        "turnId": "recycle-turn", "clientTurnId": "recycle-client-turn", "projectRoot": str(project),
    })
    monkeypatch.setattr(workspace_selection, "PROJECT_SNAPSHOT_SELECTION", SimpleNamespace(
        project_snapshot_payload=lambda **_: {"projects": [{"path": str(project), "projectType": "unity"}]},
    ))
    attempted = threading.Event()
    observed = []
    chat = chat_transcripts.CHAT_TRANSCRIPTS_LOCK
    list_runs = gateway.runtime_runs.list_runs

    class RecycleChatLock:
        def __enter__(self):
            if not chat.acquire(blocking=False):
                attempted.set()
                assert chat.acquire(timeout=3)

        def __exit__(self, *_exc):
            chat.release()

    def read_runs(_ledger, **kwargs):
        assert chat._is_owned()
        result = list_runs(**kwargs)
        observed.extend(row["status"] for row in result["runs"])
        return result

    def recycle():
        with pytest.raises(ValueError, match="Stop the active Agent run"):
            project_application.recycle_unity_project_sync(str(project), runs=gateway.runtime_runs, unregister_only=True)
        observed.append("rejected")

    monkeypatch.setattr(chat_transcripts, "CHAT_TRANSCRIPTS_LOCK", RecycleChatLock())
    monkeypatch.setattr(type(gateway.runtime_runs), "list_runs", read_runs)
    with server.MEMORY_REVIEW.source_commit():
        worker = threading.Thread(target=recycle, daemon=True)
        worker.start()
        assert attempted.wait(3)
        assert not observed
    worker.join(5)
    assert not worker.is_alive()
    assert observed == ["running", "rejected"] and project.is_dir()


@pytest.mark.skipif(os.name != "nt", reason="Windows project action")
def test_recycle_route_requires_confirmation_and_only_removes_selected_project(tmp_path, monkeypatch):
    project = unity_project(tmp_path / "project")
    other = unity_project(tmp_path / "other")
    path = project.as_posix()
    other_path = other.as_posix()
    index, prefs, selection, hub = (tmp_path / name for name in ("chat-projects.json", "custom-projects.json", "selection.json", "hub.json"))
    hub.write_text(json.dumps({"schema_version": "v1", "data": {path: {}, other_path: {}}}))
    index.write_text(json.dumps({"version": 1, "projectPaths": [path, other_path]}))
    prefs.write_text(json.dumps({"version": 2, "customProjects": [{"path": p, "projectType": "unity"} for p in (path, other_path)], "hiddenPaths": []}))
    selection.write_text(json.dumps({"selectedProjectPath": path}))
    monkeypatch.setattr(project_index, "state_root", lambda: tmp_path)
    monkeypatch.setattr(workspace_selection, "DASHBOARD_STATE", SimpleNamespace(
        selected_project_path=path, unity_instance="test", pending_agent_project_selection=(path.casefold(), 42),
    ))
    monkeypatch.setattr(workspace_selection, "PROJECT_SNAPSHOT_SELECTION", SimpleNamespace(
        project_snapshot_payload=lambda **kw: {"projects": [{"path": path, "projectType": "unity"}]},
        schedule_project_snapshot_refresh=lambda **kw: None, selection_path=selection,
    ))
    monkeypatch.setattr(workspace_processes, "_enumerate_windows_process_names", lambda **kw: [])
    monkeypatch.setattr(workspace_processes, "list_running_unity_processes", lambda **kw: [])
    monkeypatch.setattr(type(server.AGENT_GATEWAY.runtime_runs), "list_runs", lambda self, **kw: {"runs": []})
    monkeypatch.setattr(workspace_projects, "PROJECT_CATALOG_REGISTRATIONS", ProjectCatalogRegistrationService(
        receipts_dir=tmp_path / "receipts", catalog_paths={"unityHub": [hub]},
    ))
    monkeypatch.setattr(server.APP_AUTH, "session_token", "recycle-test-token")
    async def no_log(*args, **kwargs):
        pass
    monkeypatch.setattr(server.DASHBOARD_LOGS, "emit_log_async", no_log)
    auth = {"Authorization": "Bearer recycle-test-token"}
    client = TestClient(server.app, client=("127.0.0.1", 50000))
    url = "/api/projects/recycle"
    proof = hmac.new(b"recycle-test-token", f"vrcforge.tauri-ipc-bridge.v1\nPOST\n{url}".encode(), hashlib.sha256).hexdigest()
    headers = {**auth, "X-VRCForge-Transport": "tauri-ipc-bridge", "X-VRCForge-Transport-Proof": proof}
    body = {"path": path, "confirmation": "DeLeTe"}
    assert url not in server.app.openapi()["paths"]
    assert client.post(url, headers=auth, json=body).status_code == 403
    assert client.post(url, headers={**headers, "X-VRCForge-Transport-Proof": "0" * 64}, json=body).status_code == 403
    for invalid in ("delete", "DELETE", "Delete", "DeLeTe "):
        assert client.post(url, headers=headers, json={"path": path, "confirmation": invalid}).status_code == 422
    assert client.post(url, json={"path": path, "confirmation": "DeLeTe"}).status_code == 401
    assert client.post(url, headers=headers, json={**body, "unregisterOnly": True}).status_code == 409
    assert project.exists()

    def blocked(_path: Path):
        raise OSError("Windows refused the recycle operation")
    monkeypatch.setattr(project_application, "remove_project_folder", blocked)
    originals = {file: file.read_bytes() for file in (index, prefs, selection, hub)}
    assert client.post(url, headers=headers, json={"path": path, "confirmation": "DeLeTe"}).status_code == 409
    assert project.exists() and all(file.read_bytes() == content for file, content in originals.items())

    recovery = tmp_path / "recycled"
    def remove(p):
        p.rename(recovery)
        return ProjectRemoval("recycle")
    monkeypatch.setattr(project_application, "remove_project_folder", remove)
    response = client.post(url, headers=headers, json={"path": path, "confirmation": "DeLeTe"})
    assert response.status_code == 200, response.text
    assert response.json()["deletionMode"] == "recycle"
    assert not project.exists() and recovery.exists() and other.exists()
    assert json.loads(index.read_bytes())["projectPaths"] == [other_path]
    assert [row["path"] for row in json.loads(prefs.read_bytes())["customProjects"]] == [other_path]
    assert json.loads(selection.read_bytes())["selectedProjectPath"] == ""
    assert workspace_selection.DASHBOARD_STATE.pending_agent_project_selection is None
    assert list(json.loads(hub.read_bytes())["data"]) == [other_path]


@pytest.mark.skipif(os.name != "nt", reason="Windows project action")
@pytest.mark.parametrize("registration", ["index", "prefs", "selection", "transcripts"])
def test_unregister_registered_project_after_directory_loss(tmp_path, monkeypatch, registration):
    import chat_transcript_archive as archive
    from backend.host.gateway import AgentGateway
    from chat_attachment_vault import ChatAttachmentVault

    project = tmp_path / "removed-project"
    path = project.as_posix()
    survivor = tmp_path / "surviving-project"
    survivor_path = survivor.as_posix()
    index, prefs, selection, transcripts, hub = (
        tmp_path / name for name in ("chat-projects.json", "custom-projects.json", "selection.json", "chat-transcripts.json", "hub.json")
    )
    residual = registration == "transcripts"
    hub.write_text(json.dumps({"schema_version": "v1", "data": {survivor_path: {}, **({path: {}} if residual else {})}}))
    if registration == "index":
        index.write_text(json.dumps({"version": 1, "projectPaths": [path]}))
    elif registration == "prefs":
        prefs.write_text(json.dumps({"version": 2, "customProjects": [{"path": path, "projectType": "unity"}]}))
    elif registration == "selection":
        selection.write_text(json.dumps({"schema": workspace_selection.PROJECT_SNAPSHOT_SELECTION.selection_schema, "selectedProjectPath": path}))
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit", load_mcp_resources=False)
    vault = ChatAttachmentVault(tmp_path / "vault")
    if residual:
        project.mkdir()
        (project / "keep.txt").write_bytes(b"user data")
        version = project / "ProjectSettings" / "ProjectVersion.txt"
        version.parent.mkdir()
        version.write_text("m_EditorVersion: 2022.3.22f1")
        history = gateway.runtime_sessions._ports.native_history_store
        for session_id in ("removed", "shared", "retained"):
            history.save(session_id, {"binding": "fixture", "messages": []}, {})
        payload = io.BytesIO()
        with zipfile.ZipFile(payload, "w") as zip_file:
            zip_file.writestr("fixture.txt", "retained until its chat is deleted")
        attachment = vault.ingest(data=payload.getvalue(), name="test.zip", declared_type="application/zip", chat_id="removed-chat")
        digest = attachment["payloadHash"]
        vault.retain_chat("removed-chat", {digest})
        attachment_path = vault.root / "files" / f"{digest}.zip"
        assert attachment_path.is_file()
        residual_chat = {"id": "retained-chat", "projectPath": path, "sessionId": "retained",
                         "items": [{"id": "ask", "type": "user", "text": "retained by the project file"}]}
        residual_store = project / ".vrcforge" / "chat-transcripts.json"
        residual_store.parent.mkdir()
        residual_store.write_text(json.dumps({"version": 1, "chats": [residual_chat]}))
        remaining_files = {file: file.read_bytes() for file in (project / "keep.txt", residual_store, version)}
        records = [
            {"id": "removed-chat", "projectPath": path, "sessionId": "removed", "items": [
                {"id": "ask", "type": "user", "text": "open attachment",
                 "attachments": [{**attachment, "id": "file", "payloadKind": "vault_file"}]},
                {"id": "reply", "type": "agent", "response": {"steps": [{"result": "detail " * 12000}]}},
            ]},
            {"id": "shared-chat", "projectPath": path, "sessionId": "shared", "items": [{"id": "ask", "type": "user", "text": "shared"}]},
            {"id": "survivor", "sessionId": "shared", "items": [{"id": "ask", "type": "user", "text": "keep"}]},
            residual_chat,
        ]
        packed, pending = archive.encode_chats(records)
        assert pending
        transcripts.write_text(json.dumps({"version": 2, "chats": packed}))
        for digest, entry in pending.items():
            blob = archive.blob_path(transcripts, digest)
            blob.parent.mkdir(parents=True, exist_ok=True)
            blob.write_bytes(entry["data"])

    monkeypatch.setattr(server, "AGENT_GATEWAY", gateway)
    monkeypatch.setattr(project_index, "state_root", lambda: tmp_path)
    monkeypatch.setattr(project_index, "CHAT_REQUESTED_PROJECT_PATHS", {})
    monkeypatch.setattr(workspace_selection, "DASHBOARD_STATE", SimpleNamespace(
        selected_project_path="", unity_instance="", pending_agent_project_selection=(survivor_path.casefold(), 42),
    ))
    monkeypatch.setattr(workspace_readiness, "CURRENT_UNITY_STATUS", {})
    monkeypatch.setattr(workspace_processes, "discover_running_unity_projects", lambda: [])
    monkeypatch.setattr(workspace_selection, "PROJECT_SNAPSHOT_SELECTION", SimpleNamespace(
        project_snapshot_payload=lambda **kw: {"projects": []},
        schedule_project_snapshot_refresh=lambda **kw: None, selection_path=selection,
        selection_schema=workspace_selection.PROJECT_SNAPSHOT_SELECTION.selection_schema,
    ))
    monkeypatch.setattr(workspace_projects, "PROJECT_CATALOG_REGISTRATIONS", ProjectCatalogRegistrationService(
        receipts_dir=tmp_path / "receipts", catalog_paths={"unityHub": [hub]},
    ))
    manager_processes = ["alcom.exe", "Unity Hub.exe"]
    monkeypatch.setattr(workspace_processes, "_enumerate_windows_process_names", lambda **kw: [{"name": name} for name in manager_processes])
    monkeypatch.setattr(workspace_processes, "list_running_unity_processes", lambda **kw: pytest.fail("Must not check Unity for unregister-only"))
    monkeypatch.setattr(project_application, "remove_project_folder", lambda *_: pytest.fail("Must preserve the project path"))
    monkeypatch.setattr(attachments, "chat_attachment_vault_store", lambda: vault)
    monkeypatch.setattr(server.APP_AUTH, "session_token", "recycle-test-token")
    async def no_log(*args, **kwargs):
        pass
    monkeypatch.setattr(server.DASHBOARD_LOGS, "emit_log_async", no_log)
    url = "/api/projects/recycle"
    proof = hmac.new(b"recycle-test-token", f"vrcforge.tauri-ipc-bridge.v1\nPOST\n{url}".encode(), hashlib.sha256).hexdigest()
    headers = {"Authorization": "Bearer recycle-test-token", "X-VRCForge-Transport": "tauri-ipc-bridge", "X-VRCForge-Transport-Proof": proof}
    client = TestClient(server.app, client=("127.0.0.1", 50000))
    body = {"path": path, "confirmation": "DeLeTe", "unregisterOnly": True}
    scan = {"sources": {source: {"projects": []} for source in ("vcc", "alcom", "unityHub")}}

    def discover():
        return workspace_projects.discover_projects(
            [tmp_path], include_external=True, catalogue_scan=scan, registered_paths=project_application.registered_project_paths(),
            running_projects=workspace_processes.discover_running_unity_projects(), unity_status=workspace_readiness.CURRENT_UNITY_STATUS,
        )

    before = discover()
    if residual:
        assert client.post(url, headers=headers, json=body).status_code == 409
        manager_processes.remove("Unity Hub.exe")
    response = client.post(url, headers=headers, json=body)
    assert response.status_code == 200, response.text
    assert response.json()["deletionMode"] == "unregistered"
    assert workspace_selection.DASHBOARD_STATE.pending_agent_project_selection == (survivor_path.casefold(), 42)
    assert response.json()["catalogs"] == (["unityHub"] if residual else [])
    assert [entry["directoryState"] for entry in before if entry["path"] == path] == ["incomplete" if residual else "missing"]
    assert all(entry["path"] != path for entry in discover())
    assert list(json.loads(hub.read_bytes())["data"]) == [survivor_path]
    if residual:
        assert response.json()["cleanupWarning"]
        assert {file: file.read_bytes() for file in project.rglob("*") if file.is_file()} == remaining_files
        assert [chat["id"] for chat in json.loads(transcripts.read_bytes())["chats"]] == ["survivor"]
        assert all(not archive.blob_path(transcripts, digest).exists() for digest in pending)
        assert not attachment_path.exists()
        assert history.load("removed") is None
        assert history.load("shared") is not None
        assert history.load("retained") is not None
    else:
        assert not project.exists()


def test_permanent_fallback_only_when_recycle_explicitly_unavailable(tmp_path, monkeypatch):
    project = unity_project(tmp_path / "project")
    other = unity_project(tmp_path / "other")

    def denied(_):
        raise PermissionError("sharing violation")

    def cannot_recycle(_):
        raise project_recycle._RecycleUnavailable("bin size limit")

    monkeypatch.setattr(project_recycle, "_recycle_project_folder", denied)
    with pytest.raises(PermissionError):
        project_recycle.remove_project_folder(project)
    assert project.exists()

    monkeypatch.setattr(project_recycle, "_recycle_project_folder", cannot_recycle)
    assert project_recycle.remove_project_folder(project) == ProjectRemoval("permanent")
    assert list(tmp_path.iterdir()) == [other]


def test_failed_purge_reports_remaining_files_at_staging_path(tmp_path, monkeypatch):
    project = unity_project(tmp_path / "project")

    def cannot_recycle(_):
        raise project_recycle._RecycleUnavailable("bin size limit")

    def fail_purge(path):
        (path / "ProjectSettings" / "ProjectVersion.txt").unlink()
        raise PermissionError("file in use")

    monkeypatch.setattr(project_recycle, "_recycle_project_folder", cannot_recycle)
    monkeypatch.setattr(project_recycle.shutil, "rmtree", fail_purge)
    outcome = project_recycle.remove_project_folder(project)
    [remainder] = tmp_path.iterdir()
    assert not project.exists() and outcome.mode == "permanent"
    assert str(remainder) in outcome.cleanup_warning


def test_physical_recycle_retires_old_recoveries_and_checkpoints_without_blocking_failed_delete(tmp_path, monkeypatch):
    import shutil
    from backend.host.gateway import AgentGateway
    from project_lifecycle_service import ProjectLifecycleService

    project = unity_project(tmp_path / "SameName")
    path = str(project)
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    receipts_dir = tmp_path / "receipts"
    lifecycle = ProjectLifecycleService(
        prefs_path=tmp_path / "prefs.json",
        receipts_dir=receipts_dir,
        template_roots=(tmp_path,),
    )
    gateway.checkpoint_recovery.project_lifecycle_receipts_dir_resolver = lambda: receipts_dir
    gateway.checkpoint_recovery._append_checkpoint({
        "id": "ckpt-pre-delete", "projectRoot": path, "status": "ready",
        "createdAt": "2026-12-01T00:00:00+00:00", "targetTool": "vrcforge_scene_save",
    })
    gateway.checkpoint_recovery._append_apply_recovery_entry({
        "id": "rec-pre-delete", "projectRoot": path, "status": "needs_recovery",
        "resolution": "write_partial_failure", "createdAt": "2026-12-01T00:00:00+00:00",
        "needsUserAttention": True, "targetTool": "vrcforge_scene_save",
    })

    prefs = tmp_path / "custom-projects.json"
    prefs.write_text(json.dumps({"customProjects": [{"path": path, "projectType": "unity"}], "hiddenPaths": []}), encoding="utf-8")
    transcripts = tmp_path / "chat-transcripts.json"
    transcripts.write_text(json.dumps({"chats": []}), encoding="utf-8")
    monkeypatch.setattr(server, "AGENT_GATEWAY", gateway)
    monkeypatch.setattr(workspace_projects, "PROJECT_LIFECYCLES", lifecycle)
    monkeypatch.setattr(project_index, "state_root", lambda: tmp_path)
    monkeypatch.setattr(project_application, "registered_project_paths", lambda: [path])
    monkeypatch.setattr(workspace_selection, "DASHBOARD_STATE", SimpleNamespace(
        selected_project_path=path, unity_instance="test", pending_agent_project_selection=None,
    ))
    monkeypatch.setattr(workspace_selection, "PROJECT_SNAPSHOT_SELECTION", SimpleNamespace(
        selection_path=tmp_path / "missing-selection.json",
        project_snapshot_payload=lambda **_: {"projects": [{"path": path, "projectType": "unity"}]},
        schedule_project_snapshot_refresh=lambda **_: None,
    ))
    monkeypatch.setattr(workspace_projects, "PROJECT_CATALOG_REGISTRATIONS", SimpleNamespace(
        remove_project_from_catalogs=lambda _p, commit, **_: (commit(), [])[1],
    ))
    monkeypatch.setattr(type(gateway.runtime_runs), "list_runs", lambda _self, **_: {"runs": []})
    monkeypatch.setattr(workspace_processes, "_enumerate_windows_process_names", lambda **_: [])
    monkeypatch.setattr(workspace_processes, "list_running_unity_processes", lambda **_: [])

    # Failed delete does not retire existing records.
    monkeypatch.setattr(project_application, "remove_project_folder", lambda _p: (_ for _ in ()).throw(PermissionError("locked")))
    with pytest.raises(PermissionError):
        project_application.recycle_unity_project_sync(path, runs=gateway.runtime_runs)
    assert len(gateway.checkpoint_recovery.list_interrupted_apply_recoveries()["recoveries"]) == 1
    assert len(gateway.checkpoint_recovery.list_checkpoints({"projectRoot": path})["checkpoints"]) == 1

    # Successful physical delete retires old records even if an external folder appears at the same path.
    monkeypatch.setattr(project_application, "remove_project_folder", lambda p: (shutil.rmtree(p), ProjectRemoval("recycle_bin"))[1])
    res, _ = project_application.recycle_unity_project_sync(path, runs=gateway.runtime_runs)
    assert res["ok"] is True
    unity_project(tmp_path / "SameName")
    assert gateway.checkpoint_recovery.list_interrupted_apply_recoveries()["recoveries"] == []
    assert gateway.checkpoint_recovery.list_checkpoints({"projectRoot": path})["checkpoints"] == []
    assert len(gateway.checkpoint_recovery.list_interrupted_apply_recoveries({"includeResolved": True})["recoveries"]) == 1
