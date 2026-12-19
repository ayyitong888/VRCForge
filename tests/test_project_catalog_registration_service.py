from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.external_mcp_approval_support import target_effect_verified
from project_catalog_registration_service import (
    ProjectCatalogRegistrationError,
    ProjectCatalogRegistrationService,
)


def _project(root: Path, version: str = "2022.3.22f1") -> Path:
    (root / "Assets").mkdir(parents=True)
    (root / "Packages").mkdir()
    (root / "ProjectSettings").mkdir()
    (root / "Packages" / "manifest.json").write_text("{}", encoding="utf-8")
    (root / "ProjectSettings" / "ProjectVersion.txt").write_text(
        f"m_EditorVersion: {version}\n"
        f"m_EditorVersionWithRevision: {version} (887be4894c44)\n",
        encoding="utf-8",
    )
    return root


def _service(tmp_path: Path) -> tuple[ProjectCatalogRegistrationService, dict[str, Path]]:
    paths = {
        "vcc": tmp_path / "VCC" / "settings.json",
        "alcom": tmp_path / "ALCOM" / "settings.json",
        "unityHub": tmp_path / "UnityHub" / "projects-v1.json",
    }
    for path in paths.values():
        path.parent.mkdir(parents=True, exist_ok=True)
    paths["vcc"].write_text(json.dumps({"userProjects": [], "keep": 7}), encoding="utf-8")
    paths["alcom"].write_text(json.dumps({"projects": [], "keep": 8}), encoding="utf-8")
    paths["unityHub"].write_text(
        json.dumps({"schema_version": "v1", "data": {}, "keep": 9}),
        encoding="utf-8",
    )
    service = ProjectCatalogRegistrationService(
        receipts_dir=tmp_path / "receipts",
        catalog_paths={name: [path] for name, path in paths.items()},
    )
    return service, paths


@pytest.mark.parametrize("catalog", ["vcc", "alcom", "unityHub"])
def test_registers_exactly_one_catalog_and_is_idempotent_with_approved_rollback(
    tmp_path: Path,
    catalog: str,
) -> None:
    service, paths = _service(tmp_path)
    project = _project(tmp_path / "Avatar Project")
    untouched = {name: path.read_bytes() for name, path in paths.items() if name != catalog}

    prepared, preview = service.prepare_register(
        {"catalog": catalog, "projectPath": str(project)},
        None,
    )
    assert preview["mutationStarted"] is False
    result = service.register(prepared)

    assert result["ok"] is True
    assert result["catalog"] == catalog
    assert result["mutationStarted"] is True
    assert result["committed"] is True
    assert result["reloadRequired"] is True
    assert all(paths[name].read_bytes() == value for name, value in untouched.items())
    status = service.status({"projectPath": str(project)})
    by_catalog = {item["catalog"]: item for item in status["catalogs"]}
    assert by_catalog[catalog]["registered"] is True

    again = service.register({"catalog": catalog, "projectPath": str(project)})
    assert again["mutationStarted"] is False
    assert again["readback"] == {"catalog": catalog, "projectPath": str(project), "registered": True}
    assert target_effect_verified(again)
    rollback = service.rollback({"receiptId": result["rollback"]["receiptId"]})
    assert rollback["committed"] is True
    assert {item["catalog"]: item for item in service.status({"projectPath": str(project)})["catalogs"]}[catalog]["registered"] is False


def test_unity_hub_entry_uses_project_version_and_exact_path(tmp_path: Path) -> None:
    service, paths = _service(tmp_path)
    project = _project(tmp_path / "Hub Avatar", "2022.3.22f1")

    service.register({"catalog": "unityHub", "projectPath": str(project)})

    payload = json.loads(paths["unityHub"].read_text(encoding="utf-8"))
    entry = payload["data"][str(project)]
    assert entry["title"] == "Hub Avatar"
    assert entry["path"] == str(project)
    assert entry["version"] == "2022.3.22f1"
    assert entry["changeset"] == "887be4894c44"
    assert payload["keep"] == 9


