"""Crash the real local checkpoint publisher, then reopen through Skill storage."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

import pytest

from backend.host.gateway import AgentGateway
from backend.skills.packages import SkillPackages
from skill_packages import SkillPackageService


def _gateway(base):
    return AgentGateway(base / "config" / "agent_gateway.json", base / "audit")


def _packages(base):
    return SkillPackageService(base / "skill-packages", vrcforge_version="2.0.0")


def _owner(gateway, lock):
    return SkillPackages(gateway.skills, lambda: "2.0.0", lock, gateway.local_state_write_guard)


def _publish(base, cut):
    gateway = _gateway(base)
    service = gateway.checkpoint_recovery
    roots = service._local_state_checkpoint_roots()
    assert roots == {name: base / name for name in ("skill-packages", "skills")}
    _packages(base).set_safe_mode(True)
    gateway.skills.create_user_skill({"name": "sample", "instructions": "new"})
    for root in roots.values():
        (root / "value").write_bytes(b"new")
    checkpoint = service._create_local_state_checkpoint({"id": "sample"})
    assert checkpoint["ok"], checkpoint
    _packages(base).set_safe_mode(False)
    gateway.skills.update_user_skill("sample", {"instructions": "old"})
    for root in roots.values():
        (root / "value").write_bytes(b"old")
        (root / "original-only").write_bytes(b"original")
    original = os.replace
    moves = 0

    def replace(source, destination):
        nonlocal moves
        if cut is None and Path(source) in roots.values():
            journal = json.loads((base / ".vrcforge-skills-publish.json").read_bytes())
            assert set(journal["trees"]) == set(roots)
            assert all(Path(p).is_file() for p in journal["archives"].values())
            with pytest.raises(RuntimeError, match="Skills recovery"):
                _packages(base).load_registry()
        original(source, destination)
        if Path(source) in roots.values() or Path(destination) in roots.values():
            moves += 1
            if moves == cut:
                os._exit(23)

    os.replace = replace
    try:
        started = time.perf_counter()
        result = service._restore_local_state_checkpoint(checkpoint)
        if cut == 0:
            print(f"normal publish {(time.perf_counter() - started) * 1000:.3f} ms")
        assert result["ok"] and moves == 4, result
    finally:
        os.replace = original


def _crash(base, cut):
    unrelated = base / ".skills.vrcforge-restore-unrelated.backup"
    unrelated.mkdir()
    (unrelated / "keep").write_bytes(b"keep")
    process = subprocess.run(
        [sys.executable, "-c", "import sys; sys.path.insert(0, 'tests'); "
         "from test_local_state_publish import _publish, Path; "
         "_publish(Path(sys.argv[1]), int(sys.argv[2]))", str(base), str(cut)],
        cwd=Path(__file__).resolve().parents[1], timeout=60,
        env={**os.environ, "VRCFORGE_USER_DATA_DIR": str(base), "VRCFORGE_DATA_DIR": str(base / "data")},
    )
    assert process.returncode == 23
    return unrelated


def _values(base):
    return [(p.read_bytes() if p.exists() else None)
            for p in (base / "skill-packages" / "value", base / "skills" / "value")]


@pytest.mark.parametrize("cut", [1, 2, 3, 4])
@pytest.mark.parametrize("first", ["read", "write"])
def test_next_skill_access_recovers_both_roots(tmp_path, cut, first):
    unrelated = _crash(tmp_path, cut)
    for attempt in range(2):
        gateway = _gateway(tmp_path)
        packages = _packages(tmp_path)
        started = time.perf_counter()
        if first == "read":
            skill = gateway.skills.find_user_skill("sample")
            assert skill["instructions"].strip() == "old"
        else:
            assert packages.set_safe_mode(True)["ok"]
        print(f"cut {cut} {first} round {attempt + 1} {(time.perf_counter() - started) * 1000:.3f} ms")
        assert _values(tmp_path) == [b"old", b"old"]
        assert all((tmp_path / name / "original-only").read_bytes() == b"original"
                   for name in ("skill-packages", "skills"))
        if first == "read":
            assert gateway.skills.create_user_skill({"name": f"extra-{attempt}", "instructions": "ok"})["ok"]
        else:
            assert packages.load_registry()["governance"]["safe_mode"]["enabled"]
        assert list(tmp_path.glob(".*.vrcforge-restore-*")) == [unrelated]
        assert (unrelated / "keep").read_bytes() == b"keep"


def test_active_publication_is_not_replayed_by_package_reader(tmp_path):
    _publish(tmp_path, None)
    assert _values(tmp_path) == [b"new", b"new"]


def test_normal_publish(tmp_path):
    _publish(tmp_path, 0)
    assert _values(tmp_path) == [b"new", b"new"]
    gateway = _gateway(tmp_path)
    lock = threading.RLock()
    owner = _owner(gateway, lock)
    started = time.perf_counter()
    with lock, gateway.skills.write_lock:
        assert gateway.skills.user_skills_dir == tmp_path / "skills"
    print(f"startup Skills root lookup {(time.perf_counter() - started) * 1000:.3f} ms")
    assert gateway.skills.find_user_skill("sample")["instructions"].strip() == "new"
    assert owner.list_skill_packages_sync()["governance"]["safe_mode"]["enabled"]
    assert not list(tmp_path.glob(".*.vrcforge-restore-*"))


def _snapshot(base):
    return {p.relative_to(base): p.read_bytes() if p.is_file() else None
            for p in base.rglob("*") if p.relative_to(base).parts[0] not in ("audit", "config", "data")}


@pytest.mark.parametrize("cut", [1, 2, 3, 4])
@pytest.mark.parametrize("scope", ["skill-packages", "skills"])
def test_external_edit_blocks_both_stores_and_retry(tmp_path, cut, scope):
    _crash(tmp_path, cut)
    root = tmp_path / scope
    root.mkdir(exist_ok=True)
    (root / "value").write_bytes(b"ext")
    before = _snapshot(tmp_path)
    for _ in range(2):
        gateway = _gateway(tmp_path)
        packages = _packages(tmp_path)
        owner = _owner(gateway, threading.RLock())
        for operation in (
            owner.list_skill_packages_sync,
            packages.load_registry, lambda: packages.set_safe_mode(True),
            lambda: gateway.skills.find_user_skill("sample"),
            lambda: gateway.skills.create_user_skill({"name": "retry", "instructions": "blocked"}),
        ):
            with pytest.raises(RuntimeError, match="Skills.*recovery") as raised:
                operation()
            assert scope in str(raised.value)
            assert _snapshot(tmp_path) == before
    copies = set()
    for archive in (tmp_path / "audit" / "checkpoint-archives" / "local-state").glob("*.zip"):
        with zipfile.ZipFile(archive) as source:
            copies.add(tuple(source.read(f"{name}/value") for name in ("skill-packages", "skills")))
    assert copies == {(b"old", b"old"), (b"new", b"new")}
    assert (root / "value").read_bytes() == b"ext"


@pytest.mark.parametrize("workspace", [".skill-packages.*.backup", ".skills.*.staged"])
def test_external_workspace_edit_prevents_recovery(tmp_path, workspace):
    _crash(tmp_path, 2)
    target = next(tmp_path.glob(workspace)) / "value"
    original = target.stat()
    target.write_bytes(b"ext")
    os.utime(target, ns=(original.st_atime_ns, original.st_mtime_ns))
    before = _snapshot(tmp_path)
    with pytest.raises(RuntimeError, match="External change"):
        _packages(tmp_path).load_registry()
    assert _snapshot(tmp_path) == before


def test_restore_error_does_not_erase_failed_backup_or_allow_a_write(tmp_path, monkeypatch):
    _crash(tmp_path, 3)
    replace = os.replace

    def fail_package_recovery(source, target):
        if Path(target) == tmp_path / "skill-packages":
            raise OSError("package directory busy")
        replace(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail_package_recovery)
        with pytest.raises(RuntimeError, match="package directory busy"):
            _gateway(tmp_path).skills.create_user_skill({"name": "busy", "instructions": "blocked"})
    assert not (tmp_path / "skills" / "busy").exists()
    assert (next(tmp_path.glob(".skill-packages.*.backup")) / "value").read_bytes() == b"old"
    assert not _packages(tmp_path).load_registry()["governance"]["safe_mode"]["enabled"]
    assert _values(tmp_path) == [b"old", b"old"]
