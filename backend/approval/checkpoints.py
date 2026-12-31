"""Checkpoint constants and small Gateway-independent checkpoint operations."""

from __future__ import annotations

import copy
import os
import subprocess
import tarfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from backend.unity.footprint import created_asset_hashes, validate_asset_footprint
from backend.common.atomic_io import atomic_write_durable_json
from backend.unity.package_inventory import approved_member_hashes
from unity_asset_move import verify_move_checkpoint_after_state

CHECKPOINT_ARCHIVE_BYTES_PER_MB = 1024 * 1024
CHECKPOINT_RECORD_SCHEMA = "vrcforge.checkpoint.v1"
UNITY_PROJECT_CHECKPOINT_SCOPE = ("Assets", "Packages", "ProjectSettings")
LOCAL_STATE_CHECKPOINT_SCOPE = ("skill-packages", "skills")
PROJECT_CHAT_CHECKPOINT_TARGET = "vrcforge_repair_project_chat_store"
PROJECT_CHAT_CHECKPOINT_MEMBER = ".vrcforge/chat-transcripts.json"
LOCAL_STATE_CHECKPOINT_TARGETS = {
    "vrcforge_create_installed_skill", "vrcforge_import_skill_package", "vrcforge_export_skill_package",
    "vrcforge_save_personal_skill_fusion",
    "vrcforge_rollback_personal_skill_version",
    "vrcforge_set_skill_package_enabled", "vrcforge_uninstall_skill_package", "vrcforge_write_path_to_skill",
}
ROLLBACK_COVERAGE_AUDIT_SCHEMA = "vrcforge.rollback_coverage_audit.v1"
ADJUSTMENT_CHECKPOINT_KINDS = {"face", "shader"}
ADJUSTMENT_CHECKPOINT_TARGETS = {
    "vrcforge_apply_blendshapes": "face", "vrcforge_run_face_tuning": "face",
    "vrcforge_undo_blendshapes": "face", "vrcforge_apply_shader_tuning": "shader",
    "vrcforge_restore_shader_tuning": "shader",
}


def checkpoint_file_path(name: str) -> bool:
    return (isinstance(name, str) and name.partition("/")[0] in UNITY_PROJECT_CHECKPOINT_SCOPE
            and "/" in name and "\\" not in name and ":" not in name
            and all(part not in ("", ".", "..") for part in name.split("/")))


def checkpoint_file_members(root: Path, name: str, *, exact: bool = False) -> tuple[str, ...]:
    if not checkpoint_file_path(name):
        return ()
    target = root / name
    meta = root / (name + ".meta")
    if not target.is_file() or target.resolve() != target:
        return ()
    if exact:
        return (name,)
    if not name.endswith(".meta") and os.path.lexists(meta):
        return (name, name + ".meta") if meta.is_file() and meta.resolve() == meta else ()
    return () if name.startswith("Assets/") else (name,)


def checkpoint_failure_result(checkpoint: Mapping[str, Any]) -> dict[str, Any]:
    """Keep the preparer's actual rejection visible at either execution boundary."""
    source = checkpoint.get("unityPrepare")
    result = dict(source if isinstance(source, Mapping) else checkpoint)
    result.update(ok=False, status="not_executed")
    result.setdefault("code", "unity_checkpoint_prepare_failed")
    if isinstance(result.get("failureCause"), Mapping):
        result.setdefault("rootCause", result["failureCause"].get("rootCause") or result["failureCause"])
    if "isPlayingOrWillChangePlaymode" in result:
        result.setdefault("observed", {
            key: result[key] for key in ("isPlayMode", "isPlayingOrWillChangePlaymode", "saved") if key in result
        })
    result.setdefault("mutationStarted", False)
    result.setdefault("committed", False)
    result.setdefault("commitState", "not_started")
    result.setdefault("checkpointRecoveryRequired", False)
    return result


def capture_created_asset_post_state(project_root: Path, record: dict[str, Any]) -> dict[str, Any]:
    """Verify the completed move before recording its destination files."""
    scope = validate_asset_footprint(project_root, record)
    if (record.get("assetFootprint") or {}).get("assetMove"):
        verify_move_checkpoint_after_state(project_root, record)
    return {**record, "createdAssetPostState": created_asset_hashes(project_root, scope["archiveAbsentFiles"]),
            "existingAssetPostState": created_asset_hashes(project_root, scope["archiveFiles"])}


def partial_import_ownership(checkpoint, journal):
    """A completed import may fail to load. Only its approved, byte-matching additions are owned."""
    from backend.approval.import_scope import journal_import_call, require_journal_job
    from backend.unity.import_receipts import matched_completion
    from unity_import_recovery import completed_import_readback_job

    if not ((checkpoint or {}).get("assetFootprint") or {}).get("embeddedPackageRoots"):
        return None
    result = journal.get("handlerResult") or {}
    job = completed_import_readback_job(result)
    if not job:
        return None
    state = result.get("unityJobState") or {}
    try:
        args = journal_import_call(journal)
        require_journal_job(journal, args, job)
        if (not checkpoint.get("approvalId") or result.get("unityImports")
                or any(checkpoint.get(key) != journal.get(key) for key in ("approvalId", "operationId", "targetTool"))
                or Path(checkpoint["projectRoot"]) != Path(args["projectPath"])):
            raise ValueError("The package job does not belong to this checkpoint.")
        terminal = journal.get("jobTerminal", state)
        if (state.get("jobId") != job or state.get("startedForThisJob") is not True
                or not matched_completion(state) or not matched_completion(terminal)):
            raise ValueError("The approved import job has no matching completion callback.")
        project = Path(checkpoint["projectRoot"])
        package = Path(args["unityPackagePath"])
        expected = args["expectedAssetPaths"]
        if state.get("readbackFailurePath") not in expected:
            raise ValueError("The observed job targets differ from the approved import.")
        source_hashes = approved_member_hashes(package, args["expectedSha256"], expected)
        scope = validate_asset_footprint(project, checkpoint)
        actual = created_asset_hashes(project, scope["archiveAbsentFiles"])
        for name, digest in actual.items():
            if digest is not None and source_hashes.get(name) != digest:
                raise ValueError(f"Persisted bytes do not match an approved archive member: {name}")
        return {"createdAssetPostState": actual, "partialImportOwnership": {"verified": True, "jobId": job}}
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, EOFError, tarfile.TarError) as exc:
        return {"partialImportOwnership": {"verified": False, "jobId": job, "error": str(exc)}}