def test_status_without_project_reports_catalogue_availability_not_membership(tmp_path: Path) -> None:
    service, _paths = _service(tmp_path)

    result = service.status({})

    assert result["projectPath"] == ""
    assert result["scope"] == "catalogue_availability"
    assert all(item["registered"] is None for item in result["catalogs"])


def test_prepared_registration_refuses_catalogue_drift_before_write(tmp_path: Path) -> None:
    service, paths = _service(tmp_path)
    project = _project(tmp_path / "Avatar Project")
    prepared, _preview = service.prepare_register(
        {"catalog": "vcc", "projectPath": str(project)},
        None,
    )
    paths["vcc"].write_text(json.dumps({"userProjects": [], "changed": True}), encoding="utf-8")

    with pytest.raises(ProjectCatalogRegistrationError, match="changed after preparation"):
        service.register(prepared)

    assert json.loads(paths["vcc"].read_text(encoding="utf-8"))["changed"] is True


def test_receipt_failure_restores_exact_catalogue_bytes(tmp_path: Path, monkeypatch) -> None:
    service, paths = _service(tmp_path)
    project = _project(tmp_path / "Avatar Project")
    before = paths["vcc"].read_bytes()
    monkeypatch.setattr(service, "_write_receipt", lambda _payload: (_ for _ in ()).throw(OSError("receipt failed")))

    with pytest.raises(ProjectCatalogRegistrationError, match="receipt failed"):
        service.register({"catalog": "vcc", "projectPath": str(project)})

    assert paths["vcc"].read_bytes() == before


def test_unknown_or_incompatible_catalogue_is_read_only_failure(tmp_path: Path) -> None:
    service, paths = _service(tmp_path)
    project = _project(tmp_path / "Avatar Project")
    paths["vcc"].write_text(json.dumps({"projects": []}), encoding="utf-8")
    before = paths["vcc"].read_bytes()

    with pytest.raises(ProjectCatalogRegistrationError, match="Unsupported VCC settings schema"):
        service.register({"catalog": "vcc", "projectPath": str(project)})

    assert paths["vcc"].read_bytes() == before


def test_remove_project_from_every_catalogue_before_commit_and_keep_other_projects(tmp_path: Path) -> None:
    service, paths = _service(tmp_path)
    project = _project(tmp_path / "Avalon")
    unrelated = _project(tmp_path / "Avalon Backup")
    duplicate = paths["vcc"].with_name("settings_v2.json")
    service.catalog_paths["vcc"] += (duplicate,)
    paths["vcc"].write_text(json.dumps({"userProjects": [project.as_posix() + "/", str(unrelated)], "lastSelectedProject": str(project)}), encoding="utf-8")
    duplicate.write_text(json.dumps({"userProjects": [str(project)], "other": 10}), encoding="utf-8")
    paths["alcom"].write_text(json.dumps({"projects": [{"path": str(project), "name": "a"}, str(unrelated)], "keep": True}), encoding="utf-8")
    paths["unityHub"].write_text(json.dumps({"schema_version": "v1", "data": {
        project.as_posix(): {"path": project.as_posix(), "title": "Avalon"},
        str(unrelated): {"title": "Avalon Backup"},
    }}), encoding="utf-8")
    expected = {
        paths["vcc"]: {"userProjects": [str(unrelated)], "lastSelectedProject": ""},
        duplicate: {"userProjects": [], "other": 10},
        paths["alcom"]: {"projects": [str(unrelated)], "keep": True},
        paths["unityHub"]: {"schema_version": "v1", "data": {str(unrelated): {"title": "Avalon Backup"}}},
    }

    def commit() -> None:
        assert {p: json.loads(p.read_bytes()) for p in expected} == expected
        project.rename(tmp_path / "recycled-project")

    assert service.remove_project_from_catalogs(project, commit) == ["vcc", "alcom", "unityHub"]
    assert not project.exists()
    assert (unrelated / "Assets").is_dir()


