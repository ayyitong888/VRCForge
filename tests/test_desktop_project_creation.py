import hashlib
import hmac
import json
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.workspace import connection as workspace_connection
from backend.workspace import processes as workspace_processes
from backend.workspace import projects as workspace_projects
from backend.workspace import selection as workspace_selection
from backend.unity import core_install
from backend.host import composition as server
import project_manager_registration as managers
from project_lifecycle_service import ProjectLifecycleError, ProjectLifecycleService
from backend.workspace.snapshot_selection_service import ProjectSnapshotSelectionService


def _avatar_template(root: Path) -> Path:
    template = root / "Avatar"
    (template / "Assets").mkdir(parents=True)
    (template / "Packages").mkdir()
    (template / "Packages" / "manifest.json").write_text("{}")
    (template / "ProjectSettings").mkdir()
    (template / "ProjectSettings" / "ProjectVersion.txt").write_text("m_EditorVersion: 2022.3.22f1\n")
    return template


@pytest.fixture
def project_selection(tmp_path, monkeypatch):
    service = ProjectSnapshotSelectionService(
        workspace_selection.PROJECT_SNAPSHOT_SELECTION._ports,
        cache_path=tmp_path / "project-cache.json",
        selection_path=tmp_path / "selected-project.json",
        selection_schema=workspace_selection.PROJECT_SNAPSHOT_SELECTION.selection_schema,
    )
    monkeypatch.setattr(workspace_selection, "DASHBOARD_STATE", workspace_selection.DashboardState(settings_path=workspace_selection.DASHBOARD_STATE.settings_path))
    monkeypatch.setattr(workspace_selection, "PROJECT_SNAPSHOT_SELECTION", service)
    monkeypatch.setattr(ProjectSnapshotSelectionService, "schedule_project_snapshot_refresh", lambda *_args, **_kwargs: None)
    return service


