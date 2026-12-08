from __future__ import annotations


import json
from pathlib import Path

from fastapi.testclient import TestClient

from backend.workspace import selection as workspace_selection
from backend.common import values as backend_values
from backend.host import composition, settings


def make_unity_project(root: Path) -> Path:
    (root / "Assets").mkdir(parents=True)
    (root / "Packages").mkdir()
    (root / "ProjectSettings").mkdir()
    (root / "ProjectSettings" / "ProjectVersion.txt").write_text(
        "m_EditorVersion: 2022.3.22f1\n",
        encoding="utf-8",
    )
    return root


def test_app_state_selection_persists_and_loads_on_restart(tmp_path: Path, monkeypatch) -> None:
    project = make_unity_project(tmp_path / "UnityProject")
    selection_path = tmp_path / "user-data" / "config" / "selected-project.json"
    monkeypatch.setattr(workspace_selection.PROJECT_SNAPSHOT_SELECTION, "selection_path", selection_path)
    original_project = workspace_selection.DASHBOARD_STATE.selected_project_path
    original_instance = workspace_selection.DASHBOARD_STATE.unity_instance
    expected = backend_values.normalize_path_string(str(project.resolve()))
    try:
        with TestClient(composition.app) as client:
            response = client.post("/api/state", json={"projectPath": str(project)})

        assert response.status_code == 200, response.text
        assert response.json()["selectedProjectPath"] == expected
        persisted = json.loads(selection_path.read_text(encoding="utf-8"))
        assert persisted["schema"] == composition.PROJECT_SELECTION_SCHEMA
        assert persisted["selectedProjectPath"] == expected
        assert isinstance(persisted.get("updatedAt"), str)
        assert persisted["updatedAt"].strip()

        workspace_selection.DASHBOARD_STATE.selected_project_path = ""
        workspace_selection.DASHBOARD_STATE.unity_instance = ""
        restarted = settings.initial_workspace_selection(composition.PROVIDER_CONFIGURATION)
        assert restarted.selected_project_path == expected
        assert restarted.unity_instance == project.name
    finally:
        workspace_selection.DASHBOARD_STATE.selected_project_path = original_project
        workspace_selection.DASHBOARD_STATE.unity_instance = original_instance


def test_empty_selection_is_explicitly_persisted_without_guessing(tmp_path: Path, monkeypatch) -> None:
    selection_path = tmp_path / "user-data" / "config" / "selected-project.json"
    monkeypatch.setattr(workspace_selection.PROJECT_SNAPSHOT_SELECTION, "selection_path", selection_path)
    original_project = workspace_selection.DASHBOARD_STATE.selected_project_path
    original_instance = workspace_selection.DASHBOARD_STATE.unity_instance
    try:
        with TestClient(composition.app) as client:
            response = client.post("/api/state", json={"projectPath": ""})

        assert response.status_code == 200, response.text
        assert response.json()["selectedProjectPath"] == ""
        assert workspace_selection.PROJECT_SNAPSHOT_SELECTION.load_persisted_selected_project_path() == ""
        assert json.loads(selection_path.read_text(encoding="utf-8"))["selectedProjectPath"] == ""
    finally:
        workspace_selection.DASHBOARD_STATE.selected_project_path = original_project
        workspace_selection.DASHBOARD_STATE.unity_instance = original_instance


def test_missing_persisted_project_fails_closed_to_empty(tmp_path: Path, monkeypatch) -> None:
    project = make_unity_project(tmp_path / "UnityProject")
    selection_path = tmp_path / "user-data" / "config" / "selected-project.json"
    monkeypatch.setattr(workspace_selection.PROJECT_SNAPSHOT_SELECTION, "selection_path", selection_path)
    workspace_selection.PROJECT_SNAPSHOT_SELECTION.persist_selected_project_path(project)
    (project / "ProjectSettings" / "ProjectVersion.txt").unlink()

    assert workspace_selection.PROJECT_SNAPSHOT_SELECTION.load_persisted_selected_project_path() == ""


def test_invalid_selection_does_not_replace_current_or_persisted_state(tmp_path: Path, monkeypatch) -> None:
    project = make_unity_project(tmp_path / "UnityProject")
    selection_path = tmp_path / "user-data" / "config" / "selected-project.json"
    monkeypatch.setattr(workspace_selection.PROJECT_SNAPSHOT_SELECTION, "selection_path", selection_path)
    original_project = workspace_selection.DASHBOARD_STATE.selected_project_path
    original_instance = workspace_selection.DASHBOARD_STATE.unity_instance
    expected = workspace_selection.PROJECT_SNAPSHOT_SELECTION.persist_selected_project_path(project)
    workspace_selection.DASHBOARD_STATE.selected_project_path = expected
    workspace_selection.DASHBOARD_STATE.unity_instance = project.name
    try:
        with TestClient(composition.app) as client:
            response = client.post("/api/state", json={"projectPath": str(tmp_path / "missing")})

        assert response.status_code == 400
        assert workspace_selection.DASHBOARD_STATE.selected_project_path == expected
        assert workspace_selection.PROJECT_SNAPSHOT_SELECTION.load_persisted_selected_project_path() == expected
    finally:
        workspace_selection.DASHBOARD_STATE.selected_project_path = original_project
        workspace_selection.DASHBOARD_STATE.unity_instance = original_instance
