from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

import dashboard_server
from backend.application.settings import migrate_legacy_runtime_data_on_startup
import data_root_migration
import data_root_settings_service
import vrcforge_runtime_paths as runtime_paths


REPO_ROOT = Path(__file__).resolve().parent.parent


def build_legacy_root(root: Path) -> None:
    (root / "logs").mkdir(parents=True)
    (root / "logs" / "keep.log").write_text("log", encoding="utf-8")
    (root / "artifacts").mkdir(parents=True)
    (root / "artifacts" / "keep.json").write_text("{}", encoding="utf-8")
    (root / "backups").mkdir(parents=True)
    (root / "backups" / "keep.zip").write_bytes(b"zip")
    (root / "project-indexes").mkdir(parents=True)
    (root / "project-indexes" / "index.json").write_text("{}", encoding="utf-8")
    (root / "signing").mkdir(parents=True)
    (root / "signing" / "key.pem").write_text("key", encoding="utf-8")
    (root / "project-cache.json").write_text("{}", encoding="utf-8")


def isolate_program_files(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "Program Files"))
    monkeypatch.delenv("ProgramFiles(x86)", raising=False)


def isolate_desktop_data_root(monkeypatch, tmp_path: Path) -> Path:
    current = tmp_path / "user-data"
    isolate_program_files(monkeypatch, tmp_path)
    for name in ("VRCFORGE_DATA_DIR", "VRCFORGE_LOG_DIR", "VRCFORGE_ARTIFACTS_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("VRCFORGE_USER_DATA_DIR", str(current))
    monkeypatch.setenv("VRCFORGE_CONFIG_DIR", str(current / "config"))
    monkeypatch.setenv("VRCFORGE_TAURI_PID", "123")
    monkeypatch.setattr(runtime_paths, "USER_DATA_DIR", current)
    monkeypatch.setattr(runtime_paths, "CONFIG_DIR", current / "config")
    monkeypatch.setattr(runtime_paths, "ROOT_DIR", tmp_path / "install")
    monkeypatch.setattr(runtime_paths, "DATA_DIR", current)
    monkeypatch.setattr(runtime_paths, "DATA_ROOT_STARTUP_ERROR", "")
    monkeypatch.setattr(runtime_paths, "_read_registry_data_dir", lambda: None)
    return current


# ---------------------------------------------------------------------------
# LOG_DIR / ARTIFACTS_DIR follow VRCFORGE_DATA_DIR
# ---------------------------------------------------------------------------


def test_log_and_artifacts_dirs_follow_data_dir_env(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    probe = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "import vrcforge_runtime_paths as runtime_paths\n"
        "assert runtime_paths.DATA_DIR == Path(sys.argv[1]).resolve()\n"
        "import dashboard_server\n"
        "result = {'log': str(dashboard_server.LOG_DIR),"
        " 'artifacts': str(dashboard_server.ARTIFACTS_DIR)}\n"
        "print('PROBE_RESULT:' + json.dumps(result))\n"
    )
    env = dict(os.environ)
    env["VRCFORGE_DATA_DIR"] = str(data_dir)
    env["LOCALAPPDATA"] = str(tmp_path / "localappdata")
    env.pop("VRCFORGE_LOG_DIR", None)
    env.pop("VRCFORGE_ARTIFACTS_DIR", None)

    completed = subprocess.run(
        [sys.executable, "-c", probe, str(data_dir)],
        capture_output=True,
        text=True,
        timeout=180,
        env=env,
        cwd=str(REPO_ROOT),
    )
    assert completed.returncode == 0, completed.stderr
    result_line = next(
        line for line in completed.stdout.splitlines() if line.startswith("PROBE_RESULT:")
    )
    payload = json.loads(result_line[len("PROBE_RESULT:") :])
    assert Path(payload["log"]) == (data_dir / "logs").resolve()
    assert Path(payload["artifacts"]) == (data_dir / "artifacts").resolve()


# ---------------------------------------------------------------------------
# Startup migration entry
# ---------------------------------------------------------------------------


def test_startup_migration_entry_moves_legacy_items(
    tmp_path: Path, monkeypatch
) -> None:
    old_root = tmp_path / "legacy"
    data_dir = tmp_path / "data"
    build_legacy_root(old_root)
    monkeypatch.setattr(runtime_paths, "DATA_DIR", data_dir)
    monkeypatch.setenv("VRCFORGE_USER_DATA_DIR", str(old_root))
    monkeypatch.setattr(dashboard_server.DASHBOARD_LOGS, "emit_log", lambda *a, **k: None)

    report = migrate_legacy_runtime_data_on_startup(dashboard_server.DASHBOARD_LOGS.emit_log)

    assert report is not None
    assert set(report["moved"]) == set(data_root_migration.LEGACY_RUNTIME_ITEMS)
    for name in data_root_migration.LEGACY_RUNTIME_ITEMS:
        assert (data_dir / name).exists()
        assert not (old_root / name).exists()
    assert (data_dir / data_root_migration.MARKER_NAME).exists()


def test_startup_migration_entry_skips_existing_target_entries(
    tmp_path: Path, monkeypatch
) -> None:
    old_root = tmp_path / "legacy"
    data_dir = tmp_path / "data"
    build_legacy_root(old_root)
    (data_dir / "backups").mkdir(parents=True)
    monkeypatch.setattr(runtime_paths, "DATA_DIR", data_dir)
    monkeypatch.setenv("VRCFORGE_USER_DATA_DIR", str(old_root))
    monkeypatch.setattr(dashboard_server.DASHBOARD_LOGS, "emit_log", lambda *a, **k: None)

    report = migrate_legacy_runtime_data_on_startup(dashboard_server.DASHBOARD_LOGS.emit_log)

    assert "backups" in report["skipped"]
    assert (old_root / "backups" / "keep.zip").exists()
    assert (data_dir / "logs").exists()


def test_startup_migration_failure_logs_error_and_never_raises(
    tmp_path: Path, monkeypatch
) -> None:
    logged: list[tuple] = []

    def boom(*args, **kwargs) -> dict:
        raise OSError("move failed")

    monkeypatch.setattr(runtime_paths, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(runtime_paths, "default_user_data_root", lambda: tmp_path / "legacy")
    monkeypatch.setattr(data_root_migration, "migrate_legacy_runtime_data", boom)
    monkeypatch.setattr(dashboard_server.DASHBOARD_LOGS, "emit_log", lambda *a, **k: logged.append((a, k)))

    report = migrate_legacy_runtime_data_on_startup(dashboard_server.DASHBOARD_LOGS.emit_log)

    assert report is None
    assert logged
    level, scope, message, data = logged[0][0]
    assert level == "error"
    assert scope == "data-root"
    assert "migration failed" in message
    assert (data or {}).get("error") == "move failed"


# ---------------------------------------------------------------------------
# GET /api/app/settings/data-root
# ---------------------------------------------------------------------------


def test_get_data_root_reports_path_writable_and_program_files(
    tmp_path: Path, monkeypatch
) -> None:
    data_dir = tmp_path / "data"
    isolate_program_files(monkeypatch, tmp_path)
    monkeypatch.setattr(runtime_paths, "DATA_DIR", data_dir)

    payload = TestClient(dashboard_server.app).get("/api/app/settings/data-root").json()

    assert payload["path"] == str(data_dir)
    assert payload["writable"] is True
    assert payload["inProgramFiles"] is False
    assert payload["migrated"] is False


def test_get_data_root_reports_migrated_when_marker_exists(
    tmp_path: Path, monkeypatch
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / data_root_migration.MARKER_NAME).write_text("{}", encoding="utf-8")
    isolate_program_files(monkeypatch, tmp_path)
    monkeypatch.setattr(runtime_paths, "DATA_DIR", data_dir)

    payload = TestClient(dashboard_server.app).get("/api/app/settings/data-root").json()

    assert payload["migrated"] is True


# ---------------------------------------------------------------------------
# POST /api/app/settings/data-root
# ---------------------------------------------------------------------------


def post_data_root(client, path_value: str):
    return client.post("/api/app/settings/data-root", json={"path": path_value})


def test_post_rejects_program_files_target(tmp_path: Path, monkeypatch) -> None:
    pf = tmp_path / "Program Files"
    current = isolate_desktop_data_root(monkeypatch, tmp_path)

    with TestClient(dashboard_server.app) as client:
        response = post_data_root(client, str(pf / "VRCForgeData"))

    assert response.status_code == 200
    assert response.json() == {
        "ok": False,
        "errors": ["data root must not be under Program Files"],
    }
    assert not (current / "config" / "data-root.json").exists()


def test_post_rejects_relative_and_empty_paths(tmp_path: Path, monkeypatch) -> None:
    isolate_program_files(monkeypatch, tmp_path)
    monkeypatch.setattr(runtime_paths, "DATA_DIR", tmp_path / "current")
    monkeypatch.setattr(runtime_paths, "default_user_data_root", lambda: tmp_path / "legacy")

    with TestClient(dashboard_server.app) as client:
        relative = post_data_root(client, "relative/data")
        empty = post_data_root(client, "")

    assert relative.status_code == 200
    assert relative.json() == {"ok": False, "errors": ["data root path must be absolute"]}
    assert empty.status_code == 200
    assert empty.json() == {"ok": False, "errors": ["data root path is required"]}


def test_desktop_post_stages_switch_and_restart_consumes_the_saved_root(
    tmp_path: Path, monkeypatch
) -> None:
    current = isolate_desktop_data_root(monkeypatch, tmp_path)
    target = tmp_path / "target-data"
    build_legacy_root(current)
    (tmp_path / "install" / "dashboard").mkdir(parents=True)
    archive = current / "artifacts" / "dashboard" / "agent_gateway" / "checkpoint-archives" / "local-state" / "ckpt_fixture.zip"
    archive.parent.mkdir(parents=True)
    archive.write_bytes(b"published checkpoint archive")
    user_roles = current / "sub-agents" / "roles"
    user_roles.mkdir(parents=True)
    (user_roles / "owner-custom-role.json").write_text(json.dumps({
        "id": "owner_custom_role", "title": "Owner custom role",
        "description": "Local role fixture", "handler": "llm_readonly",
        "systemPrompt": "Read the fixture.",
    }), encoding="utf-8")

    with TestClient(dashboard_server.app) as client:
        response = post_data_root(client, str(target))

    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is True
    assert payload["errors"] == []
    assert payload["dataRoot"]["path"] == str(current)
    assert payload["dataRoot"]["pendingPath"] == str(target)
    assert not target.exists()
    assert runtime_paths.saved_data_root() == (current, target)

    # Launch a fresh backend with the same environment as the desktop shell.
    launch = subprocess.run(
        [sys.executable, "-c",
         "import json, sys, dashboard_server as s; from backend.workspace import projects, selection; "
         "copied = s.AGENT_GATEWAY.checkpoint_recovery._resolve_checkpoint_archive_path("
         "{'id':'ckpt_fixture','strategy':'local_state_archive','archivePath':sys.argv[1]}, 'local_state_archive'); "
         "print('PROBE_RESULT:' + json.dumps([str(s.runtime_paths.DATA_DIR), str(s.LOG_DIR), "
         "str(s.ARTIFACTS_DIR), str(selection.PROJECT_SNAPSHOT_SELECTION.cache_path), str(projects.PROJECT_MEMORY_INDEX_DIR), str(copied)]))",
         str(archive)],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=120,
        env=os.environ | {
            "VRCFORGE_APP_DIR": str(tmp_path / "install"),
            "VRCFORGE_CONFIG_PATH": str(current / "config" / "config.json"),
            "VRCFORGE_SETTINGS_PATH": str(current / "config" / "settings.json"),
        },
    )
    assert launch.returncode == 0, launch.stderr
    result_line = next(line for line in launch.stdout.splitlines() if line.startswith("PROBE_RESULT:"))
    assert list(map(Path, json.loads(result_line.removeprefix("PROBE_RESULT:")))) == [
        target, target / "logs", target / "artifacts", target / "project-cache.json", target / "project-indexes",
        target / archive.relative_to(current),
    ]
    for name in data_root_migration.RUNTIME_DATA_ITEMS:
        assert (target / name).exists()
        assert (current / name).exists()
    assert runtime_paths.saved_data_root() == (target, None)
    assert runtime_paths.DATA_DIR == current


def test_legacy_portable_default_with_data_is_detected_without_registry_setting(tmp_path, monkeypatch):
    current = isolate_desktop_data_root(monkeypatch, tmp_path)
    target = tmp_path / "install" / "data"
    build_legacy_root(target)
    (target / data_root_migration.MARKER_NAME).write_text(
        json.dumps({"schema": data_root_migration.MARKER_SCHEMA, "migratedFrom": str(current)}),
        encoding="utf-8",
    )
    assert runtime_paths.data_root_split()["targetPath"] == str(target)
    assert runtime_paths.resolve_data_dir() == current
    assert (target / "artifacts" / "keep.json").is_file()


def test_legacy_split_is_reviewed_and_adopted_without_writing_either_directory(tmp_path, monkeypatch):
    current = isolate_desktop_data_root(monkeypatch, tmp_path)
    target = tmp_path / "legacy-target"
    build_legacy_root(current)
    build_legacy_root(target)
    marker = {"schema": data_root_migration.MARKER_SCHEMA, "migratedFrom": str(current)}
    (target / data_root_migration.MARKER_NAME).write_text(json.dumps(marker), encoding="utf-8")
    (target / "logs" / "keep.log").write_text("target copy", encoding="utf-8")
    monkeypatch.setattr(runtime_paths, "_read_registry_data_dir", lambda: str(target))

    with TestClient(dashboard_server.app) as client:
        status = client.get("/api/app/settings/data-root").json()
        assert status["path"] == str(current)
        assert status["split"]["targetPath"] == str(target)
        assert "logs" in status["split"]["conflicts"]
        assert not post_data_root(client, str(target)).json()["ok"]
        assert not client.post("/api/app/settings/data-root", json={
            "path": str(tmp_path / "another"), "adoptExisting": True,
        }).json()["ok"]
        adopted = client.post("/api/app/settings/data-root", json={
            "path": str(target), "adoptExisting": True,
        }).json()

    assert adopted["ok"] and adopted["dataRoot"]["path"] == str(current)
    assert adopted["dataRoot"]["pendingPath"] == str(target)
    assert runtime_paths.resolve_data_dir() == target
    assert (current / "logs" / "keep.log").read_text(encoding="utf-8") == "log"
    assert (target / "logs" / "keep.log").read_text(encoding="utf-8") == "target copy"


def test_failed_startup_copy_keeps_active_profile_and_reports_target_conflicts(tmp_path, monkeypatch):
    current = isolate_desktop_data_root(monkeypatch, tmp_path)
    target = tmp_path / "future"
    build_legacy_root(current)
    runtime_paths.store_data_root(current, target)
    (target / "logs").mkdir(parents=True)
    (target / "logs" / "keep.log").write_text("already present", encoding="utf-8")
    runtime_paths.activate_pending_data_root()

    status = TestClient(dashboard_server.app).get("/api/app/settings/data-root").json()
    assert status["path"] == str(current)
    assert status["startupError"] == "logs"
    assert status["split"]["conflicts"] == ["logs"]
    assert (current / "logs" / "keep.log").read_text(encoding="utf-8") == "log"
    assert (target / "logs" / "keep.log").read_text(encoding="utf-8") == "already present"
    assert not (target / "artifacts").exists()


def test_retained_roots_report_logical_bytes_and_keep_the_live_profile(tmp_path, monkeypatch):
    profile = isolate_desktop_data_root(monkeypatch, tmp_path)
    archived = tmp_path / "archive"
    gone = tmp_path / "already-removed"
    replacement = tmp_path / "replacement"
    (profile / "logs").mkdir(parents=True)
    (profile / "logs" / "old.log").write_bytes(b"old logs")
    archived.mkdir()
    (archived / "history.json").write_bytes(b"abc")

    runtime_paths.store_data_root(profile, replacement, previous=(archived, gone))
    before = TestClient(dashboard_server.app).get("/api/app/settings/data-root").json()
    assert [root["path"] for root in before["retainedRoots"]] == [str(archived)]
    runtime_paths.activate_pending_data_root()

    with TestClient(dashboard_server.app) as client:
        response = client.get("/api/app/settings/data-root")
        lightweight = client.get("/api/app/settings/data-root?includeRetained=false")
    roots = response.json()["retainedRoots"]
    assert roots[0] == {"path": str(archived), "bytes": 3, "sizeComplete": True, "containsLiveData": False}
    assert roots[1]["path"] == str(profile)
    assert roots[1]["containsLiveData"] is True
    assert roots[1]["sizeComplete"] is True
    assert roots[1]["bytes"] == sum(path.stat().st_size for path in profile.rglob("*") if path.is_file())
    assert "retainedRoots" not in lightweight.json()
    assert (profile / "logs" / "old.log").read_bytes() == b"old logs"
    assert (replacement / "logs" / "old.log").read_bytes() == b"old logs"


def test_directory_size_skips_links_and_reports_an_unreadable_entry(tmp_path, monkeypatch):
    valid = SimpleNamespace(
        stat=lambda **_: SimpleNamespace(st_mode=stat.S_IFREG | 0o644, st_size=7), path=str(tmp_path / "valid"),
    )
    linked = SimpleNamespace(
        stat=lambda **_: SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_size=10000), path=str(tmp_path / "linked"),
    )

    def unreadable(**_):
        raise PermissionError("fixture")

    blocked = SimpleNamespace(stat=unreadable, path=str(tmp_path / "unreadable"))
    monkeypatch.setattr(data_root_settings_service.os, "scandir", lambda _: nullcontext((valid, linked, blocked)))
    assert data_root_settings_service._measure_directory(tmp_path, float("inf")) == (7, False)
    assert data_root_settings_service._measure_directory(tmp_path, 0) == (0, False)


def test_environment_override_does_not_allow_a_silently_ignored_save(tmp_path, monkeypatch):
    current = isolate_desktop_data_root(monkeypatch, tmp_path)
    monkeypatch.setenv("VRCFORGE_DATA_DIR", str(current))
    with TestClient(dashboard_server.app) as client:
        response = post_data_root(client, str(tmp_path / "new"))
    assert response.json() == {"ok": False, "errors": ["data root is managed by the startup environment"]}
    assert runtime_paths.saved_data_root() == (None, None)


# ---------------------------------------------------------------------------
# Doctor report carries dataRoot
# ---------------------------------------------------------------------------


def test_doctor_report_includes_data_root(tmp_path: Path, monkeypatch) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    isolate_program_files(monkeypatch, tmp_path)
    monkeypatch.setattr(runtime_paths, "DATA_DIR", data_dir)

    report = dashboard_server.DIAGNOSTICS.read_agentic_app_doctor()

    assert report["schema"] == "vrcforge.doctor.v1"
    assert report["dataRoot"]["path"] == str(data_dir)
    assert report["dataRoot"]["writable"] is True
    assert report["dataRoot"]["inProgramFiles"] is False
    # Existing doctor fields stay intact.
    assert "checks" in report
    assert "sections" in report
    assert "selectedUnityEnvironment" in report