def test_desktop_creates_once_and_can_retry_manager_registration(tmp_path, monkeypatch, project_selection):
    template = _avatar_template(tmp_path / "templates")
    packages = ("com.example.avatars", "com.example.base")
    (template / "Packages/vpm-manifest.json").write_text(json.dumps({
        "dependencies": {name: {"version": "~3.10.x"} for name in packages},
    }))
    updates = []

    def capture_progress(kind, row):
        if kind == "packageProgress":
            updates.append((kind, row))

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(server.EVENT_BUS, "broadcast_from_sync", capture_progress)
    monkeypatch.setattr(managers, "_vrc_get_executable", lambda _: tmp_path / "vrc-get.exe")

    def resolve(argv, **kwargs):
        from bounded_process import BoundedProcessResult

        project = Path(argv[-1])
        assert not (tmp_path / "Avatar demo").exists()
        assert updates and updates[-1][1]["phase"] == "resolving"
        emit = kwargs["on_line"]
        assert "package_installer=debug" in kwargs["env"]["RUST_LOG"]
        prefix = "[2026-01-01T00:00:00Z DEBUG vrc_get_vpm::environment::package_installer] "
        urls = {name: f"https://example.test/{name}-3.10.7.zip?secret=hidden" for name in packages}
        for package in packages:
            cache = tmp_path / "VRChatCreatorCompanion/Repos" / package
            cache.mkdir(parents=True)
            (cache / f"vrc-get-{package}-3.10.7.zip").write_bytes(b"abc")
            emit("stderr", prefix + "Download started for " + urls[package])
        kwargs["on_tick"]()
        assert updates[-1][1]["phase"] == "downloading"
        assert updates[-1][1]["downloadedBytes"] == 6
        assert updates[-1][1]["packages"] == [f"{name}@3.10.7" for name in packages]
        for package in packages:
            emit("stderr", prefix + "finished downloading " + urls[package])
            emit("stderr", prefix + f"Extracting zip file for {package}@3.10.7")
            path = project / "Packages" / package
            path.mkdir()
            (path / "package.json").write_text("{}")
            emit("stderr", prefix + f"Extracted zip file for {package}@3.10.7")
            if package == packages[0]:
                assert updates[-1][1]["completed"] == 1
                assert updates[-1][1]["packages"] == [f"{packages[1]}@3.10.7"]
        return BoundedProcessResult(0, "", "", False, False)

    monkeypatch.setattr(managers, "run_bounded_process", resolve)
    prefs = tmp_path / "prefs.json"
    monkeypatch.setattr(workspace_projects, "PROJECT_LIFECYCLES", ProjectLifecycleService(
        prefs_path=prefs, receipts_dir=tmp_path / "receipts", template_roots=[template.parent],
    ))
    monkeypatch.setattr(workspace_projects, "refresh_projects_after_lifecycle", lambda result: result)
    monkeypatch.setattr(server.APP_AUTH, "session_token", "desktop-project-test")
    registered = []

    async def no_log(*args, **kwargs):
        pass

    def register_managers(project: Path, _locate_managers):
        assert (project / "ProjectSettings" / "ProjectVersion.txt").is_file()
        assert project.name in prefs.read_text()
        registered.append(project)
        return [{"catalog": "alcom", "status": "registered" if len(registered) == 2 else "manual_required"}]

    monkeypatch.setattr(server.DASHBOARD_LOGS, "emit_log_async", no_log)
    monkeypatch.setattr(workspace_projects, "register_desktop_project_managers", register_managers)
    client = TestClient(server.app, client=("127.0.0.1", 50000))
    auth = {"Authorization": "Bearer desktop-project-test"}

    def desktop_headers(method, route):
        proof = hmac.new(
            b"desktop-project-test", f"vrcforge.tauri-ipc-bridge.v1\n{method}\n{route}".encode(), hashlib.sha256,
        ).hexdigest()
        return {**auth, "X-VRCForge-Transport": "tauri-ipc-bridge", "X-VRCForge-Transport-Proof": proof}

    options = "/api/projects/create-options"
    create = "/api/projects/create"
    retry = "/api/projects/register-managers"
    choices = client.get(options, headers=desktop_headers("GET", options)).json()["templates"]
    assert choices[0]["unityVersion"] == "2022.3.22f1"
    assert choices[0]["source"] == "local"
    body = {"requestId": "create-1", "name": "Avatar demo", "parentPath": str(tmp_path), "templatePath": choices[0]["path"]}
    project = tmp_path / "Avatar demo"
    other = _avatar_template(tmp_path / "other").rename(tmp_path / "other" / project.name)
    old_path = project.as_posix().upper()
    old_prefs = {
        "version": 2,
        "customProjects": [{"path": str(other), "projectType": "unity"}, {"path": old_path, "projectType": "unity"}],
        "hiddenPaths": [old_path, str(other)],
    }
    prefs.write_text(json.dumps(old_prefs), encoding="utf-8")
    project_selection.selection_path.write_text(json.dumps({
        "schema": project_selection.selection_schema,
        "selectedProjectPath": project.as_posix(),
    }), encoding="utf-8")
    assert project_selection.load_persisted_selected_project_path() == ""
    headers = desktop_headers("POST", create)
    assert client.post(create, headers=auth, json=body).status_code == 403
    assert client.post(create, headers=headers, json={**body, "name": "other/escape"}).status_code == 409
    assert client.post(create, headers=headers, json={**body, "templatePath": str(tmp_path)}).status_code == 409
    response = client.post(create, headers=headers, json=body)
    assert response.status_code == 200, response.text
    result = response.json()
    assert all(kind == "packageProgress" and row["requestId"] == "create-1" and row["scope"] == "create"
               for kind, row in updates)
    assert "secret" not in str(updates)
    assert [row["phase"] for _, row in updates[-2:]] == ["verifying", "done"]
    assert updates[-1][1]["completed"] == updates[-1][1]["total"] == 2
    assert Path(result["projectPath"]) == project
    assert result["catalogs"] == [{"catalog": "alcom", "status": "manual_required"}]
    assert result["registeredInVRCForge"] and result["readbackVerified"]
    assert result["appProjectSelection"] == {"status": "confirmed", "projectPath": project.as_posix()}
    assert project_selection.load_persisted_selected_project_path() == project.as_posix()
    assert workspace_selection.DASHBOARD_STATE.selected_project_path == project.as_posix()
    saved = json.loads(prefs.read_text(encoding="utf-8"))
    assert saved == {**old_prefs, "customProjects": [old_prefs["customProjects"][0], {"path": str(project), "projectType": "unity"}], "hiddenPaths": [str(other)]}
    marker_path = project / ".vrcforge" / "project-creation.json"
    marker = marker_path.read_bytes()
    conflict = client.post(create, headers=headers, json=body)
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "project_path_exists"
    assert marker_path.read_bytes() == marker
    assert json.loads(prefs.read_text(encoding="utf-8")) == saved
    retry_headers = desktop_headers("POST", retry)
    assert client.post(retry, headers=retry_headers, json={"projectPath": str(tmp_path)}).status_code == 409
    retry_result = client.post(retry, headers=retry_headers, json={"projectPath": str(project)}).json()
    assert retry_result["catalogs"] == [{"catalog": "alcom", "status": "registered"}]
    assert registered == [project, project]