def import_progress_writer(journal_path, journal, checkpoint, recovery, append_checkpoint):
    def record_progress(progress):
        updated = {**journal, **copy.deepcopy(progress)}
        atomic_write_durable_json(journal_path, updated)
        journal.update(updated)
        if "handlerResult" in progress:
            ownership = partial_import_ownership(checkpoint, journal)
            if ownership:
                checkpoint.update(ownership)
                append_checkpoint(checkpoint)
                recovery["checkpoint"] = checkpoint
    return record_progress


def checkpoint_record_state(payload: Any) -> str:
    """Return valid, unknown_schema, or invalid for one checkpoint record."""

    if not isinstance(payload, dict):
        return "invalid"
    schema = payload.get("schema")
    if schema is not None and (not isinstance(schema, str) or not schema.strip()):
        return "invalid"
    if isinstance(schema, str) and schema != CHECKPOINT_RECORD_SCHEMA:
        return "unknown_schema"
    # Versionless legacy records and the current schema share these durable
    # fields. They are required by listing, restore selection, and audit UI.
    return (
        "valid"
        if all(
            isinstance(payload.get(field), str) and bool(str(payload.get(field)).strip())
            for field in ("id", "createdAt", "targetTool", "status")
        )
        else "invalid"
    )


def checkpoint_pathspecs(git_root: Path, project_root: Path) -> list[str]:
    try:
        relative_project = project_root.resolve().relative_to(git_root.resolve())
        prefix = "" if str(relative_project) == "." else relative_project.as_posix().rstrip("/") + "/"
    except ValueError:
        prefix = ""
    names = ["Assets", "Packages", "ProjectSettings"]
    return [prefix + name for name in names if (project_root / name).exists()] or [prefix + name for name in names]


def is_unity_project_root(path: Path) -> bool:
    return (path / "Assets").is_dir() and (path / "Packages").is_dir() and (path / "ProjectSettings").is_dir()


CHECKPOINT_POLICY_REASON = "blocked by policy: checkpoints can only be managed in Settings."


def checkpoint_target_overlaps(path: Path, protected_paths: tuple[Path, ...], *, removing: bool) -> bool:
    """Guard both the directory entry itself and its destination through links."""
    path = Path(os.path.abspath(path))
    wildcard = "*" in str(path) or "?" in str(path)

    def overlaps(target: Path, protected: Path) -> bool:
        if target.is_relative_to(protected) or (removing and protected.is_relative_to(target)):
            return True
        return wildcard and (protected.match(target) or any(protected.match(p) for p in target.parents)
                             or (removing and any(p.match(target) for p in protected.parents)))

    def is_evidence(target: Path) -> bool:
        library = next((part for part in (target, *target.parents) if part.name.casefold() == "library"), None)
        if library is None:
            if not removing or not (target / "Library/VRCForge/CheckpointEvidence").is_dir():
                return False
            library = target / "Library"
        evidence = library / "VRCForge/CheckpointEvidence"
        return (overlaps(target, evidence) and (target.is_relative_to(evidence) or evidence.is_dir())
                and is_unity_project_root(library.parent))

    if any(overlaps(path, protected) for protected in protected_paths) or is_evidence(path):
        return True
    try:
        resolved = path.resolve()
        return (resolved != path and is_evidence(resolved)) or any(
            overlaps(resolved, protected.resolve()) for protected in protected_paths
        )
    except (OSError, RuntimeError, ValueError):
        # The lexical target has already been checked, even for a broken link.
        return False


def run_git(
    cwd: Path, args: list[str], timeout_seconds: int = 30, *,
    binary: bool = False, stdin: bytes | None = None, index_file: Path | None = None,
) -> dict[str, Any]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            input=stdin,
            env={**os.environ, "GIT_INDEX_FILE": str(index_file)} if index_file is not None else None,
            timeout=timeout_seconds,
            check=False,
        )
        stdout = proc.stdout.decode("utf-8", errors="replace") if not binary or proc.returncode else ""
        stderr = proc.stderr.decode("utf-8", errors="replace")
        return {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "stdout": proc.stdout if binary else stdout.replace("\r\n", "\n").replace("\r", "\n"),
            "stderr": stderr.replace("\r\n", "\n").replace("\r", "\n"),
            "error": "" if proc.returncode == 0 else (stderr or stdout or f"git exited {proc.returncode}").strip(),
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "returncode": -1, "stdout": "", "stderr": "", "error": str(exc)}
