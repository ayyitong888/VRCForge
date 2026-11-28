from __future__ import annotations

import json
from pathlib import Path

import pytest

from project_lifecycle_service import ProjectLifecycleError, ProjectLifecycleService


def _unity_project(root: Path) -> Path:
    (root / "Assets").mkdir(parents=True)
    (root / "Packages").mkdir()
    (root / "ProjectSettings").mkdir()
    (root / "Packages" / "manifest.json").write_text(
        json.dumps({"dependencies": {"com.vrchat.avatars": "3.10.0"}}),
        encoding="utf-8",
    )
    (root / "ProjectSettings" / "ProjectVersion.txt").write_text(
        "m_EditorVersion: 2022.3.22f1\n",
        encoding="utf-8",
    )
    (root / "Assets" / "Template.txt").write_text("template", encoding="utf-8")
    return root


def _service(tmp_path: Path) -> ProjectLifecycleService:
    return ProjectLifecycleService(
        prefs_path=tmp_path / "state" / "custom-projects.json",
        receipts_dir=tmp_path / "state" / "project-lifecycle-receipts",
        template_roots=[tmp_path / "templates"],
    )


def test_create_project_is_staged_registered_and_rollback_is_recoverable(tmp_path: Path) -> None:
    template = _unity_project(tmp_path / "templates" / "Avatar")
    service = _service(tmp_path)
    target = tmp_path / "projects" / "Sapphy Manuka Dogfood"
    target.parent.mkdir()

    prepared, preview = service.prepare_create(
        {
            "projectPath": str(target),
            "projectName": target.name,
            "template": "Avatar",
            "templatePath": str(template),
        },
        None,
    )
    assert preview["mutationStarted"] is False
    assert preview["backend"] == "installed_template"

    old_prefs = {"version": 2, "customProjects": [], "hiddenPaths": [str(target)]}
    service._write_prefs(old_prefs)
    created = service.create_project(prepared)

    assert created["ok"] is True
    assert created["commitState"] == "complete"
    assert created["registeredInVRCForge"] is True
    assert created["readbackVerified"] is True
    assert (target / "Assets" / "Template.txt").read_text(encoding="utf-8") == "template"
    assert not list(target.parent.glob(".*.vrcforge-create-*"))
    prefs = json.loads((tmp_path / "state" / "custom-projects.json").read_text(encoding="utf-8"))
    assert prefs["customProjects"] == [{"path": str(target), "projectType": "unity"}]
    assert prefs["hiddenPaths"] == []

    rolled_back = service.rollback({"receiptId": created["rollback"]["receiptId"]})

    assert rolled_back["ok"] is True
    assert rolled_back["commitState"] == "complete"
    assert rolled_back["readbackVerified"] is True
    assert not target.exists()
    recovery_path = Path(rolled_back["recoveryPath"])
    assert recovery_path.is_dir()
    assert recovery_path.name.startswith("VRCForge_Rollback_Sapphy Manuka Dogfood_")
    prefs_after = json.loads((tmp_path / "state" / "custom-projects.json").read_text(encoding="utf-8"))
    assert prefs_after == old_prefs


def test_create_project_refuses_existing_target_without_mutation(tmp_path: Path) -> None:
    template = _unity_project(tmp_path / "templates" / "Avatar")
    service = _service(tmp_path)
    target = tmp_path / "projects" / "Existing"
    target.mkdir(parents=True)
    sentinel = target / "keep.txt"
    sentinel.write_text("keep", encoding="utf-8")

    with pytest.raises(ProjectLifecycleError, match="already exists"):
        service.prepare_create(
            {"projectPath": str(target), "templatePath": str(template)},
            None,
        )

    assert sentinel.read_text(encoding="utf-8") == "keep"


def test_create_keeps_directory_that_appears_during_staging(tmp_path: Path) -> None:
    template = _unity_project(tmp_path / "templates" / "Avatar")
    service = _service(tmp_path)
    target = tmp_path / "Racing project"

    def external_create(_staging: Path) -> bool:
        target.mkdir()
        return False

    with pytest.raises(ProjectLifecycleError, match="already exists"):
        service.create_installed_project(target.name, str(tmp_path), str(template), resolve_packages=external_create)

    assert target.is_dir() and not list(target.iterdir())
    assert not service.prefs_path.exists()
    assert not list(tmp_path.glob(".*.vrcforge-create-*"))