def test_removal_restores_exact_json_and_litedb_bytes_if_commit_fails(tmp_path: Path, monkeypatch) -> None:
    service, paths = _service(tmp_path)
    project = _project(tmp_path / "Avatar Project")
    db = tmp_path / "vcc.liteDb"
    db.write_bytes(b"before-db")
    service.alcom_database_paths = (db,)
    paths["vcc"].write_text(json.dumps({"userProjects": [str(project)]}), encoding="utf-8-sig")
    before = {p: p.read_bytes() for p in (*paths.values(), db)}
    monkeypatch.setattr(service, "_prepare_litedb_change", lambda data, selected, *, remove: b"after-db")

    def fail() -> None:
        assert json.loads(paths["vcc"].read_bytes())["userProjects"] == []
        assert db.read_bytes() == b"after-db"
        raise OSError("recycle unavailable")

    with pytest.raises(OSError, match="recycle unavailable"):
        service.remove_project_from_catalogs(project, fail)
    assert {p: p.read_bytes() for p in before} == before
    assert project.is_dir()


def test_unreadable_or_unsupported_catalogue_prevents_filesystem_commit(tmp_path: Path) -> None:
    service, paths = _service(tmp_path)
    project = _project(tmp_path / "Avatar Project")
    paths["vcc"].write_text(json.dumps({"userProjects": [str(project)]}), encoding="utf-8")
    paths["unityHub"].write_text(json.dumps({"schema_version": "v2", "data": {}}), encoding="utf-8")
    before = paths["vcc"].read_bytes()

    with pytest.raises(ProjectCatalogRegistrationError, match="Unsupported Unity Hub"):
        service.remove_project_from_catalogs(project, lambda: pytest.fail("Must not remove project"))
    assert paths["vcc"].read_bytes() == before


def test_pending_litedb_journal_prevents_filesystem_commit(tmp_path: Path) -> None:
    service, _ = _service(tmp_path)
    project = _project(tmp_path / "Avatar Project")
    db = tmp_path / "vcc.liteDb"
    db.touch()
    (tmp_path / "vcc-log.liteDb").touch()
    service.alcom_database_paths = (db,)

    with pytest.raises(ProjectCatalogRegistrationError, match="finish pending writes"):
        service.remove_project_from_catalogs(project, lambda: pytest.fail("Must not remove project"))


def test_desktop_registration_without_cli_retries_only_missing_entries(tmp_path, monkeypatch):
    import project_manager_registration as managers
    import project_catalog_registration_service as catalog_service
    from backend.workspace import projects

    service, paths = _service(tmp_path)
    project = _project(tmp_path / "Avatar Project")
    db = tmp_path / "vcc.liteDb"
    db.write_bytes(b"[]")
    service.alcom_database_paths = (db,)
    service.alcom_helper_path = tmp_path / "reader.exe"
    service.alcom_helper_path.touch()
    service.manager_busy = lambda name: name == "unityHub"
    monkeypatch.setattr(projects, "PROJECT_CATALOG_REGISTRATIONS", service, raising=False)
    monkeypatch.setattr(managers, "_executable", lambda *args: None)
    monkeypatch.setattr(managers, "_unity_hub_installed", lambda _: True)

    def read(path, *, helper_path):
        return {"status": "ready", "projects": json.loads(path.read_bytes())}

    def add(path, selected, version, *, helper_path):
        assert path.name == "vcc-copy.liteDb" and selected == project and version == "2022.3.22f1"
        path.write_text(json.dumps([str(selected)]), encoding="utf-8")
        return read(path, helper_path=helper_path)

    monkeypatch.setattr(catalog_service, "read_alcom_litedb_projects", read)
    monkeypatch.setattr(catalog_service, "add_alcom_litedb_project_to_copy", add)

    def register():
        return projects.register_desktop_project_managers(project, lambda: [{"name": "vcc"}])

    first = register()
    assert first[0] == {"catalog": "unityHub", "status": "manual_required", "reason": "manager_running"}
    assert json.loads(paths["unityHub"].read_bytes())["data"] == {}
    assert [row["status"] for row in first[1:]] == ["registered", "registered"]
    assert json.loads(paths["vcc"].read_bytes())["userProjects"] == [str(project)]
    assert json.loads(db.read_bytes()) == [str(project)]
    service.manager_busy = lambda _: False
    assert [row["status"] for row in register()] == ["registered", "already_registered", "already_registered"]
    service.rollback({"receiptId": first[2]["receiptId"]})
    assert db.read_bytes() == b"[]"