@pytest.mark.parametrize("read_tool", ["vrcforge_core_upgrade_status", "vrcforge_unity_status"])
def test_agent_launch_and_scoped_core_read_select_only_the_verified_editor(
    tmp_path, monkeypatch, project_selection, read_tool,
):
    target = _avatar_template(tmp_path / "target").as_posix()
    other = _avatar_template(tmp_path / "other").as_posix()
    pid = 3705
    observed = {"pid": pid, "connected": True}
    synced_states = []
    monkeypatch.setattr(server.EVENT_BUS, "broadcast_from_sync", lambda event, state: synced_states.append((event, state)))
    monkeypatch.setattr(workspace_processes, "open_unity_project_sync", lambda args: {
        "ok": True, "projectPath": args["projectPath"], "status": "launched", "processId": pid,
    })
    monkeypatch.setattr(core_install, "core_upgrade_status_sync", lambda args: {
        "projectPath": args["projectPath"], "ready": observed["connected"],
        "handshakeVerified": observed["connected"], "runtimeCoreInfo": {"processId": observed["pid"]},
    })
    monkeypatch.setattr(workspace_connection, "load_dashboard_settings", lambda request, *, api_config: request)
    monkeypatch.setattr(type(server.UNITY_STATUS), "build_unity_status_snapshot", lambda self, request: {
        "projectPath": request.project_path or target, "connected": observed["connected"],
        "selectedInstanceMatched": observed["connected"], "activeInstance": {"processId": observed["pid"]},
    })
    open_editor = server.AGENT_GATEWAY._write_handlers["vrcforge_open_unity_project"].handler
    read_scoped = server.AGENT_GATEWAY._tools[read_tool].handler

    assert "appProjectSelection" not in read_scoped({"projectPath": target})
    assert open_editor({"projectPath": target})["status"] == "launched"
    if read_tool == "vrcforge_unity_status":
        assert "appProjectSelection" not in read_scoped({})
    assert "appProjectSelection" not in read_scoped({"projectPath": other})
    observed["connected"] = False
    assert "appProjectSelection" not in read_scoped({"projectPath": target})
    observed.update(connected=True, pid=pid + 1)
    assert "appProjectSelection" not in read_scoped({"projectPath": target})
    assert project_selection.load_persisted_selected_project_path() == ""
    assert workspace_selection.DASHBOARD_STATE.selected_project_path == ""

    observed["pid"] = pid
    assert read_scoped({"projectPath": target})["appProjectSelection"] == {"status": "confirmed", "projectPath": target}
    assert project_selection.load_persisted_selected_project_path() == target
    assert workspace_selection.DASHBOARD_STATE.selected_project_path == target
    assert [(event, state["selectedProjectPath"]) for event, state in synced_states] == [("state", target)]

    open_editor({"projectPath": target})
    workspace_selection.select_project_lifecycle_sync({"projectPath": other})
    assert "appProjectSelection" not in read_scoped({"projectPath": target})
    assert project_selection.load_persisted_selected_project_path() == other
    assert workspace_selection.DASHBOARD_STATE.selected_project_path == other

    open_editor({"projectPath": target})
    with monkeypatch.context() as denied:
        def fail_write(*_args):
            raise OSError("Simulated selection write failure")

        denied.setattr(ProjectSnapshotSelectionService, "persist_selected_project_path", fail_write)
        failure = read_scoped({"projectPath": target})
        assert failure.get("ready", failure.get("connected")) is True
        assert failure["appProjectSelection"] == {"status": "failed", "code": "project_selection_sync_failed"}
        assert project_selection.load_persisted_selected_project_path() == other
        assert workspace_selection.DASHBOARD_STATE.selected_project_path == other
    assert read_scoped({"projectPath": target})["appProjectSelection"]["status"] == "confirmed"


def test_desktop_template_options_only_folds_identical_trees(tmp_path):
    bundled = _avatar_template(tmp_path / "z" / "Programs" / "VRChat Creator Companion" / "Templates")
    (bundled / "Assets" / "example.txt").write_bytes(b"first")
    duplicate = tmp_path / "a" / "VRChatCreatorCompanion" / "VRCTemplates" / "avatar"
    alcom = tmp_path / "ALCOM" / "Templates" / "Avatar"
    local = tmp_path / "templates" / "Avatar"
    for copy in (duplicate, alcom, local):
        shutil.copytree(bundled, copy)
    (alcom / "Assets" / "example.txt").write_bytes(b"other")
    (local / "Assets" / "Empty").mkdir()
    service = ProjectLifecycleService(
        prefs_path=tmp_path / "prefs.json", receipts_dir=tmp_path / "receipts",
        template_roots=[duplicate.parent, local.parent, alcom.parent, bundled.parent],
    )

    choices = service.desktop_template_options(workspace_projects.parse_editor_version)
    assert [(choice["path"], choice["source"]) for choice in choices] == [
        (str(bundled), "vccBundled"), (str(alcom), "alcom"), (str(local), "local"),
    ]
    assert len(service.status()["templates"]) == 4


def test_vpm_restore_failure_does_not_publish_an_incomplete_project(tmp_path, monkeypatch):
    template = _avatar_template(tmp_path)
    (template / "Packages" / "vpm-manifest.json").write_text('{"dependencies":{"com.vrchat.avatars":{"version":"3.10.6"}}}')
    service = ProjectLifecycleService(prefs_path=tmp_path / "prefs.json", receipts_dir=tmp_path / "receipts", template_roots=[template])
    monkeypatch.setattr(managers, "_vrc_get_executable", lambda entries: None)
    monkeypatch.setattr(managers, "_vpm_executable", lambda: None)

    with pytest.raises(ProjectLifecycleError, match="restore this template"):
        service.create_installed_project(
            "New Avatar", str(tmp_path), str(template),
            resolve_packages=lambda path: managers.resolve_template_packages(path, []),
        )
    assert list(tmp_path.iterdir()) == [template]