def test_create_receipt_failure_restores_hidden_project_and_cleans_staging(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    template = _unity_project(tmp_path / "templates" / "Avatar")
    service = _service(tmp_path)
    target = tmp_path / "projects" / "Failure"
    target.parent.mkdir()
    prepared, _preview = service.prepare_create(
        {"projectPath": str(target), "templatePath": str(template)},
        None,
    )

    old_prefs = {"version": 2, "customProjects": [], "hiddenPaths": [str(target)]}
    service._write_prefs(old_prefs)

    def fail_receipt(_receipt):
        assert service._load_prefs()["hiddenPaths"] == []
        raise OSError("injected receipt failure")

    monkeypatch.setattr(service, "_write_receipt", fail_receipt)
    with pytest.raises(ProjectLifecycleError, match="injected receipt failure"):
        service.create_project(prepared)

    assert service._load_prefs() == old_prefs
    assert not target.exists()
    assert not list(target.parent.glob(".*.vrcforge-create-*"))


@pytest.mark.parametrize("legacy_receipt", [False, True])
def test_register_project_is_idempotent_and_has_exact_rollback(tmp_path: Path, legacy_receipt: bool) -> None:
    project = _unity_project(tmp_path / "projects" / "Existing")
    service = _service(tmp_path)

    first = service.register_project({"projectPath": str(project)})
    second = service.register_project({"projectPath": str(project)})

    assert first["ok"] is True and first["mutationStarted"] is True
    assert second["ok"] is True and second["mutationStarted"] is False
    receipt_id = first["rollback"]["receiptId"]
    if legacy_receipt:
        receipt_path = service.receipts_dir / f"{receipt_id}.json"
        receipt = service._read_json(receipt_path)
        del receipt["registrationEntry"]
        service._write_receipt(receipt)
    rolled_back = service.rollback({"receiptId": receipt_id})
    assert rolled_back["ok"] is True
    assert project.is_dir()
    prefs = json.loads((tmp_path / "state" / "custom-projects.json").read_text(encoding="utf-8"))
    assert prefs["customProjects"] == []


def test_registration_readback_ignores_a_later_unrelated_registration(tmp_path: Path, monkeypatch) -> None:
    first = _unity_project(tmp_path / "projects" / "First")
    later = _unity_project(tmp_path / "projects" / "Later")
    service = _service(tmp_path)
    other = _service(tmp_path)
    write = service._write_prefs

    def write_then_add_unrelated(payload):
        write(payload)
        assert other.register_project({"projectPath": str(later)})["readbackVerified"]

    monkeypatch.setattr(service, "_write_prefs", write_then_add_unrelated)
    receipt = service.register_project({"projectPath": str(first)})
    assert receipt["readbackVerified"]
    assert [item["path"] for item in service._load_prefs()["customProjects"]] == [str(first), str(later)]
    monkeypatch.setattr(service, "_write_prefs", write)
    raw = service._read_json(service.prefs_path)
    raw.update(hiddenPaths=["Hidden"], unrelatedPreference={"keep": True})
    write(raw)
    rolled_back = service.rollback({"receiptId": receipt["rollback"]["receiptId"]})
    assert rolled_back["readbackVerified"]
    assert first.is_dir() and later.is_dir()
    assert service._read_json(service.prefs_path) == {
        **raw, "customProjects": [{"path": str(later), "projectType": "unity"}],
    }


def test_registration_receipt_failure_compensates_only_its_own_entry(tmp_path: Path, monkeypatch) -> None:
    first = _unity_project(tmp_path / "projects" / "First")
    later = _unity_project(tmp_path / "projects" / "Later")
    service = _service(tmp_path)
    other = _service(tmp_path)

    def fail_receipt(_receipt):
        assert other.register_project({"projectPath": str(later)})["readbackVerified"]
        raise OSError("injected receipt failure")

    monkeypatch.setattr(service, "_write_receipt", fail_receipt)
    with pytest.raises(ProjectLifecycleError, match="injected receipt failure"):
        service.register_project({"projectPath": str(first)})
    assert service._load_prefs()["customProjects"] == [{"path": str(later), "projectType": "unity"}]


def test_registration_read_error_compensates_only_its_own_entry(tmp_path: Path, monkeypatch) -> None:
    first = _unity_project(tmp_path / "projects" / "First")
    later = _unity_project(tmp_path / "projects" / "Later")
    service, other = _service(tmp_path), _service(tmp_path)
    read = service._read_json
    failures = iter([True])

    def fail_first_readback(path):
        if next(failures, False):
            other.register_project({"projectPath": str(later)})
            raise ProjectLifecycleError("injected readback failure")
        return read(path)

    monkeypatch.setattr(service, "_read_json", fail_first_readback)
    with pytest.raises(ProjectLifecycleError, match="injected readback failure"):
        service.register_project({"projectPath": str(first)})
    assert service._load_prefs()["customProjects"] == [{"path": str(later), "projectType": "unity"}]


def test_rollback_refuses_created_project_after_user_changes(tmp_path: Path) -> None:
    template = _unity_project(tmp_path / "templates" / "Avatar")
    service = _service(tmp_path)
    target = tmp_path / "projects" / "Changed"
    target.parent.mkdir()
    prepared, _preview = service.prepare_create(
        {"projectPath": str(target), "templatePath": str(template)},
        None,
    )
    created = service.create_project(prepared)
    (target / "Assets" / "UserEdit.txt").write_text("do not remove", encoding="utf-8")

    with pytest.raises(ProjectLifecycleError, match="changed after creation"):
        service.rollback({"receiptId": created["rollback"]["receiptId"]})

    assert (target / "Assets" / "UserEdit.txt").is_file()


def test_status_and_plan_report_backend_capability_without_claiming_hub_registration(tmp_path: Path) -> None:
    template = _unity_project(tmp_path / "templates" / "Avatar")
    service = _service(tmp_path)
    target = tmp_path / "projects" / "Planned"
    target.parent.mkdir()

    status = service.status({})
    plan = service.plan_create(
        {"projectPath": str(target), "template": "Avatar", "templatePath": str(template)}
    )

    assert status["ok"] is True
    assert status["createCapable"] is True
    assert plan["ok"] is True
    assert plan["backend"] == "installed_template"
    assert plan["managerRegistration"]["vrcforge"] == "automatic"
    assert plan["managerRegistration"]["unityHub"] == "handoff_required"
    assert plan["mutationStarted"] is False


def test_registration_rollback_receipt_failure_restores_entry_only(tmp_path: Path, monkeypatch) -> None:
    first = _unity_project(tmp_path / "First")
    later = _unity_project(tmp_path / "Later")
    service, other = _service(tmp_path), _service(tmp_path)
    receipt_id = service.register_project({"projectPath": str(first)})["rollback"]["receiptId"]
    atomic_write = service._atomic_write_json

    def fail_rollback_receipt(path, payload):
        if path == service.receipts_dir / f"{receipt_id}.json":
            other.register_project({"projectPath": str(later)})
            raise OSError("injected rollback receipt failure")
        atomic_write(path, payload)

    monkeypatch.setattr(service, "_atomic_write_json", fail_rollback_receipt)
    with pytest.raises(ProjectLifecycleError, match="injected rollback receipt failure"):
        service.rollback({"receiptId": receipt_id})
    assert [item["path"] for item in service._load_prefs()["customProjects"]] == [str(first), str(later)]
    assert service._read_json(service.receipts_dir / f"{receipt_id}.json")["status"] == "active"


def test_prepare_streams_large_template_and_create_hashes_staged_output_only(tmp_path: Path, monkeypatch) -> None:
    import tracemalloc
    import project_lifecycle_service as lifecycle

    template = _unity_project(tmp_path / "Template")
    source = template / "Assets" / "Large.bin"
    with source.open("wb") as handle:
        handle.truncate(16 * 1024 * 1024)
    service = _service(tmp_path)
    target = tmp_path / "Published"

    tracemalloc.start()
    try:
        args, _ = service.prepare_create({"projectPath": str(target), "templatePath": str(template)}, None)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 8 * 1024 * 1024

    read_paths = []
    capture = lifecycle.capture_regular_file

    def observe(path, *, label):
        read_paths.append(path)
        return capture(path, label=label)

    monkeypatch.setattr(lifecycle, "capture_regular_file", observe)
    assert service.create_project(args)["readbackVerified"]
    assert not any(path.is_relative_to(template) for path in read_paths)
    assert sum(path.name == source.name for path in read_paths) == 1


def test_create_rejects_output_drift_from_prepared_template(tmp_path: Path) -> None:
    template = _unity_project(tmp_path / "Template")
    service = _service(tmp_path)
    target = tmp_path / "Published"
    args, _ = service.prepare_create({"projectPath": str(target), "templatePath": str(template)}, None)
    (template / "Assets" / "Template.txt").write_text("edited", encoding="utf-8")
    with pytest.raises(ProjectLifecycleError, match="template changed after preparation"):
        service.create_project(args)
    assert not target.exists() and not list(tmp_path.glob(".Published.vrcforge-create-*"))
