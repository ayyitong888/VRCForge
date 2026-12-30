"""A hot journal owns exactly one interrupted publication of the two Skill trees."""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import zlib
from contextlib import contextmanager
from pathlib import Path

from backend.common.atomic_io import (
    assert_regular_or_absent, atomic_write_json, flush_and_fsync, fsync_directory_best_effort, open_regular_file,
)
from backend.common.paths import path_is_reparse_or_link, user_state_dir


class RecoveryError(RuntimeError):
    def __init__(self, message: str, recovery_paths: list[Path]) -> None:
        self.recovery_paths = tuple(recovery_paths)
        rendered = ", ".join(str(path) for path in self.recovery_paths)
        super().__init__(f"{message}; recovery data remains at: {rendered}")


@contextmanager
def _exclusive(base):
    # Raw package clients can run without the gateway's user lock. Never replay
    # a live publisher. This profile-local file lock expires on close or exit.
    if path_is_reparse_or_link(base):
        raise ValueError(f"Unsafe Skills directory: {base}")
    path = base / ".vrcforge-skills-publish.lock"
    fd = open_regular_file(path, os.O_RDWR | os.O_CREAT, label="Skills publication lock")
    with os.fdopen(fd, "r+b") as stream:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def _tree(root, archived=None):
    """Use checkpoint CRCs at registration, then read disk for recovery or removal."""
    try:
        info = root.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode) or path_is_reparse_or_link(root):
        raise ValueError(f"Unsafe Skills directory: {root}")
    entries = {}
    pending = [root]
    while pending:
        for path in pending.pop().iterdir():
            item = path.lstat()
            if path_is_reparse_or_link(path):
                raise ValueError(f"Linked Skills path: {path}")
            name = path.relative_to(root).as_posix()
            if stat.S_ISDIR(item.st_mode):
                entries[name] = [item.st_ino]
                pending.append(path)
            elif stat.S_ISREG(item.st_mode):
                if archived is None:
                    crc = 0
                    with path.open("rb") as source:
                        while block := source.read(1024 * 1024):
                            crc = zlib.crc32(block, crc)
                else:
                    member = archived[name]
                    if item.st_size != member.file_size:
                        raise ValueError(f"Skills file changed: {path}")
                    crc = member.CRC
                entries[name] = [item.st_ino, item.st_size, crc]
            else:
                raise ValueError(f"Unsafe Skills entry: {path}")
    return [info.st_dev, info.st_ino, entries]


def _paths(base, token):
    if not re.fullmatch("[0-9a-f]{32}", token):
        raise ValueError("Invalid Skills publication token")
    for name in ("skill-packages", "skills"):
        prefix = f".{name}.vrcforge-restore-{token}"
        yield base / name, base / (prefix + ".staged"), base / (prefix + ".backup")


def _move(source, destination, expected):
    info = source.lstat()
    if [info.st_dev, info.st_ino] != expected[:2] or os.path.lexists(destination):
        raise ValueError(f"Skills changed during publication: {source} -> {destination}")
    os.replace(source, destination)
    fsync_directory_best_effort(destination.parent)


def _cleanup(items):
    for path, expected in items:
        if expected is not None:
            if _tree(path) != expected:
                raise RecoveryError("Skills changed before cleanup", [path])
            try:
                shutil.rmtree(path)
            except OSError as exc:
                raise RecoveryError(f"Skills cleanup failed ({exc})", [path]) from exc


def _rollback(marker, intent):
    # Plan both roots before touching either. Each move is itself restartable.
    moves, backups, discard = [], [], []
    for root, stage, backup in _paths(marker.parent, intent["token"]):
        old, new = intent["trees"][root.name]
        observed = _tree(root), _tree(stage), _tree(backup)
        if intent.get("aborting") and observed[1] is None:
            new = None
        if observed == (new, None, old) and new:
            moves.append((root, stage, new))
        elif observed not in ((old, new, None), (None, new, old)):
            raise ValueError(f"External change in {root.name}. Preserve live, staged and backup directories")
        if observed[2]:
            backups.append((backup, root, old))
        discard.append((stage, new))
    for source, destination, expected in moves:
        _move(source, destination, expected)
    errors = []
    for backup, root, old in reversed(backups):
        try:
            _move(backup, root, old)
        except OSError as exc:
            errors.append(f"{root.name}: {exc}")
    if errors:
        # All new trees are now staged. Keep only the named failed backups;
        # the checkpoint still contains the staged generation.
        atomic_write_json(marker, dict(intent, aborting=True))
        _cleanup(discard)
        raise OSError("; ".join(errors))
    marker.unlink()
    fsync_directory_best_effort(marker.parent)
    _cleanup(discard)


def skills_root(config_path: Path) -> Path:
    base = user_state_dir(config_path)
    try:
        recover(base)
    except RecoveryError as exc:
        from backend.tools.contracts import AgentGatewayError
        raise AgentGatewayError(str(exc), status_code=409) from exc
    return base / "skills"


def recover(base: Path) -> None:
    marker = base / ".vrcforge-skills-publish.json"
    if not os.path.lexists(marker):
        return
    try:
        with _exclusive(base):
            assert_regular_or_absent(marker, label="Skills publication")
            if not marker.exists():
                return
            intent = json.loads(marker.read_bytes())
            _rollback(marker, intent)
    except Exception as exc:
        raise RecoveryError(f"Skills recovery required ({exc}). Check the original and target archives in the journal",
                            [marker]) from exc


def publish(records, archives):
    base = records[0]["root"].parent
    marker = base / ".vrcforge-skills-publish.json"
    token = records[0]["token"]
    paths = list(_paths(base, token))
    trees = {}
    intent = {"token": token, "trees": trees, "archives": archives}
    with _exclusive(base):
        for record, (root, stage, backup) in zip(records, paths, strict=True):
            if (record["root"], record["stage"], record["backup"]) != (root, stage, backup):
                raise ValueError(f"Incorrect Skills workspace: {root}")
            old, new = _tree(root, record.get("original")), _tree(stage, record.get("target"))
            if bool(new) != record["expected"] or os.path.lexists(backup):
                raise ValueError(f"Unexpected Skills workspace: {root}")
            trees[root.name] = old, new
        # Exclusive creation cannot replace another transaction's evidence.
        temp = marker.with_suffix(f".{token}.tmp")
        if os.path.lexists(temp):
            raise FileExistsError(temp)
        try:
            with temp.open("x", encoding="utf-8") as stream:
                json.dump(intent, stream)
                flush_and_fsync(stream)
            if os.name == "nt":
                temp.rename(marker)
            else:
                os.link(temp, marker)
            fsync_directory_best_effort(base)
        except Exception:
            _cleanup((stage, trees[root.name][1]) for root, stage, _ in paths)
            raise
        finally:
            temp.unlink(missing_ok=True)
        try:
            for root, stage, backup in paths:
                old, new = trees[root.name]
                if old:
                    _move(root, backup, old)
                if new:
                    _move(stage, root, new)
            marker.unlink()
            fsync_directory_best_effort(base)
        except Exception as exc:
            try:
                _rollback(marker, intent)
            except Exception as rollback:
                backups = [backup for _, _, backup in paths if os.path.lexists(backup)]
                raise RecoveryError(f"Skills publish failed ({exc}), recovery required ({rollback})",
                                    backups or [marker]) from rollback
            raise
        _cleanup((backup, trees[root.name][0]) for root, _, backup in paths)
