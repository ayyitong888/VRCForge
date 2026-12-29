from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import stat
import tempfile
import time
import zipfile
import zlib
from collections import deque
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
from pathlib import Path, PurePosixPath
from threading import Condition, Lock, RLock, Timer, local
from typing import Any, Callable, Iterable, Iterator, Mapping

from agent_command_safety import is_path_within, looks_like_absolute_path, normalize_filesystem_path
from atomic_file_replace import replace_with_retry
from backend.approval import ledger_compaction, offline_restore, restore_publication, restore_readback, restore_safety, snapshot_lifecycle
from backend.approval.audit import AuditService
from backend.diagnostics.dispatch_timing import tool_interval
from backend.approval.scene_precision import map_scene_precision_restore_result
from backend.approval.snapshot_store import SnapshotArchive, check_cancelled, snapshot_entry_stat, snapshot_volume_cache
from backend.approval.operation_undo import (
    capture_operation, operation_plan, remove_created_directories, select_restore_mode, unowned,
    restore_inventory, check_transaction_archive,
)
from backend.approval.checkpoint_timing import (
    ShellSettleTimer,
    StatCachedApplyRecoveryReader,
    finalize_archive_timing,
    merge_apply_recovery_entry,
    ms,
    read_incremental_checkpoint_entries,
)
from backend.approval.checkpoints import (
    checkpoint_file_path, checkpoint_file_members,
    ADJUSTMENT_CHECKPOINT_TARGETS,
    CHECKPOINT_ARCHIVE_BYTES_PER_MB,
    LOCAL_STATE_CHECKPOINT_SCOPE,
    PROJECT_CHAT_CHECKPOINT_MEMBER,
    ROLLBACK_COVERAGE_AUDIT_SCHEMA,
    UNITY_PROJECT_CHECKPOINT_SCOPE,
    checkpoint_record_state as _checkpoint_record_state,
    run_git,
)
from backend.approval.recovery_values import (
    APPLY_RECOVERY_ACTIVE_STATUSES,
    APPLY_RECOVERY_SCHEMA,
    ROLLBACK_FRAMEWORK_PACKAGES,
    UNITY_RESTORE_GENERATED_CACHE_DIRS,
    UNITY_RESTORE_PRESERVED_CACHE_DIRS,
)
from backend.common import values as backend_values
from backend.common.atomic_io import (
    atomic_write_durable_json as atomic_write_json,
    flush_and_fsync,
    fsync_directory_best_effort,
    fsync_file_path,
)
from backend.common.records import _load_strict_json, _split_lf_jsonl_lines
from backend.common.redaction import redact_sensitive
from backend.common.values import (
    ensure_dict,
    ensure_dict_payload,
    ensure_list,
    ensure_string_list,
    utc_now_iso,
)
from backend.external.config import (
    AgentGatewayConfig,
    normalize_checkpoint_archive_dir,
    normalize_checkpoint_archive_max_size_mb,
)
from backend.skills.catalog import _path_is_link_like
from backend.tools.contracts import AgentGatewayError
from backend.unity import (
    editor as unity_editor,
    job_status as unity_job_status,
    scene as unity_scene,
    scene_authoring as unity_authoring,
    skinning as unity_skinning,
)
from backend.unity.footprint import checkpoint_restore_file_scope
from backend.workspace.connection import build_agent_connection_request
from checkpoint_storage_baseline import measure_checkpoint_storage, verify_duplicate_candidates
from dashboard_api_models import ConnectionRequest
from execution_target import is_lexical_path_within, project_root_key, same_project_root
from project_lifecycle_service import PROJECT_LIFECYCLE_RECEIPT_SCHEMA, read_project_creation_marker
from skinned_mesh_recovery import probe_remap_recovery_readback
from unity_status_service import UnityStatusService
from vrchat_blendshape_agent import Settings, UnityMcpError, invoke_unity_mcp


def _noop_scan_invalidation(_project_root: str, _reason: str) -> None:
    return None


def broadcast_agent_recoveries(*, list_recoveries: Callable[[], Any], broadcast_from_sync: Callable[[str, Any], None]) -> None:
    """Publish the current recovery projection through the owning event port."""
    broadcast_from_sync("agentRecoveries", list_recoveries())


@dataclass
class RecoveryReadback:
    audit: AuditService
    unity_status: UnityStatusService
    load_settings: Callable[[ConnectionRequest], Settings]

    def probe_interrupted_import_readback(self, recovery: dict[str, Any]) -> dict[str, Any]:
        from unity_import_recovery import verify_interrupted_package_import
        import tarfile

        hint = ensure_dict(recovery.get("readbackHint"))
        job_id = str(recovery.get("jobId") or hint.get("jobId") or hint.get("job_id")
                     or ensure_dict(recovery.get("resultSummary")).get("jobId") or "").strip().lower()
        if not job_id:
            return {"status": "unknown", "reason": "The original import did not record a Unity job ID."}
        status = unity_job_status._read_unitypackage_import_status_sync({"projectPath": recovery["projectRoot"], "jobId": job_id})
        raw_state = str(status.get("status") or "").strip().casefold()
        if status.get("pending") is True or raw_state in {"pending", "queued", "running", "in_progress"}:
            return {"status": "pending", "jobId": job_id, "readback": status}
        if status.get("ok") is True and raw_state == "completed":
            audit_path = self.audit.path
            try:
                proof = verify_interrupted_package_import(recovery, status, audit_path=audit_path,
                                                          runtime_path=audit_path.with_name("runtime-runs.jsonl"))
            except (OSError, ValueError, TypeError, KeyError, RuntimeError, tarfile.TarError) as exc:
                return {"status": "unknown", "needsUserAttention": True,
                        "reason": f"Package import readback could not verify integrity: {exc}", "readback": status}
            return {
                "status": "partial",
                "resolution": "verified_partial_import",
                "readback": proof,
                "what": "Verified partial UnityPackage import after Unity reconnected.",
                "why": "The package commit is verified on disk and in Unity. Post-import steps are incomplete.",
                "next": "Run refresh or continue remaining workflow steps if needed.",
            }
        if raw_state in {"cancelled", "rejected", "not_started"} and status.get("mutationStarted") is False:
            return restore_readback.import_not_started(recovery, status, job_id, self.audit.path)
        is_partial_import_readback = (
            recovery.get("status") == "partial"
            and recovery.get("resolution") == "partial_step_stopped_resumable"
        )
        if raw_state == "unavailable" and str(status.get("reason") or "").strip().casefold() == "unitypackage_import_job_not_found":
            return {
                "status": "job_unavailable",
                "needsUserAttention": False,
                "importJobUnavailable": True,
                "readback": status,
                "reason": "unitypackage_import_job_not_found",
                "what": "The original UnityPackage import job is no longer available in this Unity Editor session.",
                "why": "Unity SessionState no longer holds this import job; the earlier import remains unverified without claiming success or failure.",
                "next": "Inspect the affected project assets directly if verification is still needed.",
            }
        return {"status": "unknown", "needsUserAttention": not is_partial_import_readback, "readback": status,
                "reason": str(status.get("readbackFailureReason") or status.get("error")
                              or status.get("reason") or "Package import state after interruption could not be confirmed.")}

    def probe_interrupted_apply_recovery_readback(self, recovery: dict[str, Any]) -> dict[str, Any] | None:
        """Probe connected Unity / disk state to settle one interrupted apply recovery."""
        from apply_recovery_recheck import is_scene_save_recovery, observe_scene_save_recovery

        project_root = str(recovery.get("projectRoot") or "").strip()
        target_tool = str(recovery.get("targetTool") or "").strip()
        hint = recovery.get("readbackHint") if isinstance(recovery.get("readbackHint"), Mapping) else {}
        job_id = str(recovery.get("jobId") or hint.get("jobId") or hint.get("job_id") or "").strip().lower()

        if recovery.get("importOperation") or target_tool == "vrcforge_import_outfit_package":
            try:
                return self.probe_interrupted_import_readback(recovery)
            except UnityMcpError:
                return None

        if is_scene_save_recovery(recovery):
            if not project_root or not Path(project_root).is_dir():
                return {"status": "unavailable", "reason": "The recovery's Unity project could not be opened for observation."}

            def read_scene(path: str) -> dict[str, Any]:
                settings = self.load_settings(build_agent_connection_request({"projectPath": project_root}))
                result = invoke_unity_mcp(settings, "vrc_get_asset_info", {"recoveryScenePath": path}, preserve_tool_error=True)
                return ensure_dict_payload(backend_values.extract_tool_result_payload(result), "recovery scene state")

            return observe_scene_save_recovery(recovery, read_scene=read_scene)

        if project_root and Path(project_root).is_dir():
            try:
                unity_status = self.unity_status.build_unity_status_snapshot(project_root=Path(project_root))
            except Exception:  # noqa: BLE001
                return None
            if unity_status.get("connected") is not True:
                return None

        base_params: dict[str, Any] = {"projectPath": project_root} if project_root else {}

        if target_tool == "vrcforge_remap_skinned_mesh_bone" and project_root:
            return probe_remap_recovery_readback(
                recovery,
                project_root=project_root,
                read_gameobject=unity_scene.get_gameobject_sync,
                inspect_usage=unity_skinning.inspect_skinned_mesh_bone_usage_sync,
            )

        if target_tool == "vrcforge_setup_outfit" and job_id and project_root:
            try:
                setup_status = unity_job_status.get_setup_outfit_status_sync({"projectPath": project_root, "jobId": job_id})
            except Exception:  # noqa: BLE001
                return None
            raw_state = str(setup_status.get("status") or "").strip().casefold()
            if setup_status.get("pending") is True or raw_state in {"pending", "queued", "running", "in_progress"}:
                return {"status": "pending", "jobId": job_id, "readback": setup_status}
            if setup_status.get("ok") is True and raw_state == "completed":
                return {"status": "done", "readback": setup_status}
            if setup_status.get("mutationStarted") is False and raw_state in {"cancelled", "rejected", "not_started", "failed"}:
                return {"status": "not_executed", "readback": setup_status}
            return {
                "status": "unknown",
                "needsUserAttention": True,
                "reason": str(setup_status.get("error") or "Setup Outfit job state could not be confirmed."),
                "readback": setup_status,
            }

        if target_tool == "vrcforge_gesture_manager_enter_play_mode" and project_root:
            # This transition has no automatic recovery reader in the current Core binding.
            return None

        if job_id and project_root:
            try:
                if target_tool == unity_authoring.BAKE_START:
                    job_status = unity_authoring.read(unity_authoring.BAKE_STATUS, {**base_params, "jobId": job_id})
                else:
                    settings = self.load_settings(build_agent_connection_request(base_params))
                    job_status = ensure_dict_payload(
                        backend_values.extract_tool_result_payload(invoke_unity_mcp(settings, "vrc_poll_job", {"job_id": job_id}, preserve_tool_error=True)),
                        "poll job",
                    )
            except Exception:  # noqa: BLE001
                return None
            raw_state = str(job_status.get("status") or "").strip().casefold()
            if job_status.get("pending") is True or raw_state in {"pending", "queued", "running", "in_progress", "initializing_sdk"}:
                return {"status": "pending", "jobId": job_id, "readback": job_status}
            if job_status.get("ok") is True and raw_state in {"completed", "done"}:
                return {"status": "done", "readback": job_status}
            if job_status.get("mutationStarted") is False:
                return {"status": "not_executed", "readback": job_status}
            return {
                "status": "unknown",
                "needsUserAttention": True,
                "reason": str(job_status.get("error") or "Async job did not complete cleanly."),
                "readback": job_status,
            }

        go_path = str(hint.get("gameObjectPath") or hint.get("game_object_path") or hint.get("objectPath") or hint.get("object_path") or "").strip()
        if project_root and go_path:
            if target_tool == "vrcforge_set_gameobject_active" and isinstance(hint.get("active", hint.get("isActive")), bool):
                expected_active = bool(hint.get("active", hint.get("isActive")))
                try:
                    go = unity_scene.get_gameobject_sync({"projectPath": project_root, "gameObjectPath": go_path})
                except Exception:  # noqa: BLE001
                    return None
                if not go.get("ok"):
                    return {
                        "status": "unknown",
                        "needsUserAttention": True,
                        "reason": f"Target GameObject '{go_path}' was not found during auto-readback.",
                        "readback": go,
                    }
                if isinstance(go.get("activeSelf"), bool):
                    return {
                        "status": "done" if go["activeSelf"] is expected_active else "not_executed",
                        "readback": go,
                    }
            if target_tool == "vrcforge_delete_gameobject":
                try:
                    go = unity_scene.get_gameobject_sync({"projectPath": project_root, "gameObjectPath": go_path})
                except Exception as exc:
                    go = {"ok": False, "error": str(exc)}
                if go.get("ok") is True:
                    return {"status": "not_executed", "readback": go}
                if go.get("code") == "gameobject_not_found":
                    return {"status": "done", "readback": {"gameObjectPath": go_path, "exists": False, "code": go["code"]}}
                why = str(go.get("error") or "The object read could not confirm whether deletion completed.")
                return {"status": "unknown", "needsUserAttention": True, "reason": why, "why": why,
                        "what": "Could not verify the interrupted deletion.", "readback": go,
                        "next": {"action": "follow_instruction", "instruction": f"Read {go_path} before retrying any write."}}
            comp_type = str(hint.get("componentType") or "").strip()
            prop_path = str(hint.get("propertyPath") or hint.get("serializedPropertyPath") or "").strip()
            if comp_type and prop_path and "value" in hint:
                prop_params: dict[str, Any] = {
                    "projectPath": project_root,
                    "gameObjectPath": go_path,
                    "componentType": comp_type,
                    "componentIndex": int(hint.get("componentIndex") or 0),
                    ("propertyPath" if "propertyPath" in hint else "serializedPropertyPath"): prop_path,
                }
                try:
                    prop_read = unity_editor.read_component_property_sync(prop_params)
                except Exception:  # noqa: BLE001
                    return None
                if not prop_read.get("ok"):
                    return {
                        "status": "unknown",
                        "needsUserAttention": True,
                        "reason": str(prop_read.get("error") or f"Could not read back {comp_type}.{prop_path} on '{go_path}'."),
                        "readback": prop_read,
                    }
                if "propertyValue" not in prop_read or prop_read.get("valueIncomplete") or prop_read.get("valueTruncated"):
                    return {"status": "unknown", "needsUserAttention": True,
                            "reason": "Unity did not return a complete property value.", "readback": prop_read}
                actual_val = prop_read["propertyValue"]
                if actual_val == hint["value"] and isinstance(actual_val, bool) == isinstance(hint["value"], bool):
                    return {"status": "done", "readback": prop_read}
                return {
                    "status": "unknown",
                    "needsUserAttention": True,
                    "reason": f"Current property value on '{go_path}' ({actual_val!r}) does not match expected write.",
                    "readback": prop_read,
                }

        return {
            "status": "unavailable",
            "reason": f"No automatic readback is available for {target_tool or 'this interrupted write'}.",
        }


class _LocalStateRestoreRecoveryError(RuntimeError):
    """Report a failed rollback without losing the only recovery copy."""

    def __init__(self, message: str, recovery_paths: list[Path]) -> None:
        self.recovery_paths = tuple(recovery_paths)
        rendered = ", ".join(str(path) for path in self.recovery_paths)
        super().__init__(f"{message}; recovery data remains at: {rendered}")


@dataclass(frozen=True, slots=True)
class CheckpointApprovalRecoveryPorts:
    apply_recovery_blocks_writes: Callable[[dict[str, Any]], bool]
    create_pre_write_checkpoint: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any] | None]
    finish_apply_recovery: Callable[..., dict[str, Any]]
    resolve_apply_recoveries_for_checkpoint: Callable[..., list[dict[str, Any]]]
    apply_recovery_is_active: Callable[[dict[str, Any]], bool] | None = None
    notify_recovery_changed: Callable[[], None] | None = None


@dataclass(frozen=True, slots=True)
class CheckpointSkillsPort:
    write_lock: AbstractContextManager[object]
    user_skills_dir: Callable[[], Path]


@dataclass(frozen=True, slots=True)
class CheckpointRecoveryState:
    checkpoint_storage_lock: AbstractContextManager[object]
    skill_package_write_lock: AbstractContextManager[object]
    apply_recovery_ledger_lock: AbstractContextManager[object]


@dataclass(frozen=True, slots=True)
class CheckpointRecoveryPorts:
    state: CheckpointRecoveryState
    approval: CheckpointApprovalRecoveryPorts
    project_chat_checkpoint_lock: AbstractContextManager[object]
    checkpoint_log_path: Callable[[], Path]
    adjustment_checkpoint_log_path: Callable[[], Path]
    apply_recovery_log_path: Callable[[], Path]
    checkpoint_store_dir: Callable[[], Path]
    default_checkpoint_store_dir: Callable[[], Path]
    audit_dir: Callable[[], Path]
    user_constraints_path: Callable[[], Path]
    skills: CheckpointSkillsPort
    ensure_config: Callable[[], AgentGatewayConfig]
    save_config: Callable[[AgentGatewayConfig], None]
    append_audit: Callable[[dict[str, Any]], None]
    recent_audit_logs: Callable[..., list[dict[str, Any]]]
    ensure_jsonl_append_boundary_locked: Callable[[Path], None]
    invalidate_scan_results: Callable[[str, str], None] = _noop_scan_invalidation


class AgentCheckpointRecoveryService:
    """Own checkpoint, recovery, and adjustment-timeline behavior.

    The gateway supplies existing paths, locks, audit/config persistence, and
    narrow approval callbacks through typed ports. This owner keeps the
    project-chat lock binding and Unity restore hooks that belong to checkpoint
    lifecycle, including the per-project archive locks and maintenance coordination.
    """

    __slots__ = (
        "_archive_validation_cache",
        "_checkpoint_entry_cache",
        "_checkpoint_cache_lock",
        "_checkpoint_project_root_resolver",
        "_project_lifecycle_receipts_dir_resolver",
        "_checkpoint_restore_handler",
        "_checkpoint_restore_prepare_handler",
        "_ports",
        "_project_chat_checkpoint_lock",
        "_scene_precision_rollback_handler",
        "shell_operation_stop_handler",
        "_archive_scope_condition",
        "_archive_scope_local",
        "_archive_scope_active",
        "_archive_scope_maintenance",
        "_project_storage_locks",
        "_archive_prune_lock",
        "_archive_prune_timer",
        "_archive_prune_closed",
        "_archive_prune_pending",
        "_archive_prune_initialized",
        "_archive_prune_store_dir",
        "_archive_prune_baselines",
        "_active_checkpoint_ids",
        "_apply_recovery_reader",
    )

    def __init__(self, ports: CheckpointRecoveryPorts) -> None:
        self._ports = ports
        # Cache entries are bounded and tied to both archive identity and
        # recovery metadata. A replaced archive or changed scope invalidates
        # the earlier verdict.
        self._archive_validation_cache: dict[tuple[str, int, int, str], tuple[bool, str]] = {}
        self._checkpoint_entry_cache: dict[str, Any] = {}
        self._checkpoint_cache_lock = Lock()
        self._project_chat_checkpoint_lock = ports.project_chat_checkpoint_lock
        self._checkpoint_project_root_resolver: Callable[[], str] | None = None
        self._project_lifecycle_receipts_dir_resolver: Callable[[], Path] | None = None
        self._checkpoint_restore_prepare_handler: Callable[..., dict[str, Any]] | None = None
        self._checkpoint_restore_handler: Callable[[Path, dict[str, Any]], dict[str, Any]] | None = None
        self._scene_precision_rollback_handler: Callable[[Path, dict[str, Any]], dict[str, Any]] | None = None
        self.shell_operation_stop_handler: Callable[[str], bool] | None = None
        self._archive_scope_condition = Condition()
        self._archive_scope_local = local()
        self._archive_scope_active = 0
        self._archive_scope_maintenance = False
        self._project_storage_locks: dict[str, RLock] = {}
        self._archive_prune_lock = Lock()
        self._archive_prune_timer: Timer | None = None
        self._archive_prune_closed = False
        self._archive_prune_pending = False
        self._archive_prune_initialized = False
        self._archive_prune_store_dir = ""
        self._archive_prune_baselines: dict[str, int] | None = None
        self._active_checkpoint_ids: set[str] = set()
        self._apply_recovery_reader = StatCachedApplyRecoveryReader()

    def is_checkpoint_active(self, checkpoint_id: str) -> bool:
        """A pending ledger row survives a crash. A live write belongs to this process."""
        with self._ports.state.checkpoint_storage_lock:
            return checkpoint_id in self._active_checkpoint_ids

    def release_checkpoint(self, checkpoint_id: str) -> None:
        with self._ports.state.checkpoint_storage_lock:
            self._active_checkpoint_ids.discard(checkpoint_id)

    @property
    def checkpoint_log_path(self) -> Path:
        return self._ports.checkpoint_log_path()

    @property
    def adjustment_checkpoint_log_path(self) -> Path:
        return self._ports.adjustment_checkpoint_log_path()

    @property
    def apply_recovery_log_path(self) -> Path:
        return self._ports.apply_recovery_log_path()

    @property
    def checkpoint_store_dir(self) -> Path:
        return self._ports.checkpoint_store_dir()

    @property
    def default_checkpoint_store_dir(self) -> Path:
        return self._ports.default_checkpoint_store_dir()

    @contextmanager
    def project_storage_scope(self, project_root: str | Path | None, *, write: bool = True) -> Iterator[None]:
        """Serialize project archive writes and let captured archives be read concurrently."""
        if not project_root and write:
            with self._ports.state.checkpoint_storage_lock:
                yield
            return

        key = project_root_key(project_root) if project_root else ""
        if getattr(self._archive_scope_local, "project", None) == key:
            yield
            return

        condition = self._archive_scope_condition
        with condition:
            condition.wait_for(lambda: not self._archive_scope_maintenance)
            lock = self._project_storage_locks.setdefault(key, RLock()) if write else nullcontext()
            self._archive_scope_active += 1
        try:
            with lock:
                old_project = getattr(self._archive_scope_local, "project", None)
                if write:
                    self._archive_scope_local.project = key
                try:
                    yield
                finally:
                    self._archive_scope_local.project = old_project
        finally:
            with condition:
                self._archive_scope_active -= 1
                condition.notify_all()

    @contextmanager
    def _storage_maintenance(self) -> Iterator[None]:
        """Global archive maintenance waits for project I/O without owning the ledger lock."""
        condition = self._archive_scope_condition
        with condition:
            condition.wait_for(lambda: not self._archive_scope_maintenance and self._archive_scope_active == 0)
            self._archive_scope_maintenance = True
        try:
            with self._ports.state.checkpoint_storage_lock:
                yield
        finally:
            with condition:
                self._archive_scope_maintenance = False
                condition.notify_all()

    def _checkpoint_storage_scope(self, params: dict[str, Any], *, write: bool = True) -> AbstractContextManager[object]:
        checkpoint_id = str(params.get("checkpoint_id") or params.get("checkpointId") or "").strip()
        checkpoint = self._load_checkpoint(checkpoint_id)
        root = (checkpoint or {}).get("projectRoot")
        return self.project_storage_scope(root, write=write or not root)

    @contextmanager
    def _scan_mutation(self, project_root: Any, reason: str) -> Iterator[None]:
        root = str(project_root or "").strip()
        callback = self._ports.invalidate_scan_results
        callback(root, f"{reason}:starting")
        try:
            yield
        finally:
            callback(root, f"{reason}:finished")

    @property
    def project_chat_checkpoint_lock(self) -> AbstractContextManager[object]:
        return self._project_chat_checkpoint_lock

    def bind_project_chat_checkpoint_lock(self, lock: AbstractContextManager[object]) -> None:
        if lock is None or not hasattr(lock, "__enter__") or not hasattr(lock, "__exit__"):
            raise ValueError("project chat checkpoint lock must be a context manager")
        self._project_chat_checkpoint_lock = lock

    @property
    def checkpoint_project_root_resolver(self) -> Callable[[], str] | None:
        return self._checkpoint_project_root_resolver

    @checkpoint_project_root_resolver.setter
    def checkpoint_project_root_resolver(self, callback: Callable[[], str] | None) -> None:
        self._checkpoint_project_root_resolver = callback

    @property
    def project_lifecycle_receipts_dir_resolver(self) -> Callable[[], Path] | None:
        return self._project_lifecycle_receipts_dir_resolver

    @project_lifecycle_receipts_dir_resolver.setter
    def project_lifecycle_receipts_dir_resolver(self, callback: Callable[[], Path] | None) -> None:
        self._project_lifecycle_receipts_dir_resolver = callback

    def _project_lifecycle_receipts_dir(self) -> Path:
        if self._project_lifecycle_receipts_dir_resolver is not None:
            return Path(self._project_lifecycle_receipts_dir_resolver())
        return self._ports.audit_dir().parent / "project-lifecycle-receipts"

    @staticmethod
    def _parse_iso_timestamp(value: Any) -> datetime | None:
        text = str(value or "").strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed

    def _project_instance_boundary(
        self, project_root: str, cache: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        key = normalize_filesystem_path(project_root) if project_root else ""
        if not key:
            return {
                "dir_exists": False,
                "live_receipt_id": "",
                "live_created_at": None,
                "latest_deleted_at": None,
                "retired_receipt_ids": set(),
            }
        if cache is not None and key in cache:
            return cache[key]
        target = Path(project_root)
        dir_exists = target.is_dir()
        live_receipt_id, live_created_str = read_project_creation_marker(target) if dir_exists else ("", "")
        live_created_at = self._parse_iso_timestamp(live_created_str)
        latest_deleted_at: datetime | None = None
        retired_receipt_ids: set[str] = set()
        receipts_dir = self._project_lifecycle_receipts_dir()
        if receipts_dir.is_dir():
            for receipt_file in receipts_dir.glob("*.json"):
                try:
                    payload = json.loads(receipt_file.read_text(encoding="utf-8-sig"))
                except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
                    continue
                if not isinstance(payload, dict) or payload.get("schema") != PROJECT_LIFECYCLE_RECEIPT_SCHEMA:
                    continue
                receipt_path = str(payload.get("projectPath") or "").strip()
                if not receipt_path or normalize_filesystem_path(receipt_path) != key:
                    continue
                kind = str(payload.get("kind") or "")
                status = str(payload.get("status") or "")
                if kind == "delete_project" and status == "completed":
                    deleted_at = self._parse_iso_timestamp(payload.get("deletedAt"))
                    if deleted_at is not None and (latest_deleted_at is None or deleted_at > latest_deleted_at):
                        latest_deleted_at = deleted_at
                elif kind == "create_project" and status == "rolled_back":
                    rid = str(payload.get("receiptId") or "").strip()
                    if rid:
                        retired_receipt_ids.add(rid)
                    rolled_back_at = self._parse_iso_timestamp(payload.get("rolledBackAt"))
                    if rolled_back_at is not None and (latest_deleted_at is None or rolled_back_at > latest_deleted_at):
                        latest_deleted_at = rolled_back_at
        boundary = {
            "dir_exists": dir_exists,
            "live_receipt_id": live_receipt_id,
            "live_created_at": live_created_at,
            "latest_deleted_at": latest_deleted_at,
            "retired_receipt_ids": retired_receipt_ids,
        }
        if cache is not None:
            cache[key] = boundary
        return boundary

    def _record_belongs_to_current_project(
        self,
        record: Mapping[str, Any],
        *,
        project_root: str = "",
        boundary_cache: dict[str, dict[str, Any]] | None = None,
    ) -> tuple[bool, str]:
        owner = str(project_root or record.get("projectRoot") or "").strip()
        if not owner:
            return True, ""
        boundary = self._project_instance_boundary(owner, boundary_cache)
        rec_receipt_id = str(record.get("projectReceiptId") or "").strip()
        rec_created_at = self._parse_iso_timestamp(record.get("createdAt"))
        if rec_receipt_id and rec_receipt_id in boundary["retired_receipt_ids"]:
            return False, "project_deleted_or_replaced"
        live_receipt_id = boundary["live_receipt_id"]
        if live_receipt_id:
            if rec_receipt_id:
                if rec_receipt_id == live_receipt_id:
                    return True, ""
                return False, "project_instance_mismatch"
            if (
                rec_created_at is not None
                and boundary["live_created_at"] is not None
                and rec_created_at < boundary["live_created_at"]
            ):
                return False, "project_instance_mismatch"
        elif boundary["dir_exists"] and rec_receipt_id:
            return False, "project_instance_mismatch"
        latest_deleted_at = boundary["latest_deleted_at"]
        if latest_deleted_at is not None and rec_created_at is not None and rec_created_at <= latest_deleted_at:
            return False, "project_deleted_or_replaced"
        return True, ""

    @property
    def checkpoint_restore_prepare_handler(self) -> Callable[..., dict[str, Any]] | None:
        return self._checkpoint_restore_prepare_handler

    @checkpoint_restore_prepare_handler.setter
    def checkpoint_restore_prepare_handler(self, callback: Callable[..., dict[str, Any]] | None) -> None:
        self._checkpoint_restore_prepare_handler = callback

    @property
    def checkpoint_restore_handler(self) -> Callable[[Path, dict[str, Any]], dict[str, Any]] | None:
        return self._checkpoint_restore_handler

    @checkpoint_restore_handler.setter
    def checkpoint_restore_handler(
        self, callback: Callable[[Path, dict[str, Any]], dict[str, Any]] | None
    ) -> None:
        self._checkpoint_restore_handler = callback

    @property
    def scene_precision_rollback_handler(self) -> Callable[[Path, dict[str, Any]], dict[str, Any]] | None:
        return self._scene_precision_rollback_handler

    @scene_precision_rollback_handler.setter
    def scene_precision_rollback_handler(
        self, callback: Callable[[Path, dict[str, Any]], dict[str, Any]] | None
    ) -> None:
        self._scene_precision_rollback_handler = callback

    def list_checkpoints(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        with self.project_storage_scope(None, write=False):
            return self._list_checkpoints_locked(params)

    def inspect_checkpoint_storage(self) -> dict[str, Any]:
        """Inspect checkpoint persistence without mutating it.

        Doctor uses this instead of ``list_checkpoints`` because the normal
        projection intentionally skips malformed JSONL rows.  The response is
        deliberately path-free; local paths and malformed row contents belong
        in the local quarantine evidence, never in diagnostics/UI payloads.
        """

        with self._ports.state.checkpoint_storage_lock:
            return self._inspect_checkpoint_storage_locked()

    def _inspect_checkpoint_storage_locked(self) -> dict[str, Any]:
        store_dir = self._ports.checkpoint_store_dir()
        log_path = self._ports.checkpoint_log_path()
        issues: list[str] = []

        try:
            if store_dir.exists():
                if _path_is_link_like(store_dir) or not store_dir.is_dir():
                    issues.append("unsafe_store_directory")
            else:
                issues.append("missing_store_directory")
        except OSError:
            issues.append("unreadable_store_directory")

        raw = b""
        valid_count = 0
        invalid_count = 0
        unknown_schema_count = 0
        if log_path.exists():
            try:
                if _path_is_link_like(log_path) or not log_path.is_file():
                    issues.append("unsafe_checkpoint_log")
                else:
                    raw = log_path.read_bytes()
                    for index, raw_line in enumerate(_split_lf_jsonl_lines(raw)):
                        if not raw_line.strip():
                            continue
                        try:
                            payload = _load_strict_json(raw_line.decode("utf-8-sig" if index == 0 else "utf-8"))
                        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                            invalid_count += 1
                            continue
                        state = _checkpoint_record_state(payload)
                        if state == "valid":
                            valid_count += 1
                        elif state == "unknown_schema":
                            unknown_schema_count += 1
                        else:
                            invalid_count += 1
            except OSError:
                issues.append("unreadable_checkpoint_log")
        if invalid_count:
            issues.append("malformed_checkpoint_rows")
        if unknown_schema_count:
            issues.append("unknown_checkpoint_schema")

        status = "error" if any(
            issue in {"unsafe_store_directory", "unreadable_store_directory", "unsafe_checkpoint_log", "unreadable_checkpoint_log"}
            for issue in issues
        ) else "warning" if issues else "ok"
        return {
            "ok": status != "error",
            "schema": "vrcforge.checkpoint_storage.inspect.v1",
            "status": status,
            "issues": issues,
            "storeDirectoryExists": store_dir.is_dir() if store_dir.exists() else False,
            "logExists": log_path.is_file() if log_path.exists() else False,
            "validRowCount": valid_count,
            "invalidRowCount": invalid_count,
            "unknownSchemaCount": unknown_schema_count,
            "snapshot": hashlib.sha256(raw).hexdigest(),
            "fixable": not any(issue.startswith("unsafe_") or issue.startswith("unreadable_") for issue in issues),
        }

    def repair_checkpoint_storage(self, *, expected_snapshot: str = "") -> dict[str, Any]:
        """Repair app-owned checkpoint persistence under its consistency lock.

        Missing directories are recreated.  Malformed rows are copied to a
        content-addressed quarantine sidecar before the valid JSONL projection
        is atomically rewritten.  Nothing is deleted and a stale inspection
        snapshot fails closed.
        """

        with self._storage_maintenance():
            before = self._inspect_checkpoint_storage_locked()
            if expected_snapshot and not hmac.compare_digest(str(before["snapshot"]), str(expected_snapshot)):
                return {
                    "ok": False,
                    "schema": "vrcforge.checkpoint_storage.repair.v1",
                    "status": "busy",
                    "changed": False,
                    "reason": "snapshot_changed",
                    "before": before,
                    "after": before,
                }
            if not before.get("fixable"):
                return {
                    "ok": False,
                    "schema": "vrcforge.checkpoint_storage.repair.v1",
                    "status": "needs_user_action",
                    "changed": False,
                    "reason": "unsafe_or_unreadable_storage",
                    "before": before,
                    "after": before,
                }

            changed = False
            store_dir = self._ports.checkpoint_store_dir()
            if not store_dir.exists():
                store_dir.mkdir(parents=True, exist_ok=False)
                fsync_directory_best_effort(store_dir.parent)
                changed = True

            log_path = self._ports.checkpoint_log_path()
            raw = log_path.read_bytes() if log_path.exists() else b""
            valid_lines: list[bytes] = []
            invalid_lines: list[bytes] = []
            for index, raw_line in enumerate(_split_lf_jsonl_lines(raw, keepends=True)):
                candidate = raw_line.rstrip(b"\r\n")
                if not candidate.strip():
                    valid_lines.append(raw_line)
                    continue
                try:
                    payload = _load_strict_json(candidate.decode("utf-8-sig" if index == 0 else "utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                    invalid_lines.append(raw_line)
                    continue
                if _checkpoint_record_state(payload) in {"valid", "unknown_schema"}:
                    valid_lines.append(raw_line)
                else:
                    invalid_lines.append(raw_line)

            quarantine_id = ""
            if invalid_lines:
                invalid_bytes = b"".join(invalid_lines)
                quarantine_id = hashlib.sha256(invalid_bytes).hexdigest()[:16]
                quarantine_dir = self._ports.audit_dir() / "quarantine"
                quarantine_dir.mkdir(parents=True, exist_ok=True)
                quarantine_path = quarantine_dir / f"checkpoints.invalid.{quarantine_id}.jsonl"
                if os.path.lexists(quarantine_path):
                    if (
                        _path_is_link_like(quarantine_path)
                        or not quarantine_path.is_file()
                        or quarantine_path.read_bytes() != invalid_bytes
                    ):
                        return {
                            "ok": False,
                            "schema": "vrcforge.checkpoint_storage.repair.v1",
                            "status": "conflict",
                            "changed": changed,
                            "reason": "quarantine_collision",
                            "quarantineId": quarantine_id,
                            "before": before,
                            "after": self._inspect_checkpoint_storage_locked(),
                        }
                else:
                    temporary = quarantine_path.with_name(f".{quarantine_path.name}.{secrets.token_hex(8)}.tmp")
                    with temporary.open("xb") as handle:
                        handle.write(invalid_bytes)
                        flush_and_fsync(handle)
                    temporary.replace(quarantine_path)
                    fsync_directory_best_effort(quarantine_dir)
                    if _path_is_link_like(quarantine_path) or quarantine_path.read_bytes() != invalid_bytes:
                        return {
                            "ok": False,
                            "schema": "vrcforge.checkpoint_storage.repair.v1",
                            "status": "conflict",
                            "changed": changed,
                            "reason": "quarantine_verification_failed",
                            "quarantineId": quarantine_id,
                            "before": before,
                            "after": self._inspect_checkpoint_storage_locked(),
                        }

                repaired_bytes = b"".join(valid_lines)
                if repaired_bytes and not repaired_bytes.endswith((b"\n", b"\r")):
                    repaired_bytes += b"\n"
                temporary = log_path.with_name(f".{log_path.name}.{secrets.token_hex(8)}.tmp")
                log_path.parent.mkdir(parents=True, exist_ok=True)
                with temporary.open("xb") as handle:
                    handle.write(repaired_bytes)
                    flush_and_fsync(handle)
                temporary.replace(log_path)
                self._invalidate_checkpoint_log_cache()
                fsync_directory_best_effort(log_path.parent)
                changed = True

            if changed:
                self._archive_prune_baselines = None
            after = self._inspect_checkpoint_storage_locked()
            after_ok = after.get("status") == "ok"
            return {
                "ok": after_ok,
                "schema": "vrcforge.checkpoint_storage.repair.v1",
                "status": "repaired" if changed and after_ok else "healthy" if after_ok else "needs_user_action",
                "changed": changed,
                "quarantineId": quarantine_id,
                "before": before,
                "after": after,
            }

    def _list_checkpoints_locked(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = params or {}
        limit = max(1, min(int(params.get("limit") or 50), 500))
        project_filter = str(params.get("project_root") or params.get("projectRoot") or "").strip()
        raw_entries = (
            self._read_checkpoint_entries(limit=None, project_root=project_filter)
            if project_filter else self._read_checkpoint_entries(limit=None)
        )
        boundary_cache: dict[str, dict[str, Any]] = {}
        entries: list[dict[str, Any]] = []
        for entry in raw_entries:
            if self._record_belongs_to_current_project(entry, boundary_cache=boundary_cache)[0]:
                entries.append(entry)
                if len(entries) >= limit:
                    break
        projected: list[dict[str, Any]] = []
        for entry in entries:
            metadata = self._checkpoint_archive_metadata_available(entry)
            projected.append(entry if metadata.get("ok") else ensure_dict(metadata.get("checkpoint")))
        return {"ok": True, "checkpoints": projected, "count": len(projected)}

    def checkpoint_archive_usage(self, config: AgentGatewayConfig | None = None) -> dict[str, Any]:
        with self._ports.state.checkpoint_storage_lock:
            return self._checkpoint_archive_usage_locked(config)

    def checkpoint_archive_usage_summary(self) -> dict[str, Any]:
        """Measure quota and, if exceeded, the bytes exempt from automatic cleanup."""
        with self._ports.state.checkpoint_storage_lock:
            return self._checkpoint_archive_quota(self._ports.ensure_config(), self._checkpoint_archive_files())

    def checkpoint_storage_baseline(self) -> dict[str, Any]:
        """Measure ZIP storage metadata without changing checkpoint behavior."""

        with self._ports.state.checkpoint_storage_lock:
            return measure_checkpoint_storage(
                self._ports.checkpoint_store_dir(),
                self._ports.checkpoint_log_path(),
            )

    def checkpoint_duplicate_verification(
        self,
        max_read_bytes: int,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        """Verify duplicate candidates with bounded, cancellable streaming reads."""

        with self._ports.state.checkpoint_storage_lock:
            return verify_duplicate_candidates(
                self._ports.checkpoint_store_dir(),
                max_read_bytes=max_read_bytes,
                cancel_check=cancel_check,
            )

    def _checkpoint_archive_quota(
        self, config: AgentGatewayConfig, archives: list[dict[str, Any]], protected_ids: set[str] | None = None,
        retained: set[str] | None = None,
    ) -> dict[str, Any]:
        total_bytes = sum(item["sizeBytes"] for item in archives)
        total_bytes += sum(obj.stat().st_size for obj in snapshot_lifecycle.unreachable(self.checkpoint_store_dir, archives) if obj.is_file())
        max_size_mb = normalize_checkpoint_archive_max_size_mb(config.checkpoint_archive_max_size_mb)
        limit = max_size_mb * CHECKPOINT_ARCHIVE_BYTES_PER_MB
        # A lightweight summary below the physical limit needs no ledger lookup.
        if limit and total_bytes > limit and protected_ids is None:
            records = snapshot_lifecycle.latest_records(self)
            retained = snapshot_lifecycle.retained_ids(archives, records, self._active_checkpoint_ids)
            protected_ids = (snapshot_lifecycle.recovery_ids(self, records)
                             | self._original_archive_dependents(archives, records).keys()
                             | retained)
        baseline = snapshot_lifecycle.retained_bytes(archives, retained) if retained else 0
        excess_bytes = max(0, total_bytes - baseline - limit) if limit else 0
        return {
            "ok": True,
            "directory": str(self._ports.checkpoint_store_dir()),
            "defaultDirectory": str(self._ports.default_checkpoint_store_dir()),
            "relocated": bool(config.checkpoint_archive_dir),
            "sizeBytes": total_bytes,
            "sizeMb": round(total_bytes / CHECKPOINT_ARCHIVE_BYTES_PER_MB, 2),
            "archiveCount": len(archives),
            "maxSizeMb": max_size_mb,
            "limitEnabled": max_size_mb > 0,
            "overLimit": excess_bytes > 0,
            "overLimitBytes": excess_bytes,
            **({"baselineBytes": baseline, "budgetedBytes": total_bytes - baseline,
                "protectedSizeBytes": snapshot_lifecycle.retained_bytes(archives, protected_ids)}
               if protected_ids is not None else {}),
        }

    def _checkpoint_archive_usage_locked(self, config: AgentGatewayConfig | None = None) -> dict[str, Any]:
        config = config or self._ports.ensure_config()
        archives = self._checkpoint_archive_files()
        records = snapshot_lifecycle.latest_records(self)
        recovery_ids = snapshot_lifecycle.recovery_ids(self, records)
        original_ids = self._original_archive_dependents(archives, records).keys()
        retained = snapshot_lifecycle.retained_ids(archives, records, self._active_checkpoint_ids)
        protected_ids = recovery_ids | original_ids | retained
        labels = self._checkpoint_archive_labels()
        items = [
            {
                "checkpointId": item["checkpointId"],
                "path": str(item["path"]),
                "sizeBytes": item["sizeBytes"],
                "sizeMb": round(item["sizeBytes"] / CHECKPOINT_ARCHIVE_BYTES_PER_MB, 2),
                "modifiedAt": item["modifiedAt"],
                "protected": item["checkpointId"] in recovery_ids or item["checkpointId"] in original_ids,
                "autoCleanupProtected": item["checkpointId"] in protected_ids,
                "protectionReason": ("active_write" if item["checkpointId"] in self._active_checkpoint_ids else
                                     "active_recovery" if item["checkpointId"] in recovery_ids else
                                     "operation_original" if item["checkpointId"] in original_ids else
                                     "project_baseline" if item["checkpointId"] in retained else ""),
                "label": labels.get(item["checkpointId"], ""),
            }
            for item in sorted(archives, key=lambda x: x["modifiedAt"], reverse=True)
        ]
        return {
            **self._checkpoint_archive_quota(config, archives, protected_ids, retained),
            "schema": "vrcforge.checkpoint_archive_storage.v2",
            "protectedCount": sum(1 for item in items if item["protected"]),
            "autoCleanupProtectedCount": len(protected_ids),
            "archives": items[:500],
            **self._checkpoint_archive_cleanup_history(),
        }

    def _checkpoint_archive_cleanup_history(self) -> dict[str, Any]:
        path = self._ports.audit_dir() / "checkpoint-archive-cleanup.jsonl"
        recent = []
        try:
            with path.open(encoding="utf-8") as handle:
                lines = deque(handle, maxlen=5)
        except FileNotFoundError:
            lines = ()
        except OSError as exc:
            return {"cleanupLogPath": str(path), "cleanupLogError": str(exc)}
        for line in reversed(lines):
            try:
                recent.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return {"cleanupLogPath": str(path), "recentAutoCleanup": recent}

    def _record_checkpoint_archive_cleanup(self, *, max_size_mb: int, deleted: list[dict[str, Any]]) -> None:
        path = self._ports.audit_dir() / "checkpoint-archive-cleanup.jsonl"
        record = {"deletedAt": utc_now_iso(), "maxSizeMb": max_size_mb, "deleted": deleted}
        path.parent.mkdir(parents=True, exist_ok=True)
        self._ports.ensure_jsonl_append_boundary_locked(path)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            flush_and_fsync(handle)

    def _checkpoint_archive_labels(self) -> dict[str, str]:
        """checkpointId -> 简短标签，便于前端列表辨认存档来源。"""
        labels: dict[str, str] = {}
        for entry in self._read_checkpoint_entries(limit=None):
            cid = str(entry.get("id") or "").strip()
            if not cid or cid in labels:
                continue
            label = str(
                entry.get("targetTool")
                or entry.get("reason")
                or entry.get("strategy")
                or ""
            ).strip()
            created = str(entry.get("createdAt") or "").strip()
            labels[cid] = (f"{label} · {created}" if label and created else label or created)
        return labels

    def delete_checkpoint_archives(self, checkpoint_ids: Any) -> dict[str, Any]:
        with self._storage_maintenance(), self._ports.state.apply_recovery_ledger_lock:
            result = snapshot_lifecycle.delete_archives(self, checkpoint_ids)
            if result.get("deletedCount"):
                self._archive_prune_baselines = None
            return result

    def relocate_checkpoint_archives(self, target_directory: Any) -> dict[str, Any]:
        with self._storage_maintenance(), self._ports.state.apply_recovery_ledger_lock:
            return self._relocate_checkpoint_archives_locked(target_directory)

    def _relocate_checkpoint_archives_locked(self, target_directory: Any) -> dict[str, Any]:
        """Copy archives and shared objects together. Switch the ledger and config before cleanup."""
        config = self._ports.ensure_config()
        raw = normalize_checkpoint_archive_dir(target_directory)
        if not raw:
            return {"ok": False, "code": "directory_required", "error": "checkpoint archive directory required"}
        new_dir = Path(raw)
        if not new_dir.is_absolute():
            return {"ok": False, "code": "not_absolute", "error": "directory must be an absolute path"}
        current_dir = self._ports.checkpoint_store_dir()
        try:
            current_resolved = current_dir.resolve()
        except OSError:
            current_resolved = current_dir
        try:
            new_resolved = new_dir.resolve()
        except OSError:
            new_resolved = new_dir
        if new_resolved == current_resolved:
            # 目录没变，仅确保配置持久化。
            config.checkpoint_archive_dir = str(new_resolved)
            self._ports.save_config(config)
            usage = self.checkpoint_archive_usage(config)
            return {
                "ok": True,
                "schema": "vrcforge.checkpoint_archive_relocate.v1",
                "unchanged": True,
                "directory": str(self._ports.checkpoint_store_dir()),
                "copiedCount": 0,
                "rewrittenCount": 0,
                "removedOldCount": 0,
                "sizeBytes": usage["sizeBytes"],
                "archiveCount": usage["archiveCount"],
            }
        # 禁止新旧目录互相嵌套，否则复制/删除会自噬。
        if current_resolved in new_resolved.parents or new_resolved in current_resolved.parents:
            return {"ok": False, "code": "nested", "error": "new directory must not nest with the current one"}
        # Only a recovery that uses an archive being moved can lose its rollback path.
        archives = [path for path in current_dir.rglob("*.zip") if path.is_file()]
        if archives:
            protected = self._active_checkpoint_ids | self._recovery_checkpoint_archive_ids()
            if any(path.stem in protected for path in archives):
                return {
                    "ok": False,
                    "code": "active_recovery",
                    "error": "an apply rollback is still pending; resolve it before relocating",
                }
        try:
            new_resolved.mkdir(parents=True, exist_ok=True)
            # The entire destination becomes subject to checkpoint retention, including
            # any unrelated ZIPs already there. Never merge stores or overwrite a file.
            if any(new_resolved.iterdir()):
                return {"ok": False, "code": "destination_not_empty", "error": "Archive folder is not empty."}
        except OSError as exc:
            return {"ok": False, "code": "mkdir_failed", "error": str(exc)}

        copied = len(archives)
        id_to_new_path = {src.stem: str(new_resolved / src.relative_to(current_dir)) for src in archives}
        try:
            with snapshot_lifecycle.staged_relocation(current_dir, new_resolved, archives) as buckets:
                rewritten = self._rewrite_checkpoint_archive_paths(id_to_new_path)
                config.checkpoint_archive_dir = str(new_resolved)
                try:
                    self._ports.save_config(config)
                except Exception:
                    if rewritten:
                        self._rewrite_checkpoint_archive_paths({src.stem: str(src) for src in archives})
                    raise
        except (OSError, ValueError) as exc:
            self._ports.append_audit(
                {"event": "checkpoint_archive_relocate_copy_failed", "path": str(new_resolved), "error": str(exc)}
            )
            return {"ok": False, "code": "copy_failed", "error": str(exc)}
        self._archive_prune_baselines = None
        self._archive_prune_store_dir = ""

        # Only retire original files after both the ledger and the directory have been saved.
        removed_old = 0
        if current_dir.is_dir():
            for src in archives:
                try:
                    # A file can have been replaced at the original name while copying the store.
                    dest = new_resolved / src.relative_to(current_dir)
                    with src.open("rb") as original, dest.open("rb") as saved:
                        if hashlib.file_digest(original, "sha256").digest() != hashlib.file_digest(saved, "sha256").digest():
                            continue
                    src.unlink()
                    removed_old += 1
                    self._remove_old_relocate_parents(src.parent, current_resolved)
                except OSError:
                    continue
            snapshot_lifecycle.sweep(current_dir, snapshot_lifecycle.archive_files(current_dir), lambda: False)
            for bucket in buckets:
                self._remove_old_relocate_parents(bucket, current_resolved)
            try:
                if not any(current_dir.iterdir()):
                    current_dir.rmdir()
            except OSError:
                pass

        self._ports.append_audit(
            {
                "event": "checkpoint_archive_relocated",
                "from": str(current_resolved),
                "to": str(new_resolved),
                "copiedCount": copied,
                "rewrittenCount": rewritten,
                "removedOldCount": removed_old,
            }
        )
        usage = self.checkpoint_archive_usage(config)
        return {
            "ok": True,
            "schema": "vrcforge.checkpoint_archive_relocate.v1",
            "directory": str(self._ports.checkpoint_store_dir()),
            "from": str(current_resolved),
            "to": str(new_resolved),
            "copiedCount": copied,
            "rewrittenCount": rewritten,
            "removedOldCount": removed_old,
            "sizeBytes": usage["sizeBytes"],
            "archiveCount": usage["archiveCount"],
        }

    def _rewrite_checkpoint_archive_paths(self, id_to_new_path: dict[str, str]) -> int:
        """按 checkpointId 把 checkpoints.jsonl 里命中的 archivePath 改写成新路径。"""
        if not id_to_new_path:
            return 0
        path = self._ports.checkpoint_log_path()
        if not path.exists():
            return 0
        lines = path.read_text(encoding="utf-8").splitlines()
        out: list[str] = []
        changed = 0
        for line in lines:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                out.append(line)
                continue
            if isinstance(record, dict):
                stored = record.get("archivePath")
                if isinstance(stored, str) and stored:
                    cid = str(record.get("id") or Path(stored).stem)
                    new_path = id_to_new_path.get(cid)
                    if new_path and new_path != stored:
                        record["archivePath"] = new_path
                        changed += 1
                        out.append(json.dumps(record, ensure_ascii=False))
                        continue
            out.append(line)
        if changed:
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_text("\n".join(out) + "\n", encoding="utf-8")
            replace_with_retry(tmp, path)
            self._invalidate_checkpoint_log_cache()
        return changed

    def _remove_old_relocate_parents(self, start: Path, root: Path) -> None:
        current = start
        while True:
            try:
                resolved = current.resolve()
            except OSError:
                break
            if resolved == root or root not in resolved.parents:
                break
            try:
                if any(current.iterdir()):
                    break
                current.rmdir()
            except OSError:
                break
            current = current.parent

    def schedule_archive_prune(self) -> None:
        """Coalesce storage maintenance outside the write/request critical path."""
        if not normalize_checkpoint_archive_max_size_mb(self._ports.ensure_config().checkpoint_archive_max_size_mb):
            return
        with self._archive_prune_lock:
            if self._archive_prune_closed:
                return
            self._archive_prune_pending = True
            if self._archive_prune_timer is not None:
                return
            timer = Timer(0.25, self._run_archive_prune)
            timer.name = "vrcforge-checkpoint-prune"
            timer.daemon = True
            self._archive_prune_timer = timer
            timer.start()

    def _record_full_snapshot_baseline(self, project_key: str, baseline_bytes: int) -> None:
        baselines = self._archive_prune_baselines
        norm_dir = os.path.normcase(str(self._ports.checkpoint_store_dir()))
        if baselines is not None and self._archive_prune_store_dir == norm_dir:
            self._archive_prune_baselines = {**baselines, project_key: baseline_bytes}

    def _run_archive_prune(self) -> None:
        with self._archive_prune_lock:
            if self._archive_prune_closed:
                return
            self._archive_prune_pending = False
        try:
            # A full prune opens every archive while all project writes wait. After the
            # first scan on startup, repeat it only when the store can exceed its budget.
            limit = normalize_checkpoint_archive_max_size_mb(self._ports.ensure_config().checkpoint_archive_max_size_mb)
            if limit <= 0:
                return
            store_dir = self._ports.checkpoint_store_dir()
            norm_dir = os.path.normcase(str(store_dir))
            run_full = not self._archive_prune_initialized or self._archive_prune_store_dir != norm_dir
            if not run_full:
                total = snapshot_lifecycle.stored_bytes(store_dir)
                limit_bytes = limit * snapshot_lifecycle.MB
                if total <= limit_bytes:
                    return
                baselines = self._archive_prune_baselines
                if baselines is not None and total <= limit_bytes + sum(baselines.values()):
                    return
            self.prune_checkpoint_archives(headroom=True)
        except OSError as exc:
            self._ports.append_audit({"event": "checkpoint_archive_prune_failed", "error": str(exc)})
        finally:
            with self._archive_prune_lock:
                self._archive_prune_timer = None
                rerun = self._archive_prune_pending and not self._archive_prune_closed
            if rerun:
                self.schedule_archive_prune()

    def start_archive_maintenance(self) -> None:
        with self._archive_prune_lock:
            self._archive_prune_closed = False
        self.schedule_archive_prune()

    def stop_archive_maintenance(self) -> None:
        with self._archive_prune_lock:
            self._archive_prune_closed = True
            self._archive_prune_pending = False
            timer = self._archive_prune_timer
        if timer is not None:
            timer.cancel()
            timer.join()
            with self._archive_prune_lock:
                if self._archive_prune_timer is timer:
                    self._archive_prune_timer = None

    def prune_checkpoint_archives(
        self,
        max_size_mb: int | None = None,
        *,
        protected_checkpoint_ids: set[str] | None = None,
        headroom: bool = False,
    ) -> dict[str, Any]:
        with self._storage_maintenance(), self._ports.state.apply_recovery_ledger_lock:
            baselines: dict[str, int] = {}
            result = snapshot_lifecycle.prune_archives(
                self, max_size_mb, protected_checkpoint_ids=protected_checkpoint_ids,
                headroom=headroom, baselines_out=baselines,
            )
            if result.get("limitEnabled"):
                self._archive_prune_initialized = True
                self._archive_prune_store_dir = os.path.normcase(str(self._ports.checkpoint_store_dir()))
                self._archive_prune_baselines = baselines
            else:
                self._archive_prune_baselines = None
            return result

    @staticmethod
    def _project_visible_apply_recoveries(recoveries: list[dict[str, Any]], project_root: str) -> list[dict[str, Any]]:
        # Old recovery rows have no project owner. Keep them discoverable
        # without assigning them to the viewed project or changing restore scope.
        expected = normalize_filesystem_path(project_root) if project_root else ""
        return [
            item for item in recoveries
            if not (owner := str(item.get("projectRoot") or "").strip())
            or normalize_filesystem_path(owner) == expected
        ]

    def list_interrupted_apply_recoveries(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = params or {}
        include_resolved = bool(params.get("includeResolved") or params.get("include_resolved"))
        limit = max(1, min(int(params.get("limit") or 50), 500))
        project_filter = str(params.get("project_root") or params.get("projectRoot") or "").strip()
        recoveries = self._coalesced_apply_recoveries(
            include_resolved=include_resolved,
            include_job_unavailable_current_project=not include_resolved,
        )
        if project_filter:
            recoveries = self._project_visible_apply_recoveries(recoveries, project_filter)
        active = [recovery for recovery in recoveries if self._recovery_is_unsettled(recovery)]
        total_count = len(recoveries)
        recoveries = recoveries[:limit]
        return {
            "ok": True,
            "schema": APPLY_RECOVERY_SCHEMA,
            "recoveries": recoveries,
            "count": len(recoveries),
            "totalCount": total_count,
            "hasMore": total_count > len(recoveries),
            "activeCount": len(active),
            "blockingWrites": False,
            "restoreTool": "vrcforge_restore_checkpoint",
            "resolveTool": "vrcforge_resolve_interrupted_apply_recovery",
        }

    def preview_interrupted_apply_recovery(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = params or {}
        recovery = self._select_apply_recovery(params, include_resolved=bool(params.get("includeResolved") or params.get("include_resolved")))
        if not recovery:
            return {"ok": False, "schema": APPLY_RECOVERY_SCHEMA, "error": "interrupted apply recovery was not found."}
        checkpoint_id = str(recovery.get("checkpointId") or recovery.get("checkpoint_id") or "").strip()
        checkpoint_params = {
            "checkpointId": checkpoint_id,
            **{
                key: params[key]
                for key in ("projectPath", "projectRoot", "executionTarget")
                if key in params
            },
        }
        checkpoint_preview = (
            self.preview_restore_checkpoint(checkpoint_params)
            if checkpoint_id
            else {"ok": False, "error": "recovery has no checkpointId."}
        )
        if checkpoint_preview.get("errorCode") == "checkpoint_ownership_unknown":
            # No after-state survived the interruption. Only preview a history replacement.
            checkpoint_preview = self.preview_restore_checkpoint({**checkpoint_params, "restoreMode": "history"})
        history = ensure_dict(checkpoint_preview.get("checkpoint")).get("restoreMode") == "history"
        payload = {
            "ok": True,
            "schema": APPLY_RECOVERY_SCHEMA,
            "recovery": recovery,
            "checkpointPreview": checkpoint_preview,
            "blockingWrites": False,
            "restoreRequest": {
                "targetTool": "vrcforge_restore_checkpoint",
                "arguments": {
                    "checkpointId": checkpoint_id,
                    "recoveryId": str(recovery.get("id") or ""),
                    **({"restoreMode": "history"} if history else {}),
                    "preview": False,
                },
            },
            "manualResolveRequest": {
                "targetTool": "vrcforge_resolve_interrupted_apply_recovery",
                "arguments": {"recoveryId": str(recovery.get("id") or ""), "preview": False},
            },
        }
        return payload

    def export_interrupted_apply_incident_bundle(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = params or {}
        recovery = self._select_apply_recovery(params, include_resolved=True)
        if not recovery:
            return {"ok": False, "schema": APPLY_RECOVERY_SCHEMA, "error": "interrupted apply recovery was not found."}
        preview = self.preview_interrupted_apply_recovery({"recoveryId": recovery.get("id"), "includeResolved": True})
        generated_at = utc_now_iso()
        bundle = {
            "schema": "vrcforge.interrupted_apply_incident_bundle.v1",
            "generatedAt": generated_at,
            "recovery": recovery,
            "preview": preview,
            "doctorRestoreDiagnostics": self.doctor_restore_diagnostics({
                "recoveryId": recovery.get("id"), "includeResolved": True,
            }),
            "recentAuditLogs": self._ports.recent_audit_logs(limit=80),
        }
        bundle_dir = self._ports.audit_dir() / "incident-bundles"
        filename = f"{recovery.get('id') or 'recovery'}-{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.json"
        bundle_path = bundle_dir / filename
        atomic_write_json(bundle_path, bundle)
        try:
            persisted = json.loads(bundle_path.read_text(encoding="utf-8")) == bundle
        except (OSError, ValueError):
            persisted = False
        if persisted:
            self._ports.append_audit({"event": "apply_recovery_incident_bundle_exported", "recoveryId": recovery.get("id"), "path": str(bundle_path)})
        return {
            "ok": persisted, "schema": bundle["schema"], "status": "written" if persisted else "failed",
            "path": str(bundle_path), "bundle": bundle, "recoveryId": recovery.get("id"),
            "summary": "Exported the interrupted write's local incident bundle." if persisted
                       else "The local incident bundle write could not be verified.",
            "commitState": "complete" if persisted else "unknown",
            "committed": True if persisted else None,
            "mutationStarted": True,
            "mutationApplied": True if persisted else None,
            "persistedReadback": persisted,
            "readback": {"path": str(bundle_path), "recoveryId": recovery.get("id"),
                         "generatedAt": generated_at, "verified": persisted},
            **({} if persisted else {"error": "The incident bundle could not be verified after writing.",
                                     "nextAction": "Inspect the local bundle at path before exporting another copy."}),
        }

    def resolve_interrupted_apply_recovery(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = params or {}
        recovery = self._select_apply_recovery(params, include_resolved=True)
        if not recovery:
            return {"ok": False, "schema": APPLY_RECOVERY_SCHEMA, "error": "interrupted apply recovery was not found."}
        if params.get("preview") is True:
            return {"ok": True, "schema": APPLY_RECOVERY_SCHEMA, "preview": True, "recovery": recovery}
        if not self._recovery_is_unsettled(recovery):
            return {"ok": True, "schema": APPLY_RECOVERY_SCHEMA, "status": "done", "changed": False,
                    "recovery": recovery, "readback": {"id": recovery["id"], "status": recovery["status"]}}
        resolution_note = str(
            params.get("note")
            or params.get("reason")
            or "Recovery was resolved from the supplied confirmation; no independent readback is asserted by this operation."
        ).strip()
        resolved = self._ports.approval.finish_apply_recovery(
            recovery,
            status="dismissed",
            resolution="confirmed_with_supplied_note",
            note=resolution_note,
        )
        observed = self._select_apply_recovery({"recoveryId": recovery["id"]}, include_resolved=True)
        verified = bool(observed and observed.get("status") == "dismissed"
                        and observed.get("resolution") == "confirmed_with_supplied_note")
        return {"ok": verified, "schema": APPLY_RECOVERY_SCHEMA, "status": "done" if verified else "partial",
                "committed": True, "persistedReadback": verified, "recovery": resolved,
                "readback": {"id": recovery["id"], "status": (observed or {}).get("status")},
                **({} if verified else {"error": "The recovery resolution could not be verified.",
                                        "nextAction": "Read the interrupted recovery record."})}

    def dismiss_apply_recovery_reminder(self, recovery_id: str, *, note: str = "") -> dict[str, Any] | None:
        """Dismiss only the UI reminder without approving, verifying, or pruning evidence."""
        recovery = self._select_apply_recovery({"recoveryId": recovery_id}, include_resolved=True)
        if not recovery:
            return None
        dismissed_at = utc_now_iso()
        update: dict[str, Any] = {
            "id": recovery["id"],
            "createdAt": recovery.get("createdAt"),
            "needsUserAttention": False,
            "reminderDismissed": True,
            "reminderDismissedAt": dismissed_at,
        }
        cleaned_note = str(note or "").strip()
        if cleaned_note:
            update["reminderDismissedNote"] = cleaned_note[:500]
        saved = self._append_apply_recovery_entry(update)
        merged = self._select_apply_recovery({"recoveryId": recovery["id"]}, include_resolved=True) or {
            **recovery,
            **(saved or {}),
            "needsUserAttention": False,
            "reminderDismissed": True,
            "reminderDismissedAt": dismissed_at,
        }
        self._ports.append_audit({
            "event": "apply_recovery_reminder_dismissed",
            "recoveryId": recovery["id"],
            "projectRoot": str(recovery.get("projectRoot") or ""),
        })
        return {"ok": True, "schema": APPLY_RECOVERY_SCHEMA, "dismissed": True, "recovery": merged}

    def active_project_recovery_summary(
        self, *, project_root: str, session_id: str = "", limit: int = 5,
    ) -> list[dict[str, Any]]:
        """Return compact active recovery facts scoped strictly to the current project instance."""
        root = str(project_root or "").strip()
        if not root:
            return []
        capped = max(1, min(int(limit or 5), 10))
        expected = normalize_filesystem_path(root)
        recoveries = self.list_interrupted_apply_recoveries({"projectRoot": root, "limit": capped})["recoveries"]
        summaries: list[dict[str, Any]] = []
        for item in recoveries:
            owner = str(item.get("projectRoot") or "").strip()
            if not owner or normalize_filesystem_path(owner) != expected:
                continue
            hint = ensure_dict(item.get("readbackHint"))
            result_summary = ensure_dict(item.get("resultSummary"))
            job_id = str(item.get("jobId") or hint.get("jobId") or result_summary.get("jobId") or "").strip()
            summary: dict[str, Any] = {
                "id": str(item.get("id") or ""),
                "targetTool": str(item.get("targetTool") or ""),
                "status": str(item.get("status") or ""),
                "resolution": str(item.get("resolution") or ""),
                "sameSession": bool(session_id and item.get("sessionId") == session_id),
            }
            for key in ("reminderDismissed", "needsUserAttention", "blockingWrites"):
                if key in item:
                    summary[key] = item[key]
            if item.get("operationLabel"):
                summary["operationLabel"] = str(item["operationLabel"])
            if job_id:
                summary["jobId"] = job_id
                summary["jobQueryAvailable"] = not bool(item.get("importJobUnavailable"))
            if item.get("error"):
                summary["error"] = str(item["error"])[:240]
            why = str(item.get("why") or item.get("autoReconcileReason") or result_summary.get("why") or "").strip()
            if why:
                summary["why"] = why[:240]
            unverified = ensure_string_list(item.get("unverifiedTargets"))
            if unverified:
                summary["unverifiedTargets"] = unverified[:5]
            summaries.append(summary)
        return summaries

    def list_adjustment_checkpoints(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = params or {}
        limit = max(1, min(int(params.get("limit") or 50), 500))
        include_deleted = bool(params.get("includeDeleted") or params.get("include_deleted"))
        kind_filter = self._normalize_adjustment_checkpoint_kind(params.get("kind"), required=False)
        raw_project_filter = str(params.get("project_root") or params.get("projectRoot") or "").strip()
        project_filter = normalize_filesystem_path(raw_project_filter) if raw_project_filter else ""
        avatar_filter = str(params.get("avatar_path") or params.get("avatarPath") or "").strip()
        entries = self._read_adjustment_checkpoint_entries()
        if not include_deleted:
            boundary_cache: dict[str, dict[str, Any]] = {}
            entries = [
                entry for entry in entries
                if not entry.get("deletedAt")
                and self._record_belongs_to_current_project(entry, boundary_cache=boundary_cache)[0]
            ]
        if kind_filter:
            entries = [entry for entry in entries if entry.get("kind") == kind_filter]
        if project_filter:
            entries = [
                entry for entry in entries
                if normalize_filesystem_path(str(entry.get("projectRoot") or "")) == project_filter
            ]
        if avatar_filter:
            entries = [entry for entry in entries if str(entry.get("avatarPath") or "") == avatar_filter]
        entries = entries[:limit]
        return {"ok": True, "schema": "vrcforge.adjustment_checkpoint_timeline.v1", "checkpoints": entries, "count": len(entries)}

    def get_adjustment_checkpoint(self, entry_id: str) -> dict[str, Any]:
        entry = self._load_adjustment_checkpoint(entry_id)
        if not entry:
            return {"ok": False, "error": "adjustment checkpoint was not found."}
        return {"ok": True, "schema": "vrcforge.adjustment_checkpoint_timeline.v1", "checkpoint": entry}

    def create_adjustment_checkpoint(self, params: dict[str, Any]) -> dict[str, Any]:
        kind = self._normalize_adjustment_checkpoint_kind(params.get("kind"), required=True)
        checkpoint = self._resolve_or_create_adjustment_base_checkpoint(params)
        if not checkpoint.get("ok"):
            return checkpoint
        entry = self._build_adjustment_checkpoint_entry(params, checkpoint, kind=kind, existing={})
        entries = self._read_adjustment_checkpoint_entries()
        requested_id = str(params.get("id") or "").strip()
        if requested_id and any(item.get("id") == requested_id for item in entries) and not bool(params.get("overwrite")):
            return {"ok": False, "error": "adjustment checkpoint id already exists; pass overwrite=true or use overwrite endpoint."}
        if requested_id:
            entry["id"] = requested_id
            entries = [item for item in entries if item.get("id") != requested_id]
        entries.insert(0, entry)
        self._write_adjustment_checkpoint_entries(entries)
        self._ports.append_audit({"event": "adjustment_checkpoint_created", "checkpoint": entry})
        return {"ok": True, "schema": "vrcforge.adjustment_checkpoint_timeline.v1", "checkpoint": entry, "baseCheckpoint": checkpoint}

    def update_adjustment_checkpoint(self, entry_id: str, params: dict[str, Any]) -> dict[str, Any]:
        entries = self._read_adjustment_checkpoint_entries()
        for index, entry in enumerate(entries):
            if entry.get("id") != entry_id:
                continue
            updated = dict(entry)
            self._apply_adjustment_checkpoint_metadata(updated, params)
            if "kind" in params:
                updated["kind"] = self._normalize_adjustment_checkpoint_kind(params.get("kind"), required=True)
            if "checkpointId" in params or "checkpoint_id" in params:
                checkpoint = self._load_checkpoint(str(params.get("checkpointId") or params.get("checkpoint_id") or "").strip())
                if not checkpoint:
                    return {"ok": False, "error": "checkpointId was not found."}
                updated["checkpointId"] = str(checkpoint.get("id") or "")
                updated["targetTool"] = str(checkpoint.get("targetTool") or updated.get("targetTool") or "")
            updated["updatedAt"] = utc_now_iso()
            entries[index] = updated
            self._write_adjustment_checkpoint_entries(entries)
            self._ports.append_audit({"event": "adjustment_checkpoint_updated", "checkpoint": updated})
            return {"ok": True, "schema": "vrcforge.adjustment_checkpoint_timeline.v1", "checkpoint": updated}
        return {"ok": False, "error": "adjustment checkpoint was not found."}

    def delete_adjustment_checkpoint(self, entry_id: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = params or {}
        hard_delete = bool(params.get("hardDelete") or params.get("hard_delete"))
        entries = self._read_adjustment_checkpoint_entries()
        for index, entry in enumerate(entries):
            if entry.get("id") != entry_id:
                continue
            deleted = dict(entry)
            if hard_delete:
                entries.pop(index)
            else:
                deleted["deletedAt"] = utc_now_iso()
                deleted["updatedAt"] = deleted["deletedAt"]
                entries[index] = deleted
            self._write_adjustment_checkpoint_entries(entries)
            self._ports.append_audit({"event": "adjustment_checkpoint_deleted", "checkpoint": deleted, "hardDelete": hard_delete})
            return {"ok": True, "schema": "vrcforge.adjustment_checkpoint_timeline.v1", "checkpoint": deleted, "hardDelete": hard_delete}
        return {"ok": False, "error": "adjustment checkpoint was not found."}

    def select_adjustment_checkpoint(self, entry_id: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = params or {}
        entries = self._read_adjustment_checkpoint_entries()
        selected_entry: dict[str, Any] | None = None
        slot = self._normalize_adjustment_selection_slot(params.get("slot") or params.get("compareSlot") or params.get("compare_slot"))
        for entry in entries:
            if entry.get("id") == entry_id and not entry.get("deletedAt"):
                selected_entry = dict(entry)
                break
        if not selected_entry:
            return {"ok": False, "error": "adjustment checkpoint was not found."}
        kind = str(selected_entry.get("kind") or "")
        compare_group = str(params.get("compareGroup") or params.get("compare_group") or selected_entry.get("compareGroup") or kind)
        now = utc_now_iso()
        updated_entries: list[dict[str, Any]] = []
        for entry in entries:
            current = dict(entry)
            if current.get("kind") == kind and str(current.get("compareGroup") or kind) == compare_group:
                selected_slots = [
                    item for item in ensure_string_list(current.get("selectedSlots"))
                    if item.upper() != slot
                ]
                if current.get("id") == entry_id:
                    selected_slots.append(slot)
                    current["selectedSlots"] = selected_slots
                    current["selectedAt"] = now
                    current["selected"] = True
                    current["selectionSlot"] = slot
                else:
                    current["selectedSlots"] = selected_slots
                    if not selected_slots:
                        current.pop("selectedAt", None)
                        current["selected"] = False
                        current.pop("selectionSlot", None)
            updated_entries.append(current)
        self._write_adjustment_checkpoint_entries(updated_entries)
        selected = self._load_adjustment_checkpoint(entry_id) or selected_entry
        self._ports.append_audit({"event": "adjustment_checkpoint_selected", "checkpoint": selected, "slot": slot})
        return {
            "ok": True,
            "schema": "vrcforge.adjustment_checkpoint_timeline.v1",
            "checkpoint": selected,
            "selection": {"kind": kind, "compareGroup": compare_group, "slot": slot, "checkpointId": selected.get("checkpointId")},
        }

    def overwrite_adjustment_checkpoint(self, entry_id: str, params: dict[str, Any]) -> dict[str, Any]:
        entries = self._read_adjustment_checkpoint_entries()
        for index, entry in enumerate(entries):
            if entry.get("id") != entry_id:
                continue
            # An overwrite captures the current project unless the caller selected a snapshot.
            checkpoint = self._resolve_or_create_adjustment_base_checkpoint({
                "projectRoot": entry.get("projectRoot"), "avatarPath": entry.get("avatarPath"), **params,
            })
            if not checkpoint.get("ok"):
                return checkpoint
            updated = self._build_adjustment_checkpoint_entry(
                params,
                checkpoint,
                kind=self._normalize_adjustment_checkpoint_kind(params.get("kind") or entry.get("kind"), required=True),
                existing=entry,
            )
            updated["id"] = entry_id
            revisions = ensure_list(entry.get("revisions"))
            revisions.append(
                {
                    "checkpointId": entry.get("checkpointId"),
                    "overwrittenAt": utc_now_iso(),
                    "label": entry.get("label"),
                }
            )
            updated["revisions"] = revisions
            updated["overwriteCount"] = len(revisions)
            entries[index] = updated
            self._write_adjustment_checkpoint_entries(entries)
            self._ports.append_audit({"event": "adjustment_checkpoint_overwritten", "checkpoint": updated})
            return {"ok": True, "schema": "vrcforge.adjustment_checkpoint_timeline.v1", "checkpoint": updated, "baseCheckpoint": checkpoint}
        return {"ok": False, "error": "adjustment checkpoint was not found."}

    def preview_restore_adjustment_checkpoint(self, entry_id: str) -> dict[str, Any]:
        entry = self._load_adjustment_checkpoint(entry_id)
        if not entry or entry.get("deletedAt"):
            return {"ok": False, "error": "adjustment checkpoint was not found."}
        preview = self.preview_restore_checkpoint({
            "checkpointId": str(entry.get("checkpointId") or ""), "restoreMode": "history",
        })
        preview["adjustmentCheckpoint"] = entry
        return preview

    def get_selected_adjustment_checkpoints(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = params or {}
        kind_filter = self._normalize_adjustment_checkpoint_kind(params.get("kind"), required=False)
        compare_group = str(params.get("compareGroup") or params.get("compare_group") or "").strip()
        entries = [
            entry for entry in self._read_adjustment_checkpoint_entries()
            if not entry.get("deletedAt") and ensure_string_list(entry.get("selectedSlots"))
        ]
        if kind_filter:
            entries = [entry for entry in entries if entry.get("kind") == kind_filter]
        if compare_group:
            entries = [entry for entry in entries if str(entry.get("compareGroup") or entry.get("kind") or "") == compare_group]
        selections: dict[str, dict[str, Any]] = {}
        for entry in entries:
            key_base = f"{entry.get('kind')}:{entry.get('compareGroup') or entry.get('kind')}"
            for slot in ensure_string_list(entry.get("selectedSlots")):
                selections[f"{key_base}:{slot.upper()}"] = entry
        return {"ok": True, "schema": "vrcforge.adjustment_checkpoint_timeline.v1", "selections": selections, "count": len(selections)}

    def _normalize_adjustment_selection_slot(self, value: Any) -> str:
        slot = str(value or "current").strip().upper()
        if slot in {"A", "B", "CURRENT"}:
            return slot
        raise AgentGatewayError("selection slot must be A, B, or current.", status_code=400)

    def preview_restore_checkpoint(self, params: dict[str, Any]) -> dict[str, Any]:
        with self._checkpoint_storage_scope(params, write=False):
            return self._preview_restore_checkpoint_locked(params)

    def prepare_restore_approval(self, params: dict[str, Any], preview: Any):
        """Supply the restore card's scope when an agent did not request a file preview."""
        details = ensure_dict(preview)
        params.pop("restoreResume", None)
        if params.get("preview") is True:
            return params, preview
        checkpoint = self._load_checkpoint(str(params.get("checkpoint_id") or params.get("checkpointId") or "").strip())
        if not checkpoint or self._checkpoint_requested_project_error(checkpoint, params):
            return params, preview
        if "restorePublication" in checkpoint or params.get("restoreMode") == "history":
            current = self.preview_restore_checkpoint(params)
            if not current.get("ok"):
                raise AgentGatewayError(current["error"], status_code=409)
            if "restoreResume" in current:
                params["restoreResume"] = current["restoreResume"]
            return params, {**details, **current, **({"checkpointPreview": current} if "checkpointPreview" in details else {})}
        if details.get("checkpoint") or details.get("checkpointPreview"):
            return params, preview
        fields = (
            "id", "manual", "restoreMode", "afterStateSkippedFiles",
            "strategy", "rollbackScope", "touchesDiskFiles", "scenePath",
        )
        return params, {**details, "checkpoint": {key: checkpoint[key] for key in fields if key in checkpoint}}

    def read_recheck_archive_scope(self, params: dict[str, Any]) -> dict[str, Any]:
        """Read SHA-256 evidence for a complete, exact file checkpoint."""
        with self._checkpoint_storage_scope(params, write=False):
            checkpoint = self._load_checkpoint(str(params.get("checkpointId") or ""))
            if (not checkpoint or checkpoint.get("status") != "ready"
                    or self._checkpoint_requested_project_error(checkpoint, params)):
                return {"ok": False}
            files = ensure_string_list(checkpoint.get("archiveFiles"))
            if not files or checkpoint.get("archiveAbsentFiles") or checkpoint.get("archiveAbsentDirectories"):
                return {"ok": False}
            try:
                archive_path = self._resolve_checkpoint_archive_path(checkpoint, "archive")
                with SnapshotArchive(archive_path) as archive:
                    members = [row for row in archive.infolist() if not row.is_dir()]
                    if len(members) != len(files) or {row.filename for row in members} != set(files):
                        return {"ok": False}
                    digests = {}
                    for member in members:
                        self._normalize_project_archive_member(member.filename, {"Assets"})
                        with archive.open(member) as source:
                            digest = hashlib.sha256()
                            for block in iter(lambda: source.read(1024 * 1024), b""):
                                digest.update(block)
                            digests[member.filename] = digest.hexdigest()
            except (OSError, ValueError, zipfile.BadZipFile, RuntimeError):
                return {"ok": False}
            return {"ok": True, "checkpointId": checkpoint["id"], "archivedDigests": digests}

    def _checkpoint_requested_project_error(self, checkpoint: dict[str, Any], params: dict[str, Any]) -> dict[str, Any] | None:
        expected = str(checkpoint.get("projectRoot") or "").strip()
        for key in ("projectPath", "project_path", "projectRoot", "project_root",
                    "unity_project", "unityProject", "workspace_root", "workspaceRoot", "cwd"):
            requested = str(params.get(key) or "").strip()
            if not requested:
                continue
            try:
                matches = bool(expected and same_project_root(requested, expected))
            except ValueError:
                matches = False
            if not matches:
                return {
                    "ok": False, "errorCode": "checkpoint_project_mismatch",
                    "error": f"{key} does not match the selected checkpoint's project. Select a checkpoint for the intended project.",
                    "checkpointId": checkpoint.get("id"), "projectRoot": expected,
                    "mutationStarted": False, "committed": False,
                    "commitState": "not_started", "commitStateKnown": True,
                }
        belongs, reason = self._record_belongs_to_current_project(checkpoint)
        if not belongs:
            return {
                "ok": False,
                "errorCode": "checkpoint_project_instance_mismatch",
                "error": "This checkpoint belongs to a previous or deleted Unity project at this path and cannot be applied to the current project.",
                "checkpointId": checkpoint.get("id"),
                "projectRoot": expected,
                "reason": reason,
                "mutationStarted": False,
                "committed": False,
                "commitState": "not_started",
                "commitStateKnown": True,
            }
        return None

    def _select_restore_checkpoint(self, checkpoint, params):
        if params.get("restoreMode") == "history" and params.get("_vrcforge_owned_rollback"):
            return {"ok": False, "error": "History replacement requires explicit approval.", "mutationStarted": False}
        checkpoint = select_restore_mode(checkpoint, params, active=self.is_checkpoint_active(checkpoint["id"]))
        if "strategy" not in checkpoint and "error" in checkpoint:
            return checkpoint
        if "restorePublication" in checkpoint and params.get("restoreMode") == "history":
            checkpoint["interruptedPublication"] = checkpoint.pop("restorePublication")
        if (checkpoint.get("assetFootprint") and checkpoint.get("executionId") and checkpoint.get("archiveFiles")
                and checkpoint.get("restoreMode") != "history"
                and set(ensure_dict(checkpoint.get("existingAssetPostState"))) != set(checkpoint["archiveFiles"])):
            return unowned(checkpoint)
        available = self._checkpoint_available(checkpoint)
        if not available.get("ok"):
            return available
        if checkpoint.get("shellOperation") and checkpoint.get("restoreMode") == "history":
            from backend.approval.operation_undo import shell_history
            try:
                with SnapshotArchive(self._resolve_checkpoint_archive_path(checkpoint, "archive")) as archive:
                    return shell_history(checkpoint, archive)
            except (OSError, ValueError, KeyError, TypeError, RuntimeError, zipfile.BadZipFile) as exc:
                return {"ok": False, "checkpoint": checkpoint, "error": str(exc)}
        return checkpoint

    def _preview_restore_checkpoint_locked(self, params: dict[str, Any]) -> dict[str, Any]:
        checkpoint = self._load_checkpoint(str(params.get("checkpoint_id") or params.get("checkpointId") or "").strip())
        if not checkpoint:
            return {"ok": False, "error": "checkpoint_id was not found."}
        project_error = self._checkpoint_requested_project_error(checkpoint, params)
        if project_error:
            return project_error
        if (checkpoint.get("shellOperation") and checkpoint.get("shellSessionId")
                and checkpoint.get("status") == "pending_shell" and self.is_checkpoint_active(checkpoint["id"])):
            return {"ok": True, "checkpoint": checkpoint, "status": "pending_shell", "requiresShellStop": True,
                    "changedFiles": [], "workingTreeStatus": []}
        checkpoint = self._select_restore_checkpoint(checkpoint, params)
        if checkpoint.get("ok") is False:
            return checkpoint
        if checkpoint.get("strategy") == "local_state_archive":
            return self._preview_local_state_checkpoint(checkpoint)
        if checkpoint.get("strategy") == "project_chat_archive":
            return self._preview_project_chat_checkpoint(checkpoint)
        if checkpoint.get("shellOperation"):
            return self._preview_shell_operation(checkpoint)
        if checkpoint.get("strategy") == "archive":
            if "restorePublication" in checkpoint or checkpoint.get("restoreMode") == "history":
                return {"checkpoint": checkpoint, **restore_publication.preview(self, checkpoint)}
            return self._preview_archive_checkpoint(checkpoint)
        if checkpoint.get("strategy") == "scene_precision":
            journal_ids = ensure_string_list(checkpoint.get("sceneMutationJournalIds"))
            single_id = str(checkpoint.get("sceneMutationJournalId") or "").strip()
            if single_id and single_id not in journal_ids:
                journal_ids.append(single_id)
            return {
                "ok": True,
                "checkpoint": checkpoint,
                "strategy": "scene_precision",
                "rollbackScope": "scene_in_memory",
                "touchesDiskFiles": False,
                "scenePath": str(checkpoint.get("scenePath") or ""),
                "sceneGuid": str(checkpoint.get("sceneGuid") or ""),
                "sessionToken": str(checkpoint.get("sessionToken") or checkpoint.get("coreInstanceId") or ""),
                "journalEntryIds": journal_ids,
                "changedFiles": [],
                "workingTreeStatus": [],
                "error": "",
                "note": "将按写前快照精准回滚本次 agent 写入的场景内存改动；不触碰磁盘场景文件，用户后来的改动会被保留并跳过。",
                "rollbackCoverageAudit": self._build_checkpoint_rollback_coverage_audit(
                    checkpoint, phase="preview"
                ),
            }
        git_root = Path(str(checkpoint["gitRoot"]))
        ref = str(checkpoint["checkpointRef"])
        pathspecs = ensure_string_list(checkpoint.get("pathspecs"))
        archive_files = ensure_string_list(checkpoint.get("archiveFiles"))
        if archive_files and any(
            not checkpoint_file_path(name)
            for name in archive_files
        ):
            return self._checkpoint_unavailable(
                checkpoint,
                error="Checkpoint archive file scope metadata is unsafe.",
                reason_code="checkpoint_scope_metadata_invalid",
                next_action="Create a new checkpoint before attempting this restore.",
            )
        diff = run_git(git_root, ["diff", "--name-status", ref, "--", *pathspecs])
        status = run_git(git_root, ["status", "--porcelain", "--", *pathspecs])
        payload = {
            "ok": diff["ok"] and status["ok"],
            "checkpoint": checkpoint,
            "changedFiles": [line for line in diff["stdout"].splitlines() if line.strip()],
            "workingTreeStatus": [line for line in status["stdout"].splitlines() if line.strip()],
            "error": diff.get("error") or status.get("error") or "",
        }
        payload["rollbackCoverageAudit"] = self._build_checkpoint_rollback_coverage_audit(checkpoint, phase="preview")
        return payload

    def restore_checkpoint(self, params: dict[str, Any]) -> dict[str, Any]:
        if params.get("preview") is True:
            return self.preview_restore_checkpoint(params)
        shell_error = self.stop_shell_operation_for_restore(params)
        if shell_error:
            return shell_error
        with self._checkpoint_storage_scope(params), snapshot_volume_cache():
            return self._restore_checkpoint_locked(params)

    def stop_shell_operation_for_restore(self, params: dict[str, Any]) -> dict[str, Any] | None:
        """Stop only the selected, already-authorized checkpoint's exact running process tree."""
        if params.get("preview") is True:
            return None
        selectors = {str(params[key]).strip() for key in ("checkpoint_id", "checkpointId") if params.get(key)}
        if len(selectors) > 1:
            return {"ok": False, "errorCode": "checkpoint_selector_mismatch", "error": "Choose one exact checkpoint ID."}
        checkpoint_id = next(iter(selectors), "")
        with self._ports.state.checkpoint_storage_lock:
            checkpoint = self._load_checkpoint(checkpoint_id)
            if not checkpoint or not checkpoint.get("shellOperation") or checkpoint.get("status") != "pending_shell":
                return None
            project_error = self._checkpoint_requested_project_error(checkpoint, params)
            if project_error:
                return project_error
            if not self.is_checkpoint_active(checkpoint_id):
                return None
            if any(params.get(key) for key in ("recovery_id", "recoveryId", "id")):
                try:
                    recovery = self._select_apply_recovery(params)
                except AgentGatewayError:
                    recovery = None
                if not recovery:
                    return {"ok": False, "errorCode": "checkpoint_recovery_mismatch",
                            "error": "The selected recovery does not belong to the active Shell checkpoint."}
            bound = bool(checkpoint.get("shellSessionId"))
        stop = self.shell_operation_stop_handler
        # Terminal settlement uses the same storage lock. Never wait while holding it.
        if stop is not None and bound:
            stop(checkpoint_id)
        with self._ports.state.checkpoint_storage_lock:
            latest = self._load_checkpoint(checkpoint_id)
            if latest and latest.get("status") == "ready":
                return None
            if latest and latest.get("status") == "shell_after_unknown":
                return self._checkpoint_available(latest)
        return self._checkpoint_unavailable(checkpoint, error="The Shell process tree has not settled with a complete after-state.",
                                            reason_code="shell_checkpoint_not_settled",
                                            next_action="Stop the bound Shell operation and confirm its terminal receipt before restoring.")

    def _invoke_restore_prepare(
        self,
        project_root: Path,
        *,
        checkpoint_files: list[str] | None,
        capture_evidence_only: bool = False,
        request_id: str = "",
        phase: str = "prepare_restore",
    ) -> dict[str, Any]:
        """Invoke the existing Core preparation port with a bounded probe flag."""
        from checkpoint_unity_evidence import checkpoint_core_error

        callback = self._checkpoint_restore_prepare_handler
        if callback is None:
            return {"ok": False, "errorCode": "recovery_prepare_unavailable", "error": "Unity restore preparation is unavailable."}
        kwargs = {"checkpoint_files": checkpoint_files}
        if capture_evidence_only:
            kwargs["capture_evidence_only"] = True
        try:
            result = ensure_dict(callback(project_root, **kwargs))
            result.setdefault("requestId", request_id)
            result.setdefault("phase", phase)
            return result
        except Exception as exc:  # noqa: BLE001 - fail closed before restore writes.
            return checkpoint_core_error(exc, request_id=request_id, phase=phase)

    def _persist_restore_policy(self, recovery: dict[str, Any], **fields: Any) -> dict[str, Any]:
        latest = self._select_apply_recovery({"recoveryId": recovery.get("id")}, include_resolved=True) or recovery
        updated = {**latest, **fields}
        return self._append_apply_recovery_entry(updated)

    def _record_restore_failure_policy(
        self,
        *,
        checkpoint: dict[str, Any],
        recovery: dict[str, Any] | None,
        result: dict[str, Any],
        before_disk: dict[str, Any] | None,
        tentative_attempt: bool,
        restore_links: dict | None = None,
        request_id: str = "",
        phase: str = "restore",
        before_core: dict[str, Any] | None = None,
        after_core: dict[str, Any] | None = None,
        observations: tuple[dict[str, Any] | None, ...] = (),
    ) -> dict[str, Any]:
        from checkpoint_unity_evidence import (
            capture_core_observation,
            capture_project_disk_snapshot,
            classify_restore_failure,
            redact_restore_failure_diagnostic,
        )

        project_root = Path(str(checkpoint.get("projectRoot") or ""))
        result.setdefault("requestId", request_id)
        result.setdefault("phase", phase)
        after_disk = capture_project_disk_snapshot(
            project_root, links=restore_links, excluded=checkpoint.get("skippedBrokenLinks", ()),
        )
        if before_core is None:
            before_core = capture_core_observation(result, side="before")
        if after_core is None:
            after_core = capture_core_observation(result, side="after")
        proof = classify_restore_failure(before_disk, after_disk, before_core, after_core, *observations)
        counted = bool(proof.get("counted"))
        diagnostic = redact_restore_failure_diagnostic(result, proof)
        if recovery:
            latest = self._select_apply_recovery({"recoveryId": recovery.get("id")}, include_resolved=True) or recovery
            try:
                count = max(0, int(latest.get("restoreAttemptCount") or 0))
            except (TypeError, ValueError):
                count = 0
            try:
                zero_count = max(0, int(latest.get("zeroEffectConsecutiveFailures") or 0))
            except (TypeError, ValueError):
                zero_count = 0
            if counted:
                if not tentative_attempt:
                    count += 1
                zero_count = 0
            else:
                # A safety checkpoint may have tentatively consumed this new
                # attempt.  Refund only that attempt; historical incidents stay.
                if tentative_attempt:
                    count = max(0, count - 1)
                zero_count += 1
            diagnostics = [
                *[item for item in (latest.get("restoreFailureDiagnostics") or []) if isinstance(item, dict)],
                diagnostic,
            ][-20:]
            next_step = (
                "Inspect the failure, correct its cause, then retry the exact restore if still needed."
                if not counted else
                "Read back the affected targets in Unity and determine their actual state before another restore."
            )
            reason_text = str(result.get("error") or result.get("failureSummary") or "Rollback failed.").strip()
            saved = self._persist_restore_policy(
                latest,
                status="rollback_failed",
                needsUserAttention=True,
                autoReconcileStatus="rollback_failed",
                autoReconcileReason=reason_text,
                blockingWrites=False,
                what="Checkpoint rollback failed.",
                why=reason_text,
                next=next_step,
                restoreAttemptCount=count,
                zeroEffectConsecutiveFailures=zero_count,
                zeroEffectAutoLaunchBlocked=False,
                restoreFailurePolicy={
                    **proof,
                    "counted": counted,
                    "tentativeAttempt": tentative_attempt,
                },
                restoreFailureDiagnostics=diagnostics,
            )
            notifier = getattr(self._ports.approval, "notify_recovery_changed", None)
            if callable(notifier):
                try:
                    notifier()
                except Exception:  # noqa: BLE001 - UI notification cannot break restore receipt.
                    pass
            result["recovery"] = saved
            result["restoreAttemptCount"] = count
            result["zeroEffectConsecutiveFailures"] = zero_count
        result["restoreFailurePolicy"] = proof
        result["diagnostic"] = diagnostic
        stage_label = {
            "prepare_restore": "恢复准备",
            "archive": "检查点文件恢复",
            "reload": "Unity 场景重载",
            "safety_backup": "恢复前安全备份",
        }.get(phase, "恢复")
        if proof.get("classification") == "proven_zero_effect":
            result["canRetry"] = True
            result["retryMessage"] = f"{stage_label}失败，文件没动，可以再试。"
            result["failureSummary"] = result["retryMessage"]
            result["nextAction"] = "Inspect the failure and correct its cause before requesting the exact restore again."
        else:
            result["canRetry"] = False
            result["readbackRequired"] = True
            result["failureSummary"] = f"{stage_label}失败，请先读回受影响目标并核对实际状态。"
            result["nextAction"] = "Read back the affected targets before planning or requesting any further restore."
        result["turnControl"] = {"stopCurrentTurn": False, "automaticRetry": False}
        return result

    def _record_restore_success(self, recovery: dict[str, Any] | None, result: dict[str, Any]) -> None:
        if not recovery:
            return
        latest = self._select_apply_recovery({"recoveryId": recovery.get("id")}, include_resolved=True) or recovery
        try:
            success_count = max(0, int(latest.get("restoreSuccessCount") or 0))
        except (TypeError, ValueError):
            success_count = 0
        # Successful restores are evidence for the success counter only.  Do
        # not clear prior incident counts or historical diagnostics.
        self._persist_restore_policy(
            latest,
            restoreSuccessCount=success_count + 1,
            zeroEffectConsecutiveFailures=0,
            zeroEffectAutoLaunchBlocked=False,
        )

    def doctor_restore_diagnostics(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Return redacted recovery failure diagnostics for Doctor/support export."""
        params = params or {}
        include_resolved = bool(params.get("includeResolved") or params.get("include_resolved"))
        recoveries = self._coalesced_apply_recoveries(
            include_resolved=include_resolved,
            include_job_unavailable_current_project=not include_resolved,
        )
        project_scope = params.get("projectRoot")
        if project_scope is not None:
            recoveries = self._project_visible_apply_recoveries(recoveries, str(project_scope or "").strip())
        recovery_id = str(params.get("recoveryId") or params.get("recovery_id") or "").strip()
        if recovery_id:
            recoveries = [item for item in recoveries if str(item.get("id") or "") == recovery_id]
        return {
            "ok": True,
            "schema": "vrcforge.restore_failure_doctor.v1",
            "recoveries": [
                {
                    "id": item.get("id"),
                    "status": item.get("status"),
                    "restoreAttemptCount": item.get("restoreAttemptCount", 0),
                    "restoreSuccessCount": item.get("restoreSuccessCount", 0),
                    "zeroEffectConsecutiveFailures": item.get("zeroEffectConsecutiveFailures", 0),
                    "zeroEffectAutoLaunchBlocked": False,
                    "diagnostics": [
                        item for item in (item.get("restoreFailureDiagnostics") or [])
                        if isinstance(item, dict)
                    ][-20:],
                }
                for item in recoveries
            ],
        }

    def _restore_checkpoint_locked(self, params: dict[str, Any]) -> dict[str, Any]:
        from checkpoint_unity_evidence import capture_core_observation, capture_project_disk_snapshot, record_unity_recovery_evidence
        checkpoint = self._load_checkpoint(str(params.get("checkpoint_id") or params.get("checkpointId") or "").strip())
        if not checkpoint:
            return {"ok": False, "error": "checkpoint_id was not found."}
        project_error = self._checkpoint_requested_project_error(checkpoint, params)
        if project_error:
            return project_error
        recovery = self._select_apply_recovery(params)
        if not recovery and any(params.get(key) for key in ("recovery_id", "recoveryId", "id")):
            previous = self._select_apply_recovery(params, include_resolved=True)
            if (previous and previous.get("status") == "restored"
                    and previous.get("resolution") == "checkpoint_restored"
                    and previous.get("projectRoot") and same_project_root(previous["projectRoot"], checkpoint["projectRoot"])
                    and self._record_belongs_to_current_project(previous)[0]):
                return {
                    "ok": True, "status": "restored", "replayed": True,
                    "checkpointId": checkpoint["id"], "recoveryId": previous["id"],
                    "changed": False, "mutationStarted": False, "mutationApplied": False,
                    "commitState": "no_change", "persistenceState": "not_applicable",
                    "readback": {"checkpointId": checkpoint["id"], "recoveryId": previous["id"],
                                 "resolution": previous["resolution"], "resolvedAt": previous.get("resolvedAt")},
                    "summary": "This incident was already restored. The recovery ledger was read without changing any files.",
                }
            return {"ok": False, "status": "not_executed", "errorCode": "checkpoint_recovery_mismatch",
                    "error": "The selected incident is unavailable or no longer active for this checkpoint.",
                    "mutationStarted": False, "committed": False}
        checkpoint = self._select_restore_checkpoint(checkpoint, params)
        if checkpoint.get("ok") is False:
            return checkpoint
        refusal = (restore_readback.unfinished_transaction(self, checkpoint)
                   or restore_publication.check_request(self, checkpoint, params))
        if refusal:
            return refusal
        if checkpoint.get("shellOperation"):
            if recovery and recovery.get("checkpointId") != checkpoint["id"]:
                return {"ok": False, "errorCode": "checkpoint_recovery_mismatch",
                        "error": "The selected recovery does not belong to this Shell checkpoint."}
            result = self._restore_shell_operation(checkpoint, params)
            if result.get("status") == "restored_unity_reload_failed" and not recovery:
                recovery = self._select_apply_recovery({"checkpointId": checkpoint["id"]}, include_resolved=True)
                if recovery:
                    self._append_apply_recovery_entry({
                        **recovery, "status": "needs_recovery", "resolution": "shell_undo_unity_refresh_pending",
                        "resolvedAt": "", "needsUserAttention": True,
                    })
            return result
        local_state_restore = checkpoint.get("strategy") in {"local_state_archive", "project_chat_archive"}
        scene_precision_restore = checkpoint.get("strategy") == "scene_precision"
        offline_root, refusal = offline_restore.select_archive(checkpoint, params, self._checkpoint_restore_prepare_handler)
        if refusal:
            return refusal
        skip_disk_unity_hooks = local_state_restore or scene_precision_restore or offline_root is not None
        request_id = f"restore_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}_{secrets.token_hex(4)}"
        incident_restore_auto = bool(params.get("_vrcforge_incident_restore_auto"))
        if incident_restore_auto and recovery is None:
            return {
                "ok": False,
                "checkpoint": checkpoint,
                "status": "restore_incident_unbound",
                "errorCode": "recovery_incident_unbound",
                "error": "Automatic recovery restore requires a matching active incident; no restore was attempted.",
            }
        previous_failure = ensure_dict(recovery.get("restoreFailurePolicy")) if recovery else {}
        if incident_restore_auto and previous_failure.get("classification") in {"changed", "unknown"}:
            return {
                "ok": False,
                "checkpoint": checkpoint,
                "status": "restore_readback_required",
                "errorCode": "recovery_restore_readback_required",
                "error": "Read back the affected targets before attempting another restore.",
                "recoveryId": str(recovery.get("id") or ""),
                "restoreFailurePolicy": previous_failure,
                "readbackRequired": True,
                "canRetry": False,
                "requestId": request_id,
                "phase": "automatic_gate",
                "turnControl": {"stopCurrentTurn": False, "automaticRetry": False},
            }
        # Disk-only publication backs up the actual replacements, including absent
        # paths, inside the same archive publisher as an ordinary restore.
        recovery_safety_required = offline_root is None and bool(
            recovery
            and (incident_restore_auto or params.get("recoveryId") or params.get("recovery_id"))
        )
        # Keep the Unity preparation result out of the public argument map.  A
        # caller can provide arbitrary JSON to this service, so a reserved
        # marker in ``params`` must never be treated as proof that preparation
        # happened.  The result is handed to the executor through the private
        # call context below instead.
        restore_params = dict(params)
        restore_params.pop("_restorePrepareForRecovery", None)
        restore_params["_restoreRequestId"] = request_id
        prepared_for_restore: dict[str, Any] = {}
        pre_restore_probe: dict[str, Any] = {}
        pre_restore_core: dict[str, Any] | None = None
        from backend.unity.footprint import is_asset_footprint

        restore_links = baseline = None
        if (checkpoint.get("strategy") == "archive" and not ensure_string_list(checkpoint.get("archiveFiles"))
                and not is_asset_footprint(checkpoint)):
            try:
                with zipfile.ZipFile(self._resolve_checkpoint_archive_path(checkpoint, "archive")) as source:
                    restore_links, baseline = restore_inventory(checkpoint, source)
            except (OSError, ValueError, zipfile.BadZipFile) as exc:
                return {"ok": False, "checkpoint": checkpoint, "error": f"Cannot read checkpoint link scope: {exc}"}
        before_disk = {} if scene_precision_restore else capture_project_disk_snapshot(
            Path(str(checkpoint.get("projectRoot") or "")), links=restore_links, baseline=baseline,
            excluded=checkpoint.get("skippedBrokenLinks", ()),
        )
        record_failure = partial(
            self._record_restore_failure_policy, checkpoint=checkpoint, before_disk=before_disk, restore_links=restore_links,
        )
        if (not skip_disk_unity_hooks and self._checkpoint_restore_prepare_handler is not None
                and self._checkpoint_restore_handler is None):
            return record_failure(
                recovery=recovery,
                result={
                "ok": False,
                "checkpoint": checkpoint,
                "status": "restore_prepare_failed",
                "error": "Unity restore preparation is configured without a matching reload handler; current state was not backed up and restore was not attempted.",
                },
                tentative_attempt=False,
                request_id=request_id,
                phase="prepare_restore",
            )
        if recovery_safety_required and not skip_disk_unity_hooks:
            if self._checkpoint_restore_prepare_handler is None:
                return record_failure(
                    recovery=recovery,
                    result={
                    "ok": False,
                    "checkpoint": checkpoint,
                    "status": "restore_prepare_failed",
                    "error": "Unity restore preparation is unavailable; current state was not backed up and restore was not attempted.",
                    },
                    tentative_attempt=False,
                    request_id=request_id,
                    phase="prepare_restore",
                )
            pre_restore_probe = self._invoke_restore_prepare(
                Path(str(checkpoint.get("projectRoot") or "")),
                checkpoint_files=checkpoint_restore_file_scope(checkpoint),
                capture_evidence_only=True,
                request_id=request_id,
                phase="prepare_restore",
            )
            pre_restore_core = capture_core_observation(
                pre_restore_probe,
                side="after",
                project_root=Path(str(checkpoint.get("projectRoot") or "")),
            )
            recovery = record_unity_recovery_evidence(self, checkpoint, pre_restore_probe) or recovery
            prepared = self._invoke_restore_prepare(
                Path(str(checkpoint.get("projectRoot") or "")),
                checkpoint_files=checkpoint_restore_file_scope(checkpoint),
                request_id=request_id,
                phase="prepare_restore",
            )
            recovery = record_unity_recovery_evidence(self, checkpoint, prepared) or recovery
            if not prepared.get("ok"):
                probe_before = self._invoke_restore_prepare(
                    Path(str(checkpoint.get("projectRoot") or "")),
                    checkpoint_files=checkpoint_restore_file_scope(checkpoint),
                    capture_evidence_only=True,
                    request_id=request_id,
                    phase="prepare_restore",
                )
                recovery = record_unity_recovery_evidence(self, checkpoint, probe_before) or recovery
                failed = {
                    "ok": False,
                    "checkpoint": checkpoint,
                    "status": "restore_prepare_failed",
                    "unityRestorePrepare": prepared,
                    "error": str(
                        prepared.get("error")
                        or "Unity did not prove a safe restore preparation; current state was not backed up."
                    ),
                    "requestId": request_id,
                    "phase": "prepare_restore",
                }
                failed = record_failure(
                    recovery=recovery,
                    result=failed,
                    tentative_attempt=False,
                    request_id=request_id,
                    phase="prepare_restore",
                    before_core=pre_restore_core,
                    after_core=capture_core_observation(probe_before, side="after", project_root=Path(str(checkpoint.get("projectRoot") or ""))),
                    observations=(capture_core_observation(prepared, project_root=Path(str(checkpoint.get("projectRoot") or ""))), capture_core_observation(pre_restore_probe, project_root=Path(str(checkpoint.get("projectRoot") or ""))), capture_core_observation(probe_before, project_root=Path(str(checkpoint.get("projectRoot") or "")))),
                )
                return failed
            prepared_for_restore = prepared
        if recovery_safety_required and recovery and "restorePublication" in checkpoint:
            recovery_update = {"safetyBackup": {}}
        elif recovery_safety_required and recovery and not scene_precision_restore:
            recovery_update = self._prepare_restore_attempt(checkpoint, recovery, restore_links=restore_links)
            if not recovery_update.get("ok"):
                post_backup_probe = self._invoke_restore_prepare(
                    Path(str(checkpoint.get("projectRoot") or "")),
                    checkpoint_files=checkpoint_restore_file_scope(checkpoint),
                    capture_evidence_only=True,
                    request_id=request_id,
                    phase="safety_backup",
                ) if self._checkpoint_restore_prepare_handler is not None and not skip_disk_unity_hooks else {}
                if post_backup_probe:
                    recovery = record_unity_recovery_evidence(self, checkpoint, post_backup_probe) or recovery
                return record_failure(
                    recovery=recovery,
                    result=recovery_update,
                    tentative_attempt=False,
                    request_id=request_id,
                    phase="safety_backup",
                    before_core=pre_restore_core,
                    after_core=capture_core_observation(
                        post_backup_probe,
                        side="after",
                        project_root=Path(str(checkpoint.get("projectRoot") or "")),
                    ) if post_backup_probe else None,
                    observations=(
                        capture_core_observation(pre_restore_probe, project_root=Path(str(checkpoint.get("projectRoot") or ""))),
                        capture_core_observation(recovery_update, project_root=Path(str(checkpoint.get("projectRoot") or ""))),
                        capture_core_observation(post_backup_probe, project_root=Path(str(checkpoint.get("projectRoot") or ""))),
                    ),
                )
            recovery = recovery_update.get("recovery") or recovery
        else:
            recovery_update = {}
        with (self._scan_mutation(checkpoint.get("projectRoot"), "vrcforge_restore_checkpoint"),
              offline_restore.publication_scope(offline_root)):
            result = self._execute_checkpoint_restore(
                checkpoint,
                restore_params,
                internal_restore_prepare=prepared_for_restore,
                local_safety_backup=recovery_update.get("safetyBackup"),
            )
        safety = recovery_update.get("safetyBackup") if recovery_safety_required and recovery else None
        if isinstance(safety, dict):
            from backend.approval.checkpoints import capture_created_asset_post_state
            if is_asset_footprint(safety) and result.get("ok"):
                try:
                    self._append_checkpoint(capture_created_asset_post_state(
                        Path(str(safety["projectRoot"])), safety))
                except (OSError, ValueError, TypeError) as exc:
                    result = {**result, "ok": False, "error": f"Restore safety witness capture failed: {exc}",
                              "status": "restore_safety_witness_failed", "safetyBackup": safety}
        if not result.get("ok"):
            if scene_precision_restore:
                if recovery:
                    preserved = {
                        key: result[key]
                        for key in ("status", "errorCode", "snapshotLost", "partialRestore",
                                    "restored", "mutationStarted", "consumed", "retryable")
                        if key in result
                    }
                    result = record_failure(
                        recovery=recovery,
                        result=result,
                        tentative_attempt=False,
                        request_id=request_id,
                        phase="rollback_scene",
                    )
                    result.update(preserved)
                return result
            failure_phase = "reload" if str(result.get("status") or "").endswith("reload_failed") else "archive"
            post_restore_probe = self._invoke_restore_prepare(
                Path(str(checkpoint.get("projectRoot") or "")),
                checkpoint_files=checkpoint_restore_file_scope(checkpoint),
                capture_evidence_only=True,
                request_id=request_id,
                phase=failure_phase,
            ) if self._checkpoint_restore_prepare_handler is not None and not skip_disk_unity_hooks else {}
            if post_restore_probe:
                recovery = record_unity_recovery_evidence(self, checkpoint, post_restore_probe) or recovery
            post_core = capture_core_observation(
                post_restore_probe,
                side="after",
                project_root=Path(str(checkpoint.get("projectRoot") or "")),
            ) if post_restore_probe else capture_core_observation(
                result,
                side="after",
                project_root=Path(str(checkpoint.get("projectRoot") or "")),
            )
            result = record_failure(
                recovery=recovery,
                result=result,
                tentative_attempt=bool(recovery_safety_required and recovery),
                request_id=request_id,
                phase=failure_phase,
                before_core=pre_restore_core or capture_core_observation(
                    prepared_for_restore,
                    side="before",
                    project_root=Path(str(checkpoint.get("projectRoot") or "")),
                ),
                after_core=post_core,
                observations=(
                    capture_core_observation(prepared_for_restore, project_root=Path(str(checkpoint.get("projectRoot") or ""))),
                    capture_core_observation(result, project_root=Path(str(checkpoint.get("projectRoot") or ""))),
                    capture_core_observation(post_restore_probe, project_root=Path(str(checkpoint.get("projectRoot") or ""))),
                ),
            )
        elif result.get("unityReloadPending"):
            return result
        elif result.get("partialRestore") or result.get("status") == "partial":
            result.update(status="partial", partialRestore=True, committed=False, commitState="partial")
        else:
            # Both disk-only and Editor-backed restores have passed their existing completion path.
            result.setdefault("status", "restored")
            result.update(
                committed=True,
                commitState="committed",
                persistenceState="in_memory" if scene_precision_restore else "persisted",
            )
            self._record_restore_success(recovery, result)
        return result

    def _prepare_restore_attempt(
        self, checkpoint: dict[str, Any], recovery: dict[str, Any], *, restore_links: dict | None = None,
    ) -> dict[str, Any]:
        """Persist a current-state safety checkpoint before an incident restore."""
        try:
            attempt_count = int(recovery.get("restoreAttemptCount") or 0)
        except (TypeError, ValueError):
            attempt_count = 0
        backup_record = restore_safety.safety_record(checkpoint, str(recovery.get("id") or ""))
        backup_id = backup_record["id"]
        strategy = str(checkpoint.get("strategy") or "")
        project_root = Path(str(checkpoint.get("projectRoot") or ""))
        if strategy == "local_state_archive":
            backup = self._create_local_state_checkpoint(backup_record)
        elif strategy == "project_chat_archive":
            backup = self._create_project_chat_checkpoint(project_root, backup_record)
        else:
            # Persisted archiveFiles already includes each asset's .meta file.
            # Recovery must preserve that exact scope, including on failure.
            from backend.unity.footprint import is_asset_footprint, asset_footprint_safety_record
            if is_asset_footprint(checkpoint):
                try:
                    backup_record = asset_footprint_safety_record(project_root, checkpoint, backup_record)
                    backup = self._create_archive_checkpoint(project_root, backup_record)
                except (OSError, ValueError, TypeError) as exc:
                    backup = {"ok": False, "error": str(exc)}
            else:
                exact_files = ensure_string_list(checkpoint.get("archiveFiles"))
                if restore_links is not None and checkpoint.get("skippedBrokenLinks"):
                    backup_record["skippedBrokenLinks"] = checkpoint["skippedBrokenLinks"]
                backup = self._create_archive_checkpoint(
                    project_root, backup_record, exact_files=exact_files or None, restore_links=restore_links,
                )
        if not backup.get("ok"):
            return {
                "ok": False,
                "checkpoint": checkpoint,
                "status": "restore_safety_backup_failed",
                "errorCode": "recovery_safety_backup_failed",
                "error": str(backup.get("error") or "Could not create the current-state safety checkpoint; restore was not attempted."),
                "recoveryId": str(recovery.get("id") or ""),
                "safetyBackup": backup,
            }
        updated = {
            **recovery,
            "restoreAttemptCount": attempt_count + 1,
            "restoreSafetyCheckpointId": str(backup.get("id") or backup_id),
            "restoreSafetyCheckpointIds": [
                *[
                    str(item).strip()
                    for item in ensure_list(recovery.get("restoreSafetyCheckpointIds"))
                    if str(item).strip()
                ],
                str(backup.get("id") or backup_id),
            ],
            "restoreSafetyCheckpoint": {
                "id": str(backup.get("id") or backup_id),
                "strategy": str(backup.get("strategy") or ""),
                "archivePath": str(backup.get("archivePath") or ""),
            },
        }
        saved = self._ports.approval.finish_apply_recovery(
            updated,
            status="unknown",
            resolution="restore_attempt_prepared",
            note="Current state was checkpointed before this restore attempt; the safety checkpoint is retained in the recovery ledger.",
            result_summary={
                "restoreAttemptCount": attempt_count + 1,
                "safetyCheckpointId": str(backup.get("id") or backup_id),
            },
        )
        return {"ok": True, "recovery": saved, "safetyBackup": backup}

    @tool_interval("restore")
    def _execute_checkpoint_restore(
        self,
        checkpoint: dict[str, Any],
        params: dict[str, Any],
        *,
        internal_restore_prepare: dict[str, Any] | None = None,
        local_safety_backup: dict[str, Any] | None = None,
        shell_plan: tuple[dict, dict, list[str], list[dict[str, str]]] | None = None,
    ) -> dict[str, Any]:
        from checkpoint_unity_evidence import checkpoint_core_error, record_unity_recovery_evidence

        local_state_restore = checkpoint.get("strategy") in {"local_state_archive", "project_chat_archive"}
        scene_precision_restore = checkpoint.get("strategy") == "scene_precision"
        pending_refresh = ensure_dict(checkpoint.get("shellPendingUnityRefresh")) if shell_plan is not None else {}
        pending_restored = ensure_string_list(pending_refresh.get("restoredFiles"))
        pending_deleted = ensure_string_list(pending_refresh.get("deletedFiles"))
        skip_disk_unity_hooks = offline_restore.active() or local_state_restore or scene_precision_restore or (
            shell_plan is not None and not self._shell_restore_touches_unity(checkpoint, [*shell_plan[0], *pending_restored, *pending_deleted])
        )
        prepare_files = (sorted(name for name in shell_plan[0] if name.startswith("Assets/"))
                         if shell_plan is not None else checkpoint_restore_file_scope(checkpoint))
        project_root = Path(str(checkpoint.get("projectRoot") or ""))
        # This value is intentionally supplied only by _restore_checkpoint_locked
        # after invoking the real Unity prepare handler.  Never consume a
        # user-supplied JSON field as an internal proof of preparation.
        restore_prepare: dict[str, Any] = ensure_dict(internal_restore_prepare)
        if (
            not skip_disk_unity_hooks
            and self._checkpoint_restore_prepare_handler is not None
            and not restore_prepare
            and (shell_plan is None or prepare_files)
        ):
            restore_prepare = self._invoke_restore_prepare(
                project_root,
                checkpoint_files=prepare_files,
                request_id=str(params.get("_restoreRequestId") or ""),
                phase="prepare_restore",
            )
            record_unity_recovery_evidence(self, checkpoint, restore_prepare)
            if not restore_prepare.get("ok"):
                payload = {
                    "ok": False,
                    "checkpoint": checkpoint,
                    "status": "restore_prepare_failed",
                    "unityRestorePrepare": restore_prepare,
                    "error": str(
                        restore_prepare.get("error")
                        or "Unity did not close restored scenes before file recovery."
                    ),
                }
                self._ports.append_audit({"event": "checkpoint_restore_prepare_failed", **payload})
                return payload
        checkpoint_prepare = ensure_dict(checkpoint.get("unityPrepare"))
        original_scene_context: dict[str, Any] = {}
        checkpoint_scenes = checkpoint_prepare.get("scenes")
        if (
            checkpoint_prepare.get("ok") is True
            and isinstance(checkpoint_scenes, list)
            and ("activeScenePath" in checkpoint_prepare or not checkpoint_scenes)
        ):
            original_scene_context = {
                "scenes": ensure_string_list(checkpoint_scenes),
                "activeScenePath": str(checkpoint_prepare.get("activeScenePath") or "").strip(),
            }
        safety = local_safety_backup if local_safety_backup is not None else {}
        if local_state_restore:
            payload = (
                self._restore_project_chat_checkpoint(checkpoint, safety)
                if checkpoint.get("strategy") == "project_chat_archive"
                else self._restore_local_state_checkpoint(checkpoint, safety_backup=local_safety_backup)
            )
        elif scene_precision_restore:
            payload = self._restore_scene_precision_checkpoint(checkpoint)
        elif shell_plan is not None:
            payload = self._restore_shell_archive(checkpoint, shell_plan, safety)
        elif checkpoint.get("strategy") == "archive":
            reload_scenes = ensure_string_list(
                {**restore_prepare, **original_scene_context}.get("scenes")
            ) if self._checkpoint_restore_handler is not None else []
            payload = None if offline_restore.active() else self._archive_reload_scene_error(checkpoint, reload_scenes)
            if payload is None and "restorePublication" in checkpoint:
                payload = restore_publication.resume(self, checkpoint, params, safety)
                for name, row in checkpoint["restorePublication"]["files"].items():
                    (pending_restored if row["stage"] else pending_deleted).append(name)
            elif payload is None:
                payload = self._restore_archive_checkpoint(checkpoint, safety)
            else:
                # No files changed: reopen the exact scenes closed by prepare, not older topology.
                original_scene_context = {}
        else:
            payload = restore_safety.restore_git_files(self, checkpoint, run_git, safety)
        if safety:
            payload["safetyBackup"] = safety
            if safety.get("ok"):
                payload["restoreSafetyCheckpointId"] = safety["id"]
        if payload.get("ok"):
            payload["checkpointId"] = str(checkpoint.get("id") or "")
            payload["restored"] = not payload.get("partialRestore")
            if offline_restore.active() and payload["restored"]:
                offline_restore.verify(self, checkpoint, payload)
        if payload.get("ok") and not skip_disk_unity_hooks:
            cache_cleanup = self._cleanup_checkpoint_restore_unity_caches(checkpoint, payload)
            payload["unityCacheCleanup"] = cache_cleanup
            if cache_cleanup.get("errors"):
                payload["unityCacheCleanupWarning"] = "; ".join(ensure_string_list(cache_cleanup.get("errors")))
        should_reload_unity = bool(
            not skip_disk_unity_hooks
            and self._checkpoint_restore_handler is not None
            and (payload.get("ok") or restore_prepare.get("ok"))
        )
        if should_reload_unity:
            reload_context = {
                **restore_prepare,
                **original_scene_context,
                "restoredFiles": list(dict.fromkeys([*pending_restored, *ensure_string_list(payload.get("restoredFiles"))])),
                "deletedFiles": list(dict.fromkeys([*pending_deleted, *ensure_string_list(payload.get("deletedFiles"))])),
            }
            if shell_plan is not None and payload.get("deletedFiles"):
                deleted = set(payload["deletedFiles"])
                reload_context["scenes"] = [name for name in ensure_string_list(reload_context.get("scenes")) if name not in deleted]
                if reload_context.get("activeScenePath") in deleted:
                    reload_context["activeScenePath"] = ""
            if shell_plan is not None and any(not name.startswith("Assets/") for name in (
                *reload_context["restoredFiles"], *reload_context["deletedFiles"],
            )):
                reload_context.pop("checkpointFiles", None)
            baseline_required = (checkpoint_prepare.get("assetBaselineRequired") is True
                or checkpoint.get("targetTool") == "vrcforge_manage_expression_menu")
            if baseline_required and isinstance(checkpoint_prepare.get("assetBaseline"), list):
                reload_context["assetBaseline"] = checkpoint_prepare["assetBaseline"]
            try:
                with tool_interval("reloadAndReadback"):
                    reload_result = ensure_dict(
                        self._checkpoint_restore_handler(project_root, reload_context)
                    )
            except Exception as exc:  # noqa: BLE001
                reload_result = checkpoint_core_error(
                    exc,
                    request_id=str(params.get("_restoreRequestId") or ""),
                    phase="reload",
                )
            record_unity_recovery_evidence(self, checkpoint, reload_result)
            expected_baseline = checkpoint_prepare.get("assetBaseline")
            actual_readback = reload_result.get("assetReadback")
            exact_asset_readback = (
                isinstance(expected_baseline, list) and isinstance(actual_readback, list)
                and len(expected_baseline) == len(actual_readback)
                and all(isinstance(item, dict) for item in [*expected_baseline, *actual_readback])
                and [(item.get("assetPath"), item.get("assetGuid")) for item in expected_baseline]
                    == [(item.get("assetPath"), item.get("assetGuid")) for item in actual_readback]
                and all(item.get("verified") is True for item in actual_readback)
            )
            if baseline_required and (
                reload_result.get("assetBaselineVerified") is not True or not exact_asset_readback
            ):
                reload_result = {**reload_result, "ok": False,
                    "error": "Checkpoint asset memory restoration was not independently verified.",
                    "assetBaselineVerified": False}
            if restore_prepare:
                payload["unityRestorePrepare"] = restore_prepare
            payload["unityReload"] = reload_result
            if payload.get("ok") and not reload_result.get("ok"):
                payload["ok"] = False
                payload["status"] = "restored_unity_reload_failed"
                if payload.get("restoredFiles") or payload.get("deletedFiles") or pending_refresh:
                    changed_this_time = bool(payload.get("restoredFiles") or payload.get("deletedFiles"))
                    payload.update(partialRestore=True, mutationStarted=changed_this_time, mutationApplied=changed_this_time,
                                   committed=False, commitState="partial")
                payload["checkpointRecoveryRequired"] = True
                payload["error"] = str(
                    reload_result.get("error") or "Unity did not reload after checkpoint restore."
                )
            elif payload.get("ok") and not payload.get("partialRestore"):
                payload["status"] = "restored"
                if baseline_required and exact_asset_readback:
                    # This commits the restore operation, not the write being undone.
                    # Both file restoration and exact Core baseline readback passed.
                    payload.update({
                        "schema": "vrcforge.checkpoint_restore.v1",
                        "verified": True, "persistedReadback": True,
                        "mutationStarted": True, "mutationApplied": True,
                        "committed": True, "commitState": "committed",
                        "checkpointRecoveryRequired": False,
                        "readback": {"persisted": True,
                            "checkpointId": str(checkpoint.get("id") or ""),
                            "assetReadback": actual_readback,
                            "restoredFiles": ensure_string_list(payload.get("restoredFiles")),
                            "deletedFiles": ensure_string_list(payload.get("deletedFiles"))},
                    })
            elif not reload_result.get("ok"):
                payload["status"] = "restore_failed_unity_reopen_failed"
                payload["checkpointRecoveryRequired"] = True
                payload["error"] = str(
                    reload_result.get("error") or "Unity did not reopen scenes after restore failed."
                )
        elif payload.get("ok") and local_state_restore:
            payload["status"] = "restored"
        if payload.get("ok") and not payload.get("partialRestore"):
            payload["rollbackCoverageAudit"] = self._build_checkpoint_rollback_coverage_audit(
                checkpoint,
                phase="restore",
                restore_payload=payload,
            )
            resolved_recoveries = self._ports.approval.resolve_apply_recoveries_for_checkpoint(
                str(checkpoint.get("id") or ""),
                resolution="checkpoint_restored",
                restore_payload=payload,
            )
            if resolved_recoveries:
                payload["resolvedApplyRecoveries"] = resolved_recoveries
        self._ports.append_audit({"event": "checkpoint_restored", **payload})
        return payload

    @contextmanager
    def _referenced_archive_members(
        self, checkpoint: dict[str, Any],
    ) -> Iterator[dict[str, tuple[zipfile.ZipFile, zipfile.ZipInfo]]]:
        references = ensure_dict(checkpoint.get("originalArchiveRefs"))
        if not references:
            yield {}
            return
        project = Path(checkpoint["projectRoot"]).resolve()
        allowed = set(UNITY_PROJECT_CHECKPOINT_SCOPE)
        exact = set(ensure_string_list(checkpoint.get("archiveFiles")))
        resolved = {}
        source_ids = {value for value in references.values() if isinstance(value, str)}
        donors = {}
        for entry in self._read_checkpoint_entries(limit=None, project_root=str(project)):
            if entry["id"] in source_ids:
                donors.setdefault(entry["id"], entry)
        with ExitStack() as stack:
            sources = {}
            for name, source_id in references.items():
                if not isinstance(source_id, str) or not source_id or (exact and name not in exact):
                    raise ValueError("Original checkpoint reference is outside the recorded scope.")
                if source_id not in sources:
                    donor = donors.get(source_id)
                    if (not donor or donor.get("strategy") != "archive" or donor.get("id") == checkpoint["id"]
                            or not donor.get("approvalId") or not checkpoint.get("approvalId")
                            or not checkpoint.get("operationId") or donor.get("operationId") != checkpoint["operationId"]
                            or Path(donor["projectRoot"]).resolve() != project):
                        raise ValueError("Original checkpoint archive does not belong to this project operation.")
                    archive = stack.enter_context(SnapshotArchive(self._resolve_checkpoint_archive_path(donor, "archive")))
                    sources[source_id] = (donor, archive)
                donor, archive = sources[source_id]
                member = "before/" + name if donor.get("shellOperation") else name
                if donor.get("shellOperation"):
                    from shell_operation_checkpoint import shell_checkpoint_path
                    if not shell_checkpoint_path(name, donor.get("shellStoragePath", "")):
                        raise ValueError("Unsafe original Shell checkpoint member.")
                else:
                    self._normalize_project_archive_member(name, allowed)
                info = archive.getinfo(member)
                if info.is_dir():
                    raise ValueError("A checkpoint file cannot reference an archive directory.")
                resolved[name] = (archive, info)
            yield resolved

    def create_shell_operation_checkpoint(self, project_root: Path, record: dict[str, Any]) -> dict[str, Any]:
        from shell_operation_checkpoint import SHELL_EXCLUDED_ROOTS, capture_git_index, capture_git_ref_state, write_shell_baseline

        project_root = project_root.resolve()
        with self.project_storage_scope(project_root):
            store = self._ports.checkpoint_store_dir().resolve()
            directory = store / self._checkpoint_project_key(project_root)
            archive_path = directory / f"{record['id']}.zip"
            extra_excluded = store.relative_to(project_root).as_posix() if store.is_relative_to(project_root) and store != project_root else ""
            if store == project_root:
                extra_excluded = directory.name
            result = {**record, "projectRoot": str(project_root), "strategy": "archive", "shellOperation": True,
                      "archivePath": str(archive_path), "pathspecs": list(UNITY_PROJECT_CHECKPOINT_SCOPE),
                      "shellStoragePath": extra_excluded,
                      "shellExcludedRoots": sorted(SHELL_EXCLUDED_ROOTS | ({extra_excluded} if extra_excluded else set())),
                      "shellUnityProject": (project_root / "Assets").is_dir() and (project_root / "ProjectSettings").is_dir()}
            archive_started_at = utc_now_iso()
            started_clock = time.perf_counter()
            temp_path = None
            git_s = flush_s = 0.0
            baseline_timings: dict[str, Any] = {}
            try:
                self._resolve_checkpoint_archive_path(result, "archive")
                directory.mkdir(parents=True, exist_ok=True)
                fd, name = tempfile.mkstemp(prefix=f"{record['id']}.", suffix=".zip.tmp", dir=directory)
                os.close(fd)
                temp_path = Path(name)
                t_git = time.perf_counter()
                git_before = capture_git_ref_state(project_root, run_git)
                git_index = None
                if git_before is not None:
                    result["shellGitBefore"] = git_before
                    git_index = capture_git_index(Path(git_before["gitRoot"]), run_git)
                git_s = time.perf_counter() - t_git
                file_count, uncompressed = write_shell_baseline(
                    project_root, temp_path, extra_excluded, git_index=git_index, timings=baseline_timings,
                )
                t_flush = time.perf_counter()
                fsync_file_path(temp_path)
                replace_with_retry(temp_path, archive_path)
                fsync_directory_best_effort(directory)
                flush_s = time.perf_counter() - t_flush
                total_ms = ms(time.perf_counter() - started_clock)
                parent_id = baseline_timings.pop("parentCheckpointId")
                baseline_object_bytes = baseline_timings.pop("baselineObjectBytes", 0)
                result.update(
                    ok=True, status="pending_shell", fileCount=file_count, uncompressedBytes=uncompressed,
                    archiveBytes=archive_path.stat().st_size,
                    archiveStartedAt=archive_started_at, archiveFinishedAt=utc_now_iso(), archiveElapsedMs=total_ms,
                    shellTiming={**baseline_timings, "flushMs": ms(flush_s), "gitMs": ms(git_s), "baselineTotalMs": total_ms},
                )
                result["storedBytes"] = baseline_timings["storedBytes"]
                result["parentCheckpointId"] = parent_id
            except (OSError, ValueError, RuntimeError, zipfile.BadZipFile) as exc:
                if temp_path is not None:
                    temp_path.unlink(missing_ok=True)
                total_ms = ms(time.perf_counter() - started_clock)
                result.update(
                    ok=False, status="failed", blocking=True, error=f"Shell checkpoint capture failed: {exc}",
                    archiveStartedAt=archive_started_at, archiveFinishedAt=utc_now_iso(), archiveElapsedMs=total_ms,
                    shellTiming={**baseline_timings, "flushMs": ms(flush_s), "gitMs": ms(git_s), "baselineTotalMs": total_ms},
                )
            self._append_checkpoint(result)
            if result.get("ok"):
                if result.get("executionId"):
                    with self._ports.state.checkpoint_storage_lock:
                        self._active_checkpoint_ids.add(result["id"])
                self._record_full_snapshot_baseline(directory.name, result["archiveBytes"] + baseline_object_bytes)
                self._ports.append_audit({"event": "checkpoint_created", "checkpoint": result})
                self.schedule_archive_prune()
            return result

    def bind_shell_operation_checkpoint(self, checkpoint: dict[str, Any], session_id: str) -> dict[str, Any]:
        with self._ports.state.checkpoint_storage_lock:
            current = self._load_checkpoint(checkpoint["id"])
            if not session_id or not current or not current.get("shellOperation") or current.get("status") != "pending_shell":
                raise ValueError("Shell session cannot bind to this checkpoint.")
            if current.get("shellSessionId"):
                if current["shellSessionId"] != session_id:
                    raise ValueError("Shell checkpoint is already bound to another session.")
                return current
            bound = {**current, "shellSessionId": session_id}
            self._append_checkpoint(bound)
            self._active_checkpoint_ids.add(bound["id"])
            return bound

    def settle_shell_operation_checkpoint(
        self, checkpoint: dict[str, Any], *,
        refresh: Callable[[Path, list[str]], dict[str, Any]] | None = None,
        execute_elapsed_ms: float | None = None,
        launch_failed: bool = False,
    ) -> dict[str, Any]:
        from shell_operation_checkpoint import (
            GIT_INDEX_MEMBER, capture_git_index, capture_git_ref_state, git_index_changes,
            git_ref_states_differ, load_shell_baseline_state,
            orphaned_shell_meta, shell_file_changes,
        )

        with self._ports.state.checkpoint_storage_lock:
            current = self._load_checkpoint(checkpoint["id"])
            if not current or not current.get("shellOperation"):
                raise ValueError("Shell checkpoint could not be loaded for settlement.")
            if current.get("status") != "pending_shell":
                return current
            if not current.get("shellSessionId"):
                if launch_failed:
                    return self._publish_shell_completion({
                        **current, "status": "ready", "shellSettledAt": utc_now_iso(),
                        "shellChanges": {}, "shellGuards": {}, "shellDirectories": {},
                    })
                raise ValueError("Shell checkpoint was not bound to a process session.")
        refresh_result = None
        project = Path(current["projectRoot"])
        timer = ShellSettleTimer()
        try:
            git_before = current.get("shellGitBefore")
            git_after = index_changes = None
            git_changed = False
            archive_path = self._resolve_checkpoint_archive_path(current, "archive")
            with SnapshotArchive(archive_path) as archive:
                references = ensure_dict(current.get("originalArchiveRefs"))
                baseline_state = load_shell_baseline_state(archive, current.get("shellStoragePath", ""), references)
                pass_timings: dict[str, Any] = {}
                changes, directories, immediate = shell_file_changes(
                    project, archive, current.get("shellStoragePath", ""), references,
                    baseline_state=baseline_state, timings=pass_timings,
                )
                timer.add_pass(pass_timings)
                orphaned_meta = orphaned_shell_meta(immediate, directories)
                touched = [name for name, value in immediate.items() if value["before"] != value["after"]]
                asset_paths = [name for name in [*touched, *directories] if self._shell_restore_touches_unity(current, [name])]
                if refresh is not None and asset_paths:
                    t_refresh = time.perf_counter()
                    try:
                        refresh_result = refresh(project, asset_paths)
                    except (OSError, RuntimeError, ValueError) as exc:
                        refresh_result = {"ok": False, "error": str(exc)}
                    timer.refresh_s = time.perf_counter() - t_refresh
                    if refresh_result.get("status") != "editor_closed_disk_only":
                        # Unity can generate .meta and dependent files while importing.
                        # Capture them in the same operation before publishing it as ready.
                        pass_timings = {}
                        changes, directories, immediate = shell_file_changes(
                            project, archive, current.get("shellStoragePath", ""), references,
                            baseline_state=baseline_state, timings=pass_timings,
                        )
                        timer.add_pass(pass_timings)
                if isinstance(git_before, Mapping):
                    t_git = time.perf_counter()
                    git_root = Path(str(git_before["gitRoot"]))
                    git_after = capture_git_ref_state(git_root, run_git)
                    if git_after is None or git_after["gitRoot"] != str(git_root):
                        raise RuntimeError("Git repository state could not be read after Shell execution.")
                    git_changed = git_ref_states_differ(git_before, git_after)
                    if GIT_INDEX_MEMBER in archive.NameToInfo:
                        index_changes = git_index_changes(archive.read(GIT_INDEX_MEMBER), capture_git_index(git_root, run_git))
                    timer.git_s = time.perf_counter() - t_git
            settled = {**current, "status": "ready", "shellSettledAt": utc_now_iso(),
                       "shellChanges": {name: value for name, value in changes.items() if value["before"] != value["after"]},
                       "shellGuards": {name: value for name, value in changes.items() if value["before"] == value["after"]},
                       "shellDirectories": directories,
                       "shellTiming": timer.finish(current.get("shellTiming"), execute_ms=execute_elapsed_ms),
                       "shellMetaWarnings": [f"{name} remained at its old path after the asset or folder was removed or moved. Unity may assign a new GUID. For moves or renames under Assets, use vrcforge_move_asset to preserve the original GUID."
                                             for name in orphaned_meta]}
            if isinstance(git_before, Mapping):
                settled["shellGitChanged"] = git_changed
                if (git_changed or index_changes) and git_after is not None:
                    settled["shellGitAfter"] = git_after
                if index_changes is not None:
                    settled["shellGitIndexChanges"] = index_changes
            step_changes = {name: value for name, value in sorted(immediate.items()) if value["before"] != value["after"]}
            if step_changes != settled["shellChanges"]:
                settled["shellStepChanges"] = step_changes
        except (OSError, ValueError, RuntimeError, KeyError, zipfile.BadZipFile) as exc:
            settled = {**current, "ok": False, "status": "shell_after_unknown", "error": f"Shell after-state capture failed: {exc}"}
        if refresh_result is not None:
            settled["shellUnityRefresh"] = refresh_result
        return self._publish_shell_completion(settled)

    def _publish_shell_completion(self, settled: dict[str, Any]) -> dict[str, Any]:
        with self._ports.state.checkpoint_storage_lock:
            try:
                self._append_checkpoint(settled)
            finally:
                self.release_checkpoint(settled["id"])
                if settled.get("status") != "ready":
                    self._archive_prune_baselines = None
        return settled

    @staticmethod
    def _shell_restore_touches_unity(checkpoint: dict[str, Any], files: Iterable[str]) -> bool:
        return bool(checkpoint.get("shellUnityProject") and any(name.split("/", 1)[0] in UNITY_PROJECT_CHECKPOINT_SCOPE for name in files))

    def _plan_shell_operation_restore(self, checkpoint: dict[str, Any]):
        from shell_operation_checkpoint import plan_shell_restore

        return plan_shell_restore(Path(checkpoint["projectRoot"]),
                                  {**checkpoint.get("shellGuards", {}), **checkpoint["shellChanges"]},
                                  checkpoint.get("shellStoragePath", ""))

    def _preview_shell_operation(self, checkpoint: dict[str, Any]) -> dict[str, Any]:
        from shell_operation_checkpoint import plan_git_index_restore, plan_git_ref_restore

        try:
            actionable, _, already, conflicts = self._plan_shell_operation_restore(checkpoint)
            git_changed = False
            git_already = False
            git_index_paths = []
            index_changes = checkpoint.get("shellGitIndexChanges")
            if checkpoint.get("shellGitChanged") or index_changes:
                git_before, git_after = checkpoint["shellGitBefore"], checkpoint["shellGitAfter"]
                git_changed, git_already, git_conflicts = plan_git_ref_restore(
                    git_before, git_after, run_git,
                )
                conflicts.extend(git_conflicts)
                if not git_conflicts and index_changes:
                    git_index_paths, index_conflicts = plan_git_index_restore(
                        Path(git_before["gitRoot"]), index_changes, run_git,
                    )
                    conflicts.extend(index_conflicts)
                elif (git_changed and "shellGitIndexChanges" not in checkpoint
                      and git_before["headCommit"] != git_after["headCommit"]):
                    conflicts.append({"path": ".git/index", "reason": "git_index_state_unavailable"})
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, zipfile.BadZipFile) as exc:
            return {"ok": False, "checkpoint": checkpoint, "error": str(exc)}
        return {"ok": True, "checkpoint": checkpoint, "strategy": "archive", "rollbackScope": "shell_operation",
                "warning": "Restoring archived files can overwrite later edits to files not listed in the Shell change summary.",
                "changedFiles": list(actionable), "changedDirectories": list(ensure_dict(checkpoint.get("shellDirectories"))),
                "alreadyRestoredFiles": already, "conflicts": conflicts, "workingTreeStatus": [],
                "unityRefreshPending": bool(checkpoint.get("shellPendingUnityRefresh")),
                **({"changedGitIndexPaths": git_index_paths} if checkpoint.get("shellGitIndexChanges") else {}),
                **({"gitRefsChanged": git_changed, "gitRefsAlreadyRestored": git_already} if checkpoint.get("shellGitChanged") else {})}

    def _restore_shell_operation(self, checkpoint: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
        try:
            plan = self._plan_shell_operation_restore(checkpoint)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, zipfile.BadZipFile) as exc:
            return {"ok": False, "checkpoint": checkpoint, "status": "not_executed", "error": str(exc)}
        offline_root = None
        if self._shell_restore_touches_unity(checkpoint, plan[0]):
            prepare = self._checkpoint_restore_prepare_handler
            offline_root, refusal = offline_restore.select_archive(checkpoint, params, prepare)
            if refusal:
                return refusal
            if offline_root is None and prepare is not None and self._checkpoint_restore_handler is None:
                return {"ok": False, "checkpoint": checkpoint, "status": "restore_prepare_failed",
                        "error": "Unity restore preparation is configured without a matching reload handler."}
        with (self._scan_mutation(checkpoint["projectRoot"], "vrcforge_restore_checkpoint"),
              offline_restore.publication_scope(offline_root)):
            result = self._execute_checkpoint_restore(checkpoint, {}, shell_plan=plan)
        pending = ensure_dict(checkpoint.get("shellPendingUnityRefresh"))
        # A history plan describes the current disk, not the original Shell's after-state.
        if checkpoint.get("restoreMode") == "history" and (pending or result.get("status") == "restored_unity_reload_failed"):
            checkpoint = self._load_checkpoint(checkpoint["id"])
        if result.get("status") == "restored_unity_reload_failed":
            refresh = {key: list(dict.fromkeys([*ensure_string_list(pending.get(key)), *ensure_string_list(result.get(key))]))
                       for key in ("restoredFiles", "deletedFiles")}
            if refresh != pending and any(refresh.values()):
                self._append_checkpoint({**checkpoint, "shellPendingUnityRefresh": refresh})
        elif pending and ensure_dict(result.get("unityReload")).get("ok") is True:
            self._append_checkpoint({**checkpoint, "shellPendingUnityRefresh": {}})
        if result.get("ok") and result.get("status") == "restored":
            result.update(committed=True, commitState="committed", persistenceState="persisted")
            self.schedule_archive_prune()
        return result

    def _restore_shell_archive(self, checkpoint: dict[str, Any], plan: tuple[dict, dict, list[str], list[dict[str, str]]],
                               safety: dict[str, Any]) -> dict[str, Any]:
        from shell_operation_checkpoint import read_shell_baseline, restore_git_index, restore_git_ref_state, shell_directory_path

        actionable, expected_current, already, conflicts = plan
        project = Path(checkpoint["projectRoot"])
        extra_excluded = checkpoint.get("shellStoragePath", "")
        to_create, to_remove, created, removed = {}, {}, [], []
        restored_git_refs: list[str] = []
        restored_git_index: list[str] = []
        git_already = False
        try:
            restored, deleted = [], []
            for name, existed in ensure_dict(checkpoint.get("shellDirectories")).items():
                try:
                    if not isinstance(existed, bool):
                        raise ValueError("Directory checkpoint has an invalid state.")
                    directory, current = shell_directory_path(project, name, extra_excluded)
                except (OSError, ValueError):
                    conflicts.append({"path": name, "reason": "current_directory_unavailable"})
                    continue
                if existed and not current:
                    to_create[name] = directory
                elif current and not existed:
                    to_remove[name] = directory
            files_to_remove = {name for name, row in actionable.items() if row[1] is None}
            conflict_paths = {entry["path"] for entry in conflicts}
            for name, directory in list(to_remove.items()):
                companion = name + ".meta"
                if companion not in files_to_remove and companion not in conflict_paths:
                    continue
                if companion in conflict_paths or any(
                    (_path_is_link_like(member) or not member.is_dir()) and member.relative_to(project).as_posix() not in files_to_remove
                    for member in directory.rglob("*")
                ):
                    to_remove.pop(name)
                    actionable.pop(companion, None)
                    conflicts.append({"path": name, "reason": "directory_contents_preserved"})
            if actionable or to_create:
                path = self._resolve_checkpoint_archive_path(checkpoint, "archive")
                references = ensure_dict(checkpoint.get("originalArchiveRefs"))
                with (SnapshotArchive(path) as archive,
                      self._referenced_archive_members(checkpoint) as original_members):
                    baseline = read_shell_baseline(archive, extra_excluded, references)
                    before = {name: row[1] for name, row in actionable.items()}
                    if any(digest != baseline.get(name) for name, digest in before.items()):
                        raise ValueError("Shell baseline differs from the settled before-state.")
                    archived = {
                        name: original_members[name][1] if name in original_members else archive.getinfo("before/" + name)
                        for name, digest in before.items() if digest is not None
                    }
                    current = {name: row[0] for name, row in actionable.items() if row[2] is not None}
                    restored, deleted = self._publish_project_archive_restore(
                        archive, archived, current, project, expected_current=expected_current,
                        source_checkpoint=checkpoint, safety=safety,
                        shell_directories=sorted(to_create.values(), key=lambda item: len(item.parts)),
                        original_members=original_members,
                    )
                    created = sorted(to_create)
            for name in sorted(to_remove, key=lambda item: item.count("/"), reverse=True):
                try:
                    directory, exists = shell_directory_path(project, name, extra_excluded)
                    if exists:
                        directory.rmdir()
                        removed.append(name)
                except (OSError, ValueError):
                    conflicts.append({"path": name, "reason": "directory_contents_preserved"})
            index_changes = checkpoint.get("shellGitIndexChanges")
            if checkpoint.get("shellGitChanged") or index_changes:
                git_before, git_after = checkpoint["shellGitBefore"], checkpoint["shellGitAfter"]
                restored_git_refs, git_already, git_conflicts = restore_git_ref_state(
                    git_before, git_after, run_git,
                )
                conflicts.extend(git_conflicts)
                if not git_conflicts and index_changes:
                    try:
                        restored_git_index, index_conflicts = restore_git_index(
                            Path(git_before["gitRoot"]), index_changes, run_git,
                        )
                        conflicts.extend(index_conflicts)
                    except (OSError, RuntimeError, ValueError) as exc:
                        conflicts.append({"path": ".git/index", "reason": "git_index_restore_failed", "error": str(exc)})
                elif ("HEAD" in restored_git_refs and "shellGitIndexChanges" not in checkpoint
                      and git_before["headCommit"] != git_after["headCommit"]):
                    conflicts.append({"path": ".git/index", "reason": "git_index_state_unavailable"})
        except restore_safety.SafetyBackupError as exc:
            return restore_safety.failed_backup(checkpoint, exc, safety)
        except (OSError, ValueError, RuntimeError, KeyError, zipfile.BadZipFile) as exc:
            return {"ok": False, "checkpoint": checkpoint, "status": "restore_failed", "error": f"Operation restore failed: {exc}"}
        mutated = bool(restored or deleted or created or removed or restored_git_refs or restored_git_index)
        result = {"ok": True, "checkpoint": checkpoint, "status": "partial" if conflicts else "restored",
                  "restoredFiles": restored, "deletedFiles": deleted, "restoredFileCount": len(restored),
                  "deletedFileCount": len(deleted), "alreadyRestoredFiles": already, "conflicts": conflicts,
                  "restoredDirectories": created, "deletedDirectories": removed,
                  **({"restoredGitRefs": restored_git_refs} if checkpoint.get("shellGitChanged") or restored_git_refs else {}),
                  **({"restoredGitIndexPaths": restored_git_index} if checkpoint.get("shellGitIndexChanges") else {}),
                  **({"gitRefsAlreadyRestored": True} if git_already and checkpoint.get("shellGitChanged") else {}),
                  "mutationStarted": mutated,
                  "mutationApplied": mutated}
        if conflicts:
            result.update(partialRestore=True, committed=False, commitState="partial" if result["mutationApplied"] else "not_started",
                          checkpointRecoveryRequired=True)
        return result

    def _create_project_chat_checkpoint(self, project_root: Path, record: dict[str, Any]) -> dict[str, Any]:
        """Archive only the project-owned chat store, never the whole hidden directory."""

        with self._project_chat_checkpoint_lock:
            return self._create_project_chat_checkpoint_locked(project_root, record)

    def _create_project_chat_checkpoint_locked(self, project_root: Path, record: dict[str, Any]) -> dict[str, Any]:
        """Create a project-chat archive while holding the host writer lock."""

        checkpoint_id = str(record["id"])
        archive_dir = self._ports.checkpoint_store_dir() / self._checkpoint_project_key(project_root)
        archive_path = archive_dir / f"{checkpoint_id}.zip"
        temp_path = archive_path.with_suffix(".zip.tmp")
        source = project_root / Path(*PurePosixPath(PROJECT_CHAT_CHECKPOINT_MEMBER).parts)
        source_existed = source.exists()
        source_bytes = b""
        try:
            hidden_root = source.parent
            if (os.path.lexists(hidden_root) and _path_is_link_like(hidden_root)) or (
                os.path.lexists(source) and _path_is_link_like(source)
            ):
                raise ValueError("Project chat checkpoint refuses linked or reparse-point paths.")
            if source_existed:
                if not source.is_file():
                    raise ValueError("Project chat store is not a regular file.")
                source_bytes = source.read_bytes()
            expected_digest = str(record.get("expectedSourceDigest") or "")
            current_digest = hashlib.sha256(source_bytes).hexdigest() if source_existed else ""
            if not record.get("safetyBackupForCheckpointId") and (
                not re.fullmatch(r"[0-9a-f]{64}", expected_digest) or not source_existed or current_digest != expected_digest
            ):
                raise ValueError("Project chat store changed after the approval snapshot; retry recovery from a fresh scan.")
            archive_dir.mkdir(parents=True, exist_ok=True)
            if temp_path.exists():
                temp_path.unlink()
            with zipfile.ZipFile(temp_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
                if source_existed:
                    archive.writestr(PROJECT_CHAT_CHECKPOINT_MEMBER, source_bytes)
            fsync_file_path(temp_path)
            replace_with_retry(temp_path, archive_path)
            fsync_directory_best_effort(archive_path.parent)
        except Exception as exc:  # noqa: BLE001
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
            record.update(
                {
                    "ok": False,
                    "blocking": True,
                    "status": "failed",
                    "strategy": "project_chat_archive",
                    "archivePath": str(archive_path),
                    "pathspecs": [PROJECT_CHAT_CHECKPOINT_MEMBER],
                    "sourceExisted": source_existed,
                    "error": f"Project chat checkpoint failed: {exc}",
                }
            )
            self._append_checkpoint(record)
            return record

        record.update(
            {
                "ok": True,
                "status": "ready",
                "strategy": "project_chat_archive",
                "archivePath": str(archive_path),
                "pathspecs": [PROJECT_CHAT_CHECKPOINT_MEMBER],
                "sourceExisted": source_existed,
                "sourceDigest": current_digest,
                "fileCount": int(source_existed),
                "uncompressedBytes": len(source_bytes),
            }
        )
        record["rollbackCoverageAudit"] = self._build_checkpoint_rollback_coverage_audit(record, phase="checkpoint")
        self._append_checkpoint(record)
        self._ports.append_audit({"event": "checkpoint_created", "checkpoint": record})
        self.schedule_archive_prune()
        return record

    def settle_archive_checkpoint(self, checkpoint: dict[str, Any]) -> dict[str, Any]:
        with self.project_storage_scope(checkpoint["projectRoot"]):
            cid = checkpoint["id"]
            try:
                if not self.is_checkpoint_active(cid):
                    current = self._load_checkpoint(cid)
                    if current and isinstance(current.get("fileChanges"), dict):
                        return current
                path = self._resolve_checkpoint_archive_path(checkpoint, "archive")
                scan = partial(self._iter_archive_project_files, excluded=checkpoint.get("skippedBrokenLinks", ()))
                settled = capture_operation(checkpoint, path, scan)
                self._append_checkpoint(settled)
                return settled
            except Exception as exc:
                # Desktop inputs and background job callbacks also settle here, outside a write request.
                self._archive_prune_baselines = None
                return {**checkpoint, "afterStateError": str(exc)}
            finally:
                self.release_checkpoint(cid)

    def _create_archive_checkpoint(
        self, project_root: Path, record: dict[str, Any], *, exact_files: list[str] | None = None,
        restore_files: dict[str, str | None] | None = None, restore_links: dict | None = None,
    ) -> dict[str, Any]:
        checkpoint_id = str(record["id"])
        project_key = self._checkpoint_project_key(project_root)
        archive_dir = self._ports.checkpoint_store_dir() / project_key
        archive_path = archive_dir / f"{checkpoint_id}.zip"
        temp_path = archive_path.with_suffix(".zip.tmp")
        from backend.unity.footprint import is_asset_footprint, validate_asset_footprint
        footprint = is_asset_footprint(record)
        footprint_scope = None
        if footprint or (exact_files is None and record.get("archiveFiles") == []):
            try:
                if exact_files is not None:
                    raise ValueError("Asset footprint and recovery exact_files cannot be combined.")
                footprint_scope = validate_asset_footprint(project_root, record, preparing=True)
            except (OSError, ValueError, TypeError) as exc:
                record.update(ok=False, blocking=True, status="failed", strategy="archive",
                              archivePath=str(archive_path), error=f"Exact asset footprint checkpoint rejected: {exc}")
                self._append_checkpoint(record)
                return record
        requested_files = ensure_string_list(exact_files if exact_files is not None else record.get("archiveFiles"))
        archive_files: list[str] = []
        project_base = Path(os.path.abspath(project_root))
        if restore_files is not None:
            if not restore_files or not record.get("safetyBackupForCheckpointId"):
                raise ValueError("Missing restore safety scope.")
            if not record.get("shellOperation"):
                archive_files = list(restore_files)
        elif footprint_scope is not None:
            archive_files = list(footprint_scope["archiveFiles"])
        elif requested_files:
            for name in requested_files:
                members = checkpoint_file_members(project_base, name, exact=exact_files is not None)
                if not members:
                    archive_files = []
                    break
                archive_files.extend(members)
            archive_files = list(dict.fromkeys(archive_files))
        if exact_files is not None and not archive_files:
            record.update({
                "ok": False, "blocking": True, "status": "failed", "strategy": "archive",
                "archivePath": str(archive_path), "archiveFiles": requested_files,
                "error": "Exact recovery backup scope is invalid or a scoped file is unavailable; no archive was created.",
            })
            self._append_checkpoint(record)
            return record
        if requested_files and not archive_files and not footprint:
            record.pop("archiveFiles", None)
            record["archiveScopeFallbackReason"] = "target_or_metadata_unavailable"
        if restore_files is not None:
            pathspecs = (list(UNITY_PROJECT_CHECKPOINT_SCOPE) if record.get("shellOperation") else
                         sorted({name.partition("/")[0] for name in restore_files}))
        elif footprint:
            pathspecs = footprint_scope["pathspecs"]
        elif archive_files:
            pathspecs = [name for name in UNITY_PROJECT_CHECKPOINT_SCOPE if (project_root / name).is_dir()]
        else:
            pathspecs = []  # Filled by the same traversal that captures the full snapshot.
        checkpoint_scope = footprint_scope or {
            "kind": "unity_project_files" if archive_files else "unity_project_top_level",
            "pathspecs": pathspecs,
            **({"archiveFiles": archive_files} if archive_files else {}),
        }
        archive_started_at = utc_now_iso()
        archive_started_clock = time.perf_counter()
        file_count = total_bytes = 0
        walk_s = read_s = compress_s = flush_s = 0.0
        is_full_snapshot = not (archive_files or footprint or restore_files)
        directories = [] if (is_full_snapshot and record.get("restoreMode") == "operation") else None
        skipped_links: list[str] = []
        failure = None
        try:
            archive_dir.mkdir(parents=True, exist_ok=True)
            if temp_path.exists():
                temp_path.unlink()
            with snapshot_volume_cache(), SnapshotArchive(
                temp_path, "w", full=is_full_snapshot, directories=directories,
            ) as archive:
                if restore_files is not None:
                    file_count, total_bytes = restore_safety.save_current_files(archive, project_base, record, restore_files)
                else:
                    sources = (
                        [(project_base / Path(*PurePosixPath(name).parts), name) for name in archive_files]
                        if archive_files or footprint else
                        self._iter_archive_project_files(
                            project_base, UNITY_PROJECT_CHECKPOINT_SCOPE, directories, present_roots=pathspecs,
                            skipped_links=skipped_links, links=archive.links, allowed_links=restore_links,
                            excluded=record.get("skippedBrokenLinks", ()) if restore_links is not None else (),
                        )
                    )
                    for source, relative in sources:
                        _, size = archive.add_file(source, relative)
                        file_count += 1
                        total_bytes += size
            metrics = archive.metrics
            read_s, compress_s = metrics["readMs"] / 1000, metrics["compressMs"] / 1000
            walk_s = time.perf_counter() - archive_started_clock - read_s - compress_s - metrics["hashMs"] / 1000
            t_flush = time.perf_counter()
            fsync_file_path(temp_path)
            replace_with_retry(temp_path, archive_path)
            fsync_directory_best_effort(archive_path.parent)
            flush_s = time.perf_counter() - t_flush
        except Exception as exc:  # noqa: BLE001
            try:
                if temp_path.exists():
                    temp_path.unlink()
            except OSError:
                pass
            failure = f"Archive checkpoint failed: {exc}"

        total_s = time.perf_counter() - archive_started_clock
        record.update(
            strategy="archive", archivePath=str(archive_path), pathspecs=pathspecs, checkpointScope=checkpoint_scope,
            archiveStartedAt=archive_started_at, archiveFinishedAt=utc_now_iso(), archiveElapsedMs=ms(total_s),
            archiveTiming=finalize_archive_timing(walk_s=walk_s, read_s=read_s, compress_s=compress_s,
                                                  flush_s=flush_s, total_s=total_s),
        )
        if archive_files or footprint:
            record["archiveFiles"] = archive_files
        if skipped_links:
            record["skippedBrokenLinks"] = skipped_links
        if failure:
            record.update(ok=False, blocking=True, status="failed", error=failure,
                          archiveBytes=temp_path.stat().st_size if temp_path.exists() else 0)
            self._append_checkpoint(record)
            return record
        record.update(ok=True, status="pending_operation" if record.get("restoreMode") == "operation" else "ready",
                      fileCount=file_count, uncompressedBytes=total_bytes, archiveBytes=archive_path.stat().st_size)
        record["archiveTiming"].update(metrics)
        record["parentCheckpointId"] = archive.parent_id
        record["storedBytes"] = metrics["storedBytes"]
        record["rollbackCoverageAudit"] = self._build_checkpoint_rollback_coverage_audit(record, phase="checkpoint")
        self._append_checkpoint(record)
        if record.get("executionId") and (record["status"] == "pending_operation" or footprint):
            with self._ports.state.checkpoint_storage_lock:
                self._active_checkpoint_ids.add(record["id"])
        if is_full_snapshot:
            self._record_full_snapshot_baseline(project_key, record["archiveBytes"] + archive.unique_object_bytes)
        self._ports.append_audit({"event": "checkpoint_created", "checkpoint": record})
        self.schedule_archive_prune()
        return record

    def _create_scene_precision_checkpoint(
        self,
        project_root: Path,
        record: dict[str, Any],
    ) -> dict[str, Any]:
        resolved_root = Path(project_root).resolve()
        scene_path = str(record.get("scenePath") or "")
        session_token = str(record.get("sessionToken") or record.get("coreInstanceId") or "")
        resolved_status = (
            "ready"
            if record.get("status") == "ready" and record.get("journalBound") is True
            else "pending_journal"
        )
        record.update(
            {
                "ok": True,
                "status": resolved_status,
                "strategy": "scene_precision",
                "projectRoot": str(resolved_root),
                "rollbackScope": "scene_in_memory",
                "touchesDiskFiles": False,
                "scenePath": "" if scene_path.startswith("untitled:") else scene_path,
                "sceneGuid": str(record.get("sceneGuid") or ""),
                "sessionToken": session_token,
                "coreInstanceId": session_token,
                "sceneMutationJournalId": str(record.get("sceneMutationJournalId") or ""),
                "sceneMutationJournalIds": ensure_string_list(record.get("sceneMutationJournalIds")),
                "journalBound": bool(record.get("journalBound", False)),
                "consumedAt": "",
                "pathspecs": [],
            }
        )
        record.pop("expiresAt", None)
        record["rollbackCoverageAudit"] = self._build_scene_precision_rollback_coverage_audit(
            record, phase="checkpoint"
        )
        self._append_checkpoint(record)
        return record

    def _restore_scene_precision_checkpoint(self, checkpoint: dict[str, Any]) -> dict[str, Any]:
        notice = "改动在内存里，场景还没保存"
        if checkpoint.get("noOp") is True:
            consumed_at = utc_now_iso()
            consumed_record = {**checkpoint, "consumedAt": consumed_at, "status": "consumed"}
            self._append_checkpoint(consumed_record)
            return {
                "ok": True,
                "restored": True,
                "checkpointId": str(checkpoint.get("id") or ""),
                "checkpoint": consumed_record,
                "strategy": "scene_precision",
                "rollbackScope": "scene_in_memory",
                "touchesDiskFiles": False,
                "status": "rolled_back",
                "revertedItems": [],
                "revertedCount": 0,
                "skippedUserEdits": [],
                "skippedCount": 0,
                "partialRestore": False,
                "snapshotLost": False,
                "sceneSaved": False,
                "saved": False,
                "persistenceState": "in_memory",
                "sceneSaveNotice": notice,
                "note": notice,
            }
        callback = self._scene_precision_rollback_handler
        if callback is None:
            error_msg = "not_executed / 快照已丢失：Unity 内存场景回滚处理器未连接，未执行回滚。"
            return {
                "ok": False,
                "checkpoint": checkpoint,
                "strategy": "scene_precision",
                "status": "not_executed",
                "reason": "快照已丢失",
                "errorCode": "scene_snapshot_lost",
                "error": error_msg,
                "message": error_msg,
                "what": "场景内存回滚未执行。",
                "why": error_msg,
                "next": {"action": "follow_instruction", "instruction": "请先读回当前场景状态确认对象与属性，再决定是否重新调整。"},
                "snapshotLost": True,
                "partialRestore": False,
                "mutationStarted": False,
                "sceneSaved": False,
                "saved": False,
            }
        project_root = Path(str(checkpoint.get("projectRoot") or ""))
        try:
            rollback_result = ensure_dict(callback(project_root, checkpoint))
        except Exception as exc:  # noqa: BLE001
            error_msg = f"not_executed / 快照已丢失：{exc}"
            return {
                "ok": False,
                "checkpoint": checkpoint,
                "strategy": "scene_precision",
                "status": "not_executed",
                "reason": "快照已丢失",
                "errorCode": "scene_snapshot_lost",
                "error": error_msg,
                "message": error_msg,
                "what": "场景内存回滚未执行。",
                "why": error_msg,
                "next": {"action": "follow_instruction", "instruction": "请先读回当前场景状态确认对象与属性，再决定是否重新调整。"},
                "snapshotLost": True,
                "partialRestore": False,
                "mutationStarted": False,
                "sceneSaved": False,
                "saved": False,
            }
        if rollback_result.get("ok") is True:
            consumed_at = utc_now_iso()
            consumed_record = {**checkpoint, "consumedAt": consumed_at, "status": "consumed"}
            self._append_checkpoint(consumed_record)
            return map_scene_precision_restore_result(checkpoint, consumed_record, rollback_result, notice)
        error_code = str(rollback_result.get("errorCode") or rollback_result.get("code") or "scene_snapshot_lost")
        partial_restore = bool(rollback_result.get("partialRestore", False))
        mutation_started = bool(rollback_result.get("mutationStarted", False))
        raw_status = str(rollback_result.get("status") or "").strip().casefold()
        rollback_started = partial_restore or mutation_started or raw_status == "rollback_failed"
        resolved_status = "rollback_failed" if rollback_started else str(rollback_result.get("status") or "not_executed")
        if not rollback_started and resolved_status not in {"not_executed", "denied"}:
            resolved_status = "not_executed"
        default_reason = (
            "回滚中途异常，场景状态不确定"
            if rollback_started
            else "该一次性场景回滚点已被使用"
            if error_code == "scene_rollback_already_consumed"
            else "快照已丢失"
        )
        reason = str(rollback_result.get("reason") or default_reason)
        error_msg = str(
            rollback_result.get("error")
            or rollback_result.get("message")
            or (
                "rollback_failed / 回滚中途异常，场景状态不确定。"
                if rollback_started
                else "not_executed / 快照已丢失：内存场景快照不可用，未执行回滚。"
            )
        )
        return {
            "ok": False,
            "checkpoint": checkpoint,
            "strategy": "scene_precision",
            "status": resolved_status,
            "reason": reason,
            "errorCode": error_code,
            "error": error_msg,
            "message": error_msg,
            "what": str(rollback_result.get("what") or ("场景内存回滚中途失败。" if rollback_started else "场景内存回滚未执行。")),
            "why": str(rollback_result.get("why") or error_msg),
            "next": rollback_result.get("next") or {
                "action": "follow_instruction",
                "instruction": "请先读回当前场景状态确认对象与属性，再决定后续操作。",
            },
            "snapshotLost": bool(rollback_result.get("snapshotLost", not rollback_started and error_code == "scene_snapshot_lost")),
            "partialRestore": partial_restore,
            "mutationStarted": mutation_started,
            "sceneSaved": False,
            "saved": False,
            "unitySceneRollback": rollback_result,
        }

    def _build_scene_precision_rollback_coverage_audit(
        self,
        checkpoint: dict[str, Any],
        phase: str,
        restore_payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        restore_payload = restore_payload or {}
        journal_ids = ensure_string_list(checkpoint.get("sceneMutationJournalIds"))
        single_id = str(checkpoint.get("sceneMutationJournalId") or "").strip()
        if single_id and single_id not in journal_ids:
            journal_ids.append(single_id)
        checks = [
            {
                "id": "scene_in_memory_precision",
                "title": "Scene in-memory precision mutation journal",
                "status": "covered" if (journal_ids or checkpoint.get("noOp") is True or phase == "checkpoint") else "missing",
                "rollbackScope": "scene_in_memory",
                "touchesDiskFiles": False,
                "scenePath": str(checkpoint.get("scenePath") or ""),
                "journalEntryIds": journal_ids,
            }
        ]
        if phase == "restore":
            checks.append(
                {
                    "id": "scene_precision_restore_applied",
                    "title": "Precision in-memory scene rollback applied",
                    "status": "passed" if restore_payload.get("ok") else "failed",
                    "revertedCount": int(restore_payload.get("revertedCount") or 0),
                    "skippedCount": int(restore_payload.get("skippedCount") or 0),
                }
            )
        return {
            "ok": True,
            "schema": ROLLBACK_COVERAGE_AUDIT_SCHEMA,
            "phase": phase,
            "gateStatus": "ready",
            "rollbackScope": "scene_in_memory",
            "touchesDiskFiles": False,
            "pathspecs": [],
            "checks": checks,
            "blockingGaps": [],
            "todos": [],
            "caveats": [
                "Precision scene rollback operates purely in Unity memory without touching disk .unity files and skips fields or created objects modified later by the user."
            ],
        }

    def _create_local_state_checkpoint(self, record: dict[str, Any]) -> dict[str, Any]:
        with self._ports.state.skill_package_write_lock, self._ports.skills.write_lock:
            return self._create_local_state_checkpoint_locked(record)

    def _create_local_state_checkpoint_locked(self, record: dict[str, Any]) -> dict[str, Any]:
        checkpoint_id = str(record["id"])
        archive_dir = self._ports.checkpoint_store_dir() / "local-state"
        archive_path = archive_dir / f"{checkpoint_id}.zip"
        temp_path = archive_path.with_suffix(".zip.tmp")
        roots = self._local_state_checkpoint_roots()
        state_roots: list[dict[str, Any]] = []
        file_count = 0
        total_bytes = 0
        try:
            archive_dir.mkdir(parents=True, exist_ok=True)
            if temp_path.exists():
                temp_path.unlink()
            with zipfile.ZipFile(temp_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1, strict_timestamps=False) as archive:
                for scope, root in roots.items():
                    if os.path.lexists(root) and (_path_is_link_like(root) or not root.is_dir()):
                        raise ValueError(f"Local state root is not a regular directory: {root}")
                    resolved = root.resolve()
                    root_file_count = 0
                    root_directory_count = 0
                    if resolved.exists():
                        for source in sorted(resolved.rglob("*")):
                            if _path_is_link_like(source):
                                raise ValueError(f"Refusing to checkpoint linked local state path: {source}")
                            relative = f"{scope}/{source.relative_to(resolved).as_posix()}"
                            if source.is_dir():
                                directory_info = zipfile.ZipInfo(relative.rstrip("/") + "/")
                                directory_info.external_attr = (stat.S_IFDIR | 0o755) << 16
                                archive.writestr(directory_info, b"")
                                root_directory_count += 1
                                continue
                            if not source.is_file():
                                continue
                            archive.write(source, relative)
                            size = source.stat().st_size
                            file_count += 1
                            root_file_count += 1
                            total_bytes += size
                    state_roots.append(
                        {
                            "id": scope,
                            "path": str(resolved),
                            "exists": resolved.exists(),
                            "fileCount": root_file_count,
                            "directoryCount": root_directory_count,
                        }
                    )
            fsync_file_path(temp_path)
            replace_with_retry(temp_path, archive_path)
            fsync_directory_best_effort(archive_path.parent)
        except Exception as exc:  # noqa: BLE001
            try:
                if temp_path.exists():
                    temp_path.unlink()
            except OSError:
                pass
            record.update(
                {
                    "ok": False,
                    "blocking": True,
                    "status": "failed",
                    "strategy": "local_state_archive",
                    "archivePath": str(archive_path),
                    "pathspecs": list(LOCAL_STATE_CHECKPOINT_SCOPE),
                    "stateRoots": state_roots,
                    "error": f"Local state checkpoint failed: {exc}",
                }
            )
            self._append_checkpoint(record)
            return record

        record.update(
            {
                "ok": True,
                "status": "ready",
                "strategy": "local_state_archive",
                "archivePath": str(archive_path),
                "pathspecs": list(LOCAL_STATE_CHECKPOINT_SCOPE),
                "stateRoots": state_roots,
                "fileCount": file_count,
                "uncompressedBytes": total_bytes,
            }
        )
        record["rollbackCoverageAudit"] = self._build_checkpoint_rollback_coverage_audit(record, phase="checkpoint")
        self._append_checkpoint(record)
        self._ports.append_audit({"event": "checkpoint_created", "checkpoint": record})
        return record

    def _checkpoint_project_key(self, project_root: Path) -> str:
        return hashlib.sha256(normalize_filesystem_path(str(project_root)).encode("utf-8")).hexdigest()[:16]

    def _resolve_checkpoint_archive_path(self, checkpoint: dict[str, Any], expected_strategy: str) -> Path:
        strategy = str(checkpoint.get("strategy") or "")
        if strategy != expected_strategy:
            raise ValueError("Checkpoint strategy does not match archive type.")
        checkpoint_id = str(checkpoint.get("id") or "").strip()
        if not checkpoint_id or not re.fullmatch(r"[A-Za-z0-9_.-]+", checkpoint_id) or checkpoint_id in {".", ".."}:
            raise ValueError("Checkpoint id is invalid.")
        raw_archive = str(checkpoint.get("archivePath") or "").strip()
        if not raw_archive:
            raise ValueError("Checkpoint archive path is missing.")

        archive_path = Path(raw_archive).resolve()
        store_root = self._ports.checkpoint_store_dir().resolve()
        if not is_path_within(archive_path, store_root) and store_root == self._ports.default_checkpoint_store_dir().resolve():
            from vrcforge_runtime_paths import rebase_migrated_archive
            archive_path = rebase_migrated_archive(archive_path, store_root)
        if not is_path_within(archive_path, store_root):
            raise ValueError("Checkpoint archive is outside configured storage.")
        if archive_path.name != f"{checkpoint_id}.zip":
            raise ValueError("Checkpoint archive filename does not match checkpoint id.")

        if expected_strategy in {"archive", "project_chat_archive"}:
            project_root_text = str(checkpoint.get("projectRoot") or "").strip()
            if not project_root_text:
                raise ValueError("Checkpoint project root is missing.")
            expected_parent = (store_root / self._checkpoint_project_key(Path(project_root_text).resolve())).resolve()
            if archive_path.parent != expected_parent:
                raise ValueError("Checkpoint archive does not match the recorded project root.")
        elif expected_strategy == "local_state_archive":
            expected_parent = (store_root / "local-state").resolve()
            if archive_path.parent != expected_parent:
                raise ValueError("Local state archive is outside its managed storage folder.")
        return archive_path

    def _normalize_project_archive_member(self, name: str, allowed_roots: set[str]) -> str:
        text = str(name or "").replace("\\", "/")
        member = PurePosixPath(text)
        parts = member.parts
        if (
            len(parts) < 2
            or member.is_absolute()
            or Path(str(name)).is_absolute()
            or looks_like_absolute_path(text)
            or parts[0] not in allowed_roots
            or any(part in {"", ".", ".."} for part in parts)
        ):
            raise ValueError(f"Unsafe archive member: {name}")
        return member.as_posix()

    def _project_chat_checkpoint_source(self, checkpoint: dict[str, Any]) -> Path:
        project_root = Path(str(checkpoint.get("projectRoot") or "")).resolve()
        hidden_root = project_root / ".vrcforge"
        raw_source = hidden_root / "chat-transcripts.json"
        if (os.path.lexists(hidden_root) and _path_is_link_like(hidden_root)) or (
            os.path.lexists(raw_source) and _path_is_link_like(raw_source)
        ):
            raise ValueError("Project chat checkpoint target is linked or a reparse point.")
        source = raw_source.resolve()
        if not is_path_within(source, project_root) or source.parent != hidden_root.resolve():
            raise ValueError("Project chat checkpoint target is unsafe.")
        return source

    def _read_project_chat_checkpoint_bytes(self, checkpoint: dict[str, Any]) -> bytes | None:
        archive_path = self._resolve_checkpoint_archive_path(checkpoint, "project_chat_archive")
        expected_exists = checkpoint.get("sourceExisted") is True
        with zipfile.ZipFile(archive_path, "r") as archive:
            if archive.testzip() is not None:
                raise ValueError("archive CRC validation failed")
            members = [info for info in archive.infolist() if not info.is_dir()]
            expected_names = [PROJECT_CHAT_CHECKPOINT_MEMBER] if expected_exists else []
            if [info.filename for info in members] != expected_names:
                raise ValueError("Project chat checkpoint members do not match metadata.")
            if not expected_exists:
                return None
            data = archive.read(PROJECT_CHAT_CHECKPOINT_MEMBER)
        digest = str(checkpoint.get("sourceDigest") or "")
        if not re.fullmatch(r"[0-9a-f]{64}", digest) or hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("Project chat checkpoint digest verification failed.")
        return data

    def _preview_project_chat_checkpoint(self, checkpoint: dict[str, Any]) -> dict[str, Any]:
        with self._project_chat_checkpoint_lock:
            return self._preview_project_chat_checkpoint_locked(checkpoint)

    def _preview_project_chat_checkpoint_locked(self, checkpoint: dict[str, Any]) -> dict[str, Any]:
        try:
            source = self._project_chat_checkpoint_source(checkpoint)
            archived = self._read_project_chat_checkpoint_bytes(checkpoint)
            current = source.read_bytes() if source.is_file() else None
            changed = [] if current == archived else [
                f"{'A' if archived is None else 'D' if current is None else 'M'}\t{PROJECT_CHAT_CHECKPOINT_MEMBER}"
            ]
            return {
                "ok": True,
                "checkpoint": checkpoint,
                "changedFiles": changed,
                "workingTreeStatus": changed,
                "rollbackCoverageAudit": self._build_checkpoint_rollback_coverage_audit(checkpoint, phase="preview"),
                "error": "",
            }
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "checkpoint": checkpoint, "error": str(exc)}

    def _restore_project_chat_checkpoint(self, checkpoint: dict[str, Any], safety: dict) -> dict[str, Any]:
        with self._project_chat_checkpoint_lock:
            return self._restore_project_chat_checkpoint_locked(checkpoint, safety)

    def _restore_project_chat_checkpoint_locked(self, checkpoint: dict[str, Any], safety: dict) -> dict[str, Any]:
        try:
            source = self._project_chat_checkpoint_source(checkpoint)
            archived = self._read_project_chat_checkpoint_bytes(checkpoint)
            restored: list[str] = []
            deleted: list[str] = []
            if not safety and (source.exists() or archived is not None):
                safety.update(self._create_project_chat_checkpoint_locked(
                    Path(checkpoint["projectRoot"]), restore_safety.safety_record(checkpoint),
                ))
                if not safety.get("ok"):
                    return restore_safety.failed_backup(checkpoint, safety.get("error"), safety)
            if archived is None:
                if source.exists():
                    source.unlink()
                    fsync_directory_best_effort(source.parent)
                    deleted.append(PROJECT_CHAT_CHECKPOINT_MEMBER)
            else:
                source.parent.mkdir(parents=True, exist_ok=True)
                temporary = source.with_name(f".{source.name}.{secrets.token_hex(8)}.restore.tmp")
                try:
                    with temporary.open("xb") as handle:
                        handle.write(archived)
                        flush_and_fsync(handle)
                    replace_with_retry(temporary, source)
                    fsync_directory_best_effort(source.parent)
                finally:
                    temporary.unlink(missing_ok=True)
                restored.append(PROJECT_CHAT_CHECKPOINT_MEMBER)
                digest = hashlib.sha256(archived).hexdigest()
                quarantine = source.with_name(f"{source.name}.vrcforge-quarantine-{digest[:16]}")
                if quarantine.exists() and not _path_is_link_like(quarantine) and quarantine.is_file():
                    if hashlib.sha256(quarantine.read_bytes()).hexdigest() == digest:
                        quarantine.unlink()
                        fsync_directory_best_effort(quarantine.parent)
            return {
                "ok": True,
                "checkpoint": checkpoint,
                "restoredFileCount": len(restored),
                "restoredFiles": restored,
                "deletedFileCount": len(deleted),
                "deletedFiles": deleted,
                "cleaned": deleted,
                "error": "",
            }
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "checkpoint": checkpoint, "error": f"Project chat restore failed: {exc}"}

    def _preview_archive_checkpoint(self, checkpoint: dict[str, Any]) -> dict[str, Any]:
        project_root = Path(str(checkpoint["projectRoot"])).resolve()
        archive_path = self._resolve_checkpoint_archive_path(checkpoint, "archive")
        pathspecs = ensure_string_list(checkpoint.get("pathspecs"))
        allowed = set(UNITY_PROJECT_CHECKPOINT_SCOPE)
        try:
            from backend.unity.footprint import is_asset_footprint, validate_asset_footprint
            footprint = is_asset_footprint(checkpoint)
            scope = validate_asset_footprint(Path(str(checkpoint["projectRoot"])), checkpoint) if footprint else None
            with SnapshotArchive(archive_path, "r") as archive:
                if checkpoint.get("restoreMode") == "operation":
                    actions, _, already, conflicts = operation_plan(checkpoint, archive)
                    changed = [("A" if before is None else "D" if current is None else "M") + "\t" + name
                               for name, (_, before, current) in sorted(actions.items())]
                    return {"ok": True, "checkpoint": checkpoint, "changedFiles": changed,
                            "workingTreeStatus": changed, "alreadyRestoredFiles": already, "conflicts": conflicts,
                            "afterStateSkippedFiles": checkpoint.get("afterStateSkippedFiles", []),
                            "rollbackCoverageAudit": self._build_checkpoint_rollback_coverage_audit(checkpoint, phase="preview")}
                archived: dict[str, tuple[int, int]] = {}
                for info in archive.infolist():
                    if info.is_dir():
                        continue
                    name = self._normalize_project_archive_member(info.filename, allowed)
                    if name in archived:
                        raise ValueError(f"Duplicate archive member: {name}")
                    archived[name] = (info.file_size, info.CRC)
                with self._referenced_archive_members(checkpoint) as originals:
                    for name, (_, info) in originals.items():
                        if name in archived:
                            raise ValueError(f"Original checkpoint reference duplicates an archive member: {name}")
                        archived[name] = (info.file_size, info.CRC)
            if footprint and set(archived) != set(scope["archiveFiles"]):
                raise ValueError("Asset footprint ZIP differs from its exact existing-file manifest.")
            current: dict[str, tuple[int, int]] = {}
            archive_files = ensure_string_list(checkpoint.get("archiveFiles"))
            sources = (
                [(project_root / Path(*PurePosixPath(name).parts), name)
                 for name in ([*scope["archiveFiles"], *scope["archiveAbsentFiles"]] if footprint else archive_files)]
                if archive_files or footprint else
                self._iter_archive_project_files(
                    project_root, pathspecs, excluded=checkpoint.get("skippedBrokenLinks", ()),
                    links=archive.links, baseline=archived,
                )
            )
            for source, relative in sources:
                if (archive_files or footprint) and not source.is_file():
                    continue
                crc = 0
                with source.open("rb") as handle:
                    while chunk := handle.read(1024 * 1024):
                        crc = zlib.crc32(chunk, crc)
                current[relative] = (source.stat().st_size, crc & 0xFFFFFFFF)
            changed = [f"M\t{name}" for name in sorted(archived.keys() & current.keys()) if archived[name] != current[name]]
            changed.extend(f"D\t{name}" for name in sorted(archived.keys() - current.keys()))
            changed.extend(f"A\t{name}" for name in sorted(current.keys() - archived.keys()))
            return {
                "ok": True,
                "checkpoint": checkpoint,
                "changedFiles": changed,
                "workingTreeStatus": changed,
                "rollbackCoverageAudit": self._build_checkpoint_rollback_coverage_audit(checkpoint, phase="preview"),
                "error": "",
            }
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "checkpoint": checkpoint, "error": str(exc)}

    def _preview_local_state_checkpoint(self, checkpoint: dict[str, Any]) -> dict[str, Any]:
        with self._ports.state.skill_package_write_lock, self._ports.skills.write_lock:
            return self._preview_local_state_checkpoint_locked(checkpoint)

    def _preview_local_state_checkpoint_locked(self, checkpoint: dict[str, Any]) -> dict[str, Any]:
        archive_path = self._resolve_checkpoint_archive_path(checkpoint, "local_state_archive")
        try:
            with zipfile.ZipFile(archive_path, "r") as archive:
                archived = {
                    info.filename: (info.file_size, info.CRC)
                    for info in archive.infolist()
                    if not info.is_dir()
                }
                for name in archived:
                    self._validate_local_state_archive_member(name)
            current = self._inspect_current_local_state()
            changed = [f"M\t{name}" for name in sorted(archived.keys() & current.keys()) if archived[name] != current[name]]
            changed.extend(f"D\t{name}" for name in sorted(archived.keys() - current.keys()))
            changed.extend(f"A\t{name}" for name in sorted(current.keys() - archived.keys()))
            return {
                "ok": True,
                "checkpoint": checkpoint,
                "changedFiles": changed,
                "workingTreeStatus": changed,
                "rollbackCoverageAudit": self._build_checkpoint_rollback_coverage_audit(checkpoint, phase="preview"),
                "error": "",
            }
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "checkpoint": checkpoint, "error": str(exc)}

    def _archive_reload_scene_error(
        self, checkpoint: dict[str, Any], scenes: list[str]
    ) -> dict[str, Any] | None:
        if not scenes:
            return None
        try:
            archive_path = self._resolve_checkpoint_archive_path(checkpoint, "archive")
            with SnapshotArchive(archive_path) as archive:
                members = {info.filename for info in archive.infolist() if not info.is_dir()}
                with self._referenced_archive_members(checkpoint) as originals:
                    members.update(originals)
            from backend.unity.footprint import is_asset_footprint
            footprint = is_asset_footprint(checkpoint)
            files = set(checkpoint_restore_file_scope(checkpoint) or [])
            roots = set(ensure_string_list(checkpoint.get("pathspecs")))
            project = Path(str(checkpoint["projectRoot"]))
            missing = []
            for scene in scenes:
                covered = scene in files if files or footprint else PurePosixPath(scene).parts[0] in roots
                if (covered and scene not in members) or (not covered and not (project / scene).is_file()):
                    missing.append(scene)
            if not missing:
                return None
            return {
                "ok": False, "checkpoint": checkpoint, "status": "restore_preflight_failed",
                "code": "checkpoint_scene_not_in_archive", "missingScenes": missing,
                "error": "Restore stopped before changing project files: these scenes would be unavailable: "
                    + ", ".join(missing)
                    + ". Open a saved scene included in this checkpoint, then retry. No alternative scene was selected.",
            }
        except (OSError, ValueError, zipfile.BadZipFile) as exc:
            return {"ok": False, "checkpoint": checkpoint, "status": "restore_preflight_failed",
                    "error": f"Cannot verify checkpoint scene availability before restore: {exc}"}

    @staticmethod
    def _iter_archive_project_files(
        project_root: Path, pathspecs: Iterable[str], directories: list[str] | None = None,
        *, links: dict, baseline: Iterable[str] = (), present_roots: list[str] | None = None,
        skipped_links: list[str] | None = None, excluded: Iterable[str] = (), allowed_links: dict | None = None,
    ) -> list[tuple[Path, str]]:
        from backend.approval.win_dir_scan import (
            FILE_ATTRIBUTE_DIRECTORY, FILE_ATTRIBUTE_REPARSE_POINT, WIN_BATCH_SCAN, iter_dir_entries,
        )

        def read_error(exc: OSError):
            raise exc

        root = Path(os.path.abspath(project_root))
        omitted = {root / name for name in excluded}

        scan_stat = partial(snapshot_entry_stat, root=root, links=links, skipped_links=skipped_links,
                            baseline=baseline, allowed_links=allowed_links)
        collected: list[tuple[Path, str]] = []
        visited_dirs: set[tuple[int, int]] = set()
        for name in pathspecs:
            base = root / name
            base_stat = None if base in omitted else scan_stat(base, optional=True)
            if base_stat is None or not stat.S_ISDIR(base_stat.st_mode):
                continue
            if present_roots is not None:
                present_roots.append(name)
            visited_dirs.add((int(base_stat.st_dev), int(base_stat.st_ino)))
            if WIN_BATCH_SCAN:
                stack: list[tuple[Path, str, int]] = [(base, name, int(base_stat.st_dev))]
                while stack:
                    cur_dir, cur_rel, cur_dev = stack.pop()
                    check_cancelled()
                    if directories is not None and cur_dir != base:
                        directories.append(cur_rel)
                    entries = iter_dir_entries(cur_dir)
                    entries.sort(key=lambda item: item[0])
                    child_dirs: list[tuple[Path, str, int]] = []
                    for entry_name, attrs, file_id in entries:
                        child_path = cur_dir / entry_name
                        if omitted and child_path in omitted:
                            continue
                        child_rel = f"{cur_rel}/{entry_name}"
                        if attrs & FILE_ATTRIBUTE_REPARSE_POINT:
                            target_stat = scan_stat(child_path)
                            if target_stat is None:
                                continue
                            if stat.S_ISDIR(target_stat.st_mode):
                                key = (int(target_stat.st_dev), int(target_stat.st_ino))
                                if key not in visited_dirs:
                                    visited_dirs.add(key)
                                    child_dirs.append((child_path, child_rel, int(target_stat.st_dev)))
                            elif stat.S_ISREG(target_stat.st_mode):
                                collected.append((child_path, child_rel))
                        elif attrs & FILE_ATTRIBUTE_DIRECTORY:
                            if file_id:
                                key = (cur_dev, file_id)
                            else:
                                dstat = child_path.stat()
                                key = (int(dstat.st_dev), int(dstat.st_ino))
                            if key not in visited_dirs:
                                visited_dirs.add(key)
                                child_dirs.append((child_path, child_rel, key[0]))
                        else:
                            collected.append((child_path, child_rel))
                    stack.extend(reversed(child_dirs))
                continue
            for dirpath, dirnames, filenames in os.walk(base, topdown=True, followlinks=True, onerror=read_error):
                check_cancelled()
                if directories is not None and Path(dirpath) != base:
                    directories.append(Path(dirpath).relative_to(root).as_posix())
                dirnames.sort()
                filenames.sort()
                kept_dirs: list[str] = []
                for dname in dirnames:
                    dpath = Path(dirpath) / dname
                    dstat = None if omitted and dpath in omitted else scan_stat(dpath)
                    if dstat is None or not stat.S_ISDIR(dstat.st_mode):
                        continue
                    key = (int(dstat.st_dev), int(dstat.st_ino))
                    if key not in visited_dirs:
                        visited_dirs.add(key)
                        kept_dirs.append(dname)
                dirnames[:] = kept_dirs
                for fname in filenames:
                    fpath = Path(dirpath) / fname
                    fstat = None if omitted and fpath in omitted else scan_stat(fpath)
                    if fstat is not None and stat.S_ISREG(fstat.st_mode):
                        collected.append((fpath, fpath.relative_to(root).as_posix()))
        collected.sort(key=lambda item: item[1])
        return collected

    def _restore_archive_checkpoint(self, checkpoint: dict[str, Any], safety: dict | None = None) -> dict[str, Any]:
        safety = {} if safety is None else safety
        project_root = Path(os.path.abspath(str(checkpoint["projectRoot"])))
        archive_path = self._resolve_checkpoint_archive_path(checkpoint, "archive")
        pathspecs = ensure_string_list(checkpoint.get("pathspecs"))
        allowed = set(UNITY_PROJECT_CHECKPOINT_SCOPE)
        if not pathspecs or any(name not in allowed for name in pathspecs):
            return {"ok": False, "checkpoint": checkpoint, "error": "Archive checkpoint pathspecs are unsafe."}
        try:
            from backend.unity.footprint import (
                is_asset_footprint, validate_asset_footprint,
                validate_created_asset_post_state, cleanup_absent_directories,
            )
            footprint = is_asset_footprint(checkpoint)
            footprint_root = Path(str(checkpoint["projectRoot"]))
            footprint_scope = validate_asset_footprint(footprint_root, checkpoint) if footprint else None
            asset_move = footprint and ensure_dict(checkpoint.get("assetFootprint")).get("assetMove")
            move_directories = []
            if asset_move and checkpoint.get("restoreMode") != "history":
                from unity_asset_move import verify_move_checkpoint_after_state

                move_directories = verify_move_checkpoint_after_state(footprint_root, checkpoint)
            with (SnapshotArchive(archive_path, "r") as archive,
                  self._referenced_archive_members(checkpoint) as original_members):
                members = [info for info in archive.infolist() if not info.is_dir()]
                archived: dict[str, zipfile.ZipInfo] = {}
                for info in members:
                    name = self._normalize_project_archive_member(info.filename, allowed)
                    if name in archived:
                        raise ValueError(f"Duplicate archive member: {name}")
                    archived[name] = info
                for name, (_, info) in original_members.items():
                    if name in archived:
                        raise ValueError(f"Original checkpoint reference duplicates an archive member: {name}")
                    archived[name] = info
                if footprint and set(archived) != set(footprint_scope["archiveFiles"]):
                    raise ValueError("Asset footprint ZIP differs from its exact existing-file manifest.")
                current: dict[str, Path] = {}
                archive_files = ensure_string_list(checkpoint.get("archiveFiles"))
                if checkpoint.get("restoreMode") == "operation":
                    actions, expected, already, conflicts = operation_plan(checkpoint, archive)
                    if refusal := restore_readback.transaction_conflict(checkpoint, conflicts):
                        return refusal
                    selected = {name: archived[name] for name, (_, before, _) in actions.items() if before is not None}
                    current = {name: target for name, (target, _, digest) in actions.items() if digest is not None}
                    restored, deleted = self._publish_project_archive_restore(
                        archive, selected, current, project_root, expected_current=expected,
                        source_checkpoint=checkpoint, safety=safety,
                    )
                    remove_created_directories(checkpoint, deleted)
                    return {"ok": True, "checkpoint": checkpoint, "restoredArchive": str(archive_path),
                            "restoredFiles": restored, "deletedFiles": deleted, "cleaned": deleted,
                            "afterStateSkippedFiles": checkpoint.get("afterStateSkippedFiles", []),
                            "restoredFileCount": len(restored), "deletedFileCount": len(deleted),
                            "mutationStarted": bool(actions), "mutationApplied": bool(actions),
                            "conflicts": conflicts, "alreadyRestoredFiles": already,
                            "partialRestore": bool(conflicts or checkpoint.get("afterStateSkippedFiles")),
                            "status": "partial" if conflicts or checkpoint.get("afterStateSkippedFiles") else "restored"}
                expected = None
                if footprint and checkpoint.get("restoreMode") == "history":
                    # Explicit replacement is still confined to the trusted existing/absent file list.
                    current = {name: footprint_root / name for name in checkpoint_restore_file_scope(checkpoint)
                               if (footprint_root / name).is_file()}
                elif footprint:
                    proof = checkpoint
                    if asset_move and checkpoint.get("createdAssetPostState") is None:
                        from unity_asset_move import expected_move_destination_state

                        proof = {**checkpoint, "createdAssetPostState": expected_move_destination_state(checkpoint, archive, archived)}
                    current = validate_created_asset_post_state(footprint_root, proof)
                    if "existingAssetPostState" in proof:
                        from shell_operation_checkpoint import shell_current_file
                        expected = {**proof["createdAssetPostState"], **proof["existingAssetPostState"]}
                        for name in footprint_scope["archiveFiles"]:
                            digest = shell_current_file(project_root, name)[1]
                            if digest == archive.digest(name):
                                current.pop(name, None)
                                archived.pop(name)
                                expected[name] = digest
                            elif digest != expected[name]:
                                raise ValueError(f"Existing asset changed after the operation: {name}")
                elif archive_files:
                    for name in archive_files:
                        target = Path(os.path.abspath(project_root.joinpath(*PurePosixPath(name).parts)))
                        if (not checkpoint_file_path(name)
                                or not is_lexical_path_within(target, project_root)):
                            raise ValueError(f"Unsafe restore target: {target}")
                        if target.is_file():
                            current[name] = target
                else:
                    for source, rel in self._iter_archive_project_files(
                        project_root, pathspecs, excluded=checkpoint.get("skippedBrokenLinks", ()),
                        links=archive.links, baseline=archived,
                    ):
                        current[rel] = source
                    # Include empty roots in the same reversible publication as file parents.
                    move_directories = [project_root / name for name in pathspecs if not (project_root / name).is_dir()]

                restored, deleted = self._publish_project_archive_restore(
                    archive, archived, current, project_root, shell_directories=move_directories, expected_current=expected,
                    original_members=original_members, source_checkpoint=checkpoint, safety=safety,
                )

                preserved = (restore_publication.finish_history(self, checkpoint)
                             if "interruptedPublication" in checkpoint else [])
                if footprint:
                    cleanup_absent_directories(footprint_root, checkpoint)
                elif not archive_files and deleted:
                    remove_created_directories(checkpoint, deleted, baseline=archive.directories)
            return {
                "ok": True,
                "checkpoint": checkpoint,
                "restoredArchive": str(archive_path),
                "restoredFileCount": len(restored),
                "restoredFiles": restored,
                "deletedFileCount": len(deleted),
                "deletedFiles": deleted,
                "cleaned": deleted,
                **({"preservedRestoreFiles": preserved} if preserved else {}),
                "error": "",
            }
        except restore_safety.SafetyBackupError as exc:
            return restore_safety.failed_backup(checkpoint, exc, safety)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "checkpoint": checkpoint, "error": f"Archive restore failed: {exc}"}

    def _publish_project_archive_restore(
        self, archive: zipfile.ZipFile, archived: dict[str, zipfile.ZipInfo],
        current: dict[str, Path], project_root: Path,
        *, source_checkpoint: dict, safety: dict,
        expected_current: dict | None = None, shell_directories: Iterable[Path] = (),
        original_members: Mapping[str, tuple[zipfile.ZipFile, zipfile.ZipInfo]] | None = None,
    ) -> tuple[list[str], list[str]]:
        # Current-user, exclusive sibling files belong to this transaction only.
        # Keep original files until every publish succeeds; preserve failed recovery.
        records: list[dict[str, Any]] = []
        directories: list[Path] = []
        scratch: list[Path] = []
        pending = None
        resumable = (expected_current is not None and not source_checkpoint.get("shellOperation")
                     and source_checkpoint.get("restoreMode") != "history" and not original_members)

        try:
            for directory in shell_directories:
                directory.mkdir()
                directories.append(directory)
            for relative in sorted(set(archived) | set(current)):
                info = archived.get(relative)
                if info is None and source_checkpoint.get("restoreMode") == "history" and restore_publication.temporary(relative):
                    continue
                target = Path(os.path.abspath(project_root.joinpath(*PurePosixPath(relative).parts)))
                if not is_lexical_path_within(target, project_root):
                    raise ValueError(f"Unsafe restore target: {target}")
                if target.exists() and not target.is_file():
                    raise ValueError(f"Restore target is not a regular file: {target}")
                if expected_current is None and info is not None and target.is_file() and target.stat().st_size == info.file_size:
                    crc = 0
                    with target.open("rb") as handle:
                        while chunk := handle.read(1024 * 1024):
                            crc = zlib.crc32(chunk, crc)
                    if (crc & 0xFFFFFFFF) == info.CRC:
                        continue
                missing: list[Path] = []
                parent = target.parent
                while not parent.exists():
                    missing.append(parent)
                    parent = parent.parent
                for parent in reversed(missing):
                    parent.mkdir()
                    directories.append(parent)
                donor = original_members[relative][0] if original_members and relative in original_members else archive
                records.append(restore_publication.stage_record(target, relative, donor, info, scratch))
            restore_publication.sync_parents([*directories, *scratch])
            if "historyExpected" in source_checkpoint:
                expected_current = source_checkpoint.pop("historyExpected")
                if set(expected_current) != {item["name"] for item in records}:
                    raise ValueError("History differences changed after approval.")
            reverse = {}
            if records and not safety:
                reverse = restore_safety.publication_backup(
                    self, source_checkpoint, records, archive, original_members or {}, safety, expected_current or {},
                )
                expected_current = {**(expected_current or {}), **{name: row["before"] for name, row in reverse.items()}}
            if expected_current is not None:
                from shell_operation_checkpoint import shell_current_file

                for name, expected in expected_current.items():
                    if shell_current_file(project_root, name)[1] != expected:
                        raise ValueError(f"File changed while undo was being prepared: {name}")
            if resumable and records:
                pending = restore_publication.begin(self, source_checkpoint, safety, records, expected_current, archive)
            restore_publication.publish(records, expected_current)
            if reverse:
                restore_safety.finish_backup(self, safety, reverse)
        except Exception as error:
            restore_publication.revert(records, error, pending, project_root)
            for path in scratch:
                path.unlink(missing_ok=True)
            for directory in reversed(directories):
                directory.rmdir()
            restore_publication.sync_parents([*directories, *scratch])
            if pending:
                self._append_checkpoint(source_checkpoint)
            raise
        if pending:
            restore_publication.finish(self, source_checkpoint, pending)
        else:
            for path in scratch:
                path.unlink(missing_ok=True)
            restore_publication.sync_parents(scratch)
        return ([r["name"] for r in records if r["stage"] is not None],
                [r["name"] for r in records if r["stage"] is None])

    def _restore_local_state_checkpoint(self, checkpoint, *, safety_backup=None) -> dict[str, Any]:
        with self._ports.state.skill_package_write_lock, self._ports.skills.write_lock:
            return self._restore_local_state_checkpoint_locked(checkpoint, safety_backup=safety_backup)

    def _validated_local_state_restore_members(
        self,
        archive: zipfile.ZipFile,
        checkpoint: dict[str, Any],
        roots: dict[str, Path],
        state_roots: dict[str, dict[str, Any]],
    ) -> tuple[list[tuple[str, zipfile.ZipInfo]], dict[str, bool]]:
        members: list[tuple[str, zipfile.ZipInfo]] = []
        seen: set[str] = set()
        scope_counts = {scope: 0 for scope in roots}
        scope_directory_counts = {scope: 0 for scope in roots}
        total_bytes = 0
        expected_exists = {
            scope: state_roots.get(scope, {}).get("exists") is True
            for scope in roots
        }
        for info in archive.infolist():
            self._validate_local_state_archive_member(info.filename)
            normalized = PurePosixPath(str(info.filename)).as_posix()
            collision_key = normalized.casefold()
            if collision_key in seen:
                raise ValueError(
                    f"Duplicate local state archive member: {normalized}"
                )
            seen.add(collision_key)
            mode = (int(info.external_attr) >> 16) & 0xFFFF
            if mode and stat.S_ISLNK(mode):
                raise ValueError(
                    f"Linked local state archive member is not allowed: {normalized}"
                )
            scope = PurePosixPath(normalized).parts[0]
            if info.is_dir():
                scope_directory_counts[scope] += 1
                members.append((normalized, info))
                continue
            if not expected_exists.get(scope, False):
                raise ValueError(
                    f"Local state archive contains files for an absent root: {scope}"
                )
            if info.file_size < 0:
                raise ValueError(
                    f"Local state archive member has an invalid size: {normalized}"
                )
            scope_counts[scope] += 1
            total_bytes += int(info.file_size)
            members.append((normalized, info))

        bad_member = archive.testzip()
        if bad_member is not None:
            raise ValueError(
                f"Local state archive CRC validation failed: {bad_member}"
            )

        for scope, metadata in state_roots.items():
            if scope not in roots or "fileCount" not in metadata:
                continue
            expected_count = metadata.get("fileCount")
            if (
                isinstance(expected_count, bool)
                or not isinstance(expected_count, int)
                or expected_count < 0
                or scope_counts[scope] != expected_count
            ):
                raise ValueError(
                    f"Local state archive file count does not match metadata: {scope}"
                )
            if "directoryCount" in metadata:
                expected_directory_count = metadata.get("directoryCount")
                if (
                    isinstance(expected_directory_count, bool)
                    or not isinstance(expected_directory_count, int)
                    or expected_directory_count < 0
                    or scope_directory_counts[scope]
                    != expected_directory_count
                ):
                    raise ValueError(
                        "Local state archive directory count does not match "
                        f"metadata: {scope}"
                    )
        if "fileCount" in checkpoint:
            expected_count = checkpoint.get("fileCount")
            if (
                isinstance(expected_count, bool)
                or not isinstance(expected_count, int)
                or expected_count < 0
                or sum(1 for _name, info in members if not info.is_dir())
                != expected_count
            ):
                raise ValueError(
                    "Local state archive total file count does not match metadata."
                )
        if "uncompressedBytes" in checkpoint:
            expected_bytes = checkpoint.get("uncompressedBytes")
            if (
                isinstance(expected_bytes, bool)
                or not isinstance(expected_bytes, int)
                or expected_bytes < 0
                or total_bytes != expected_bytes
            ):
                raise ValueError(
                    "Local state archive byte size does not match metadata."
                )
        return members, expected_exists

    @staticmethod
    def _remove_local_state_restore_tree(path: Path) -> None:
        if not os.path.lexists(path):
            return
        if _path_is_link_like(path) or not path.is_dir():
            raise RuntimeError(
                f"Refusing to remove unsafe local state restore path: {path}"
            )
        shutil.rmtree(path)

    def _stage_local_state_restore(
        self,
        archive: zipfile.ZipFile,
        roots: dict[str, Path],
        members: list[tuple[str, zipfile.ZipInfo]],
        expected_exists: dict[str, bool],
    ) -> tuple[list[dict[str, Any]], list[str]]:
        token = secrets.token_hex(16)
        records: list[dict[str, Any]] = []
        try:
            for scope, root in roots.items():
                root.parent.mkdir(parents=True, exist_ok=True)
                if _path_is_link_like(root.parent) or not root.parent.is_dir():
                    raise ValueError(
                        f"Local state restore parent is not a safe directory: {root.parent}"
                    )
                stage = root.parent / f".{root.name}.vrcforge-restore-{token}.staged"
                backup = root.parent / f".{root.name}.vrcforge-restore-{token}.backup"
                if os.path.lexists(stage) or os.path.lexists(backup):
                    raise RuntimeError(
                        f"Local state restore workspace already exists: {root.parent}"
                    )
                record = {
                    "scope": scope,
                    "root": root,
                    "stage": stage,
                    "backup": backup,
                    "expected": bool(expected_exists.get(scope)),
                    "backupMoved": False,
                    "published": False,
                }
                records.append(record)
                if record["expected"]:
                    stage.mkdir()
                    fsync_directory_best_effort(stage.parent)

            restored: list[str] = []
            for normalized, info in members:
                parts = PurePosixPath(normalized).parts
                record = next(item for item in records if item["scope"] == parts[0])
                stage = Path(record["stage"])
                target = stage.joinpath(*parts[1:])
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    fsync_directory_best_effort(target.parent)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(info, "r") as source, target.open("xb") as destination:
                    shutil.copyfileobj(source, destination, length=1024 * 1024)
                    flush_and_fsync(destination)
                metadata = target.stat(follow_symlinks=False)
                crc = 0
                size = 0
                with target.open("rb") as staged_file:
                    while chunk := staged_file.read(1024 * 1024):
                        size += len(chunk)
                        crc = zlib.crc32(chunk, crc)
                if size != info.file_size or (crc & 0xFFFFFFFF) != info.CRC:
                    raise ValueError(
                        f"Staged local state member failed size or CRC validation: {normalized}"
                    )
                if metadata.st_size != info.file_size:
                    raise ValueError(
                        f"Staged local state member size changed after fsync: {normalized}"
                    )
                fsync_directory_best_effort(target.parent)
                restored.append(normalized)

            for record in records:
                stage = Path(record["stage"])
                if not record["expected"]:
                    continue
                directories = [stage]
                directories.extend(
                    sorted(
                        (path for path in stage.rglob("*") if path.is_dir()),
                        key=lambda path: len(path.parts),
                        reverse=True,
                    )
                )
                for directory in directories:
                    fsync_directory_best_effort(directory)
                fsync_directory_best_effort(stage.parent)
            return records, restored
        except Exception as exc:
            cleanup_failures: list[Path] = []
            for record in records:
                stage = Path(record["stage"])
                try:
                    self._remove_local_state_restore_tree(stage)
                except Exception:
                    if os.path.lexists(stage):
                        cleanup_failures.append(stage)
            if cleanup_failures:
                raise _LocalStateRestoreRecoveryError(
                    "Local state restore staging failed and temporary data could not be cleaned",
                    list(dict.fromkeys(cleanup_failures)),
                ) from exc
            raise

    def _rollback_local_state_restore_publish(
        self,
        records: list[dict[str, Any]],
        publish_error: Exception,
    ) -> None:
        rollback_errors: list[str] = []
        recovery_paths: list[Path] = []
        for record in reversed(records):
            root = Path(record["root"])
            stage = Path(record["stage"])
            backup = Path(record["backup"])
            restored = False
            try:
                if record["published"] and os.path.lexists(root):
                    if os.path.lexists(stage):
                        raise RuntimeError(
                            f"Local state rollback staging path was recreated: {stage}"
                        )
                    os.replace(root, stage)
                    record["published"] = False
                if record["backupMoved"]:
                    if os.path.lexists(root):
                        raise RuntimeError(
                            f"Local state rollback target was recreated: {root}"
                        )
                    os.replace(backup, root)
                    record["backupMoved"] = False
                restored = True
                fsync_directory_best_effort(root.parent)
            except Exception as exc:  # noqa: BLE001 - restore every independent root.
                rollback_errors.append(f"{record['scope']}: {exc}")
                if os.path.lexists(backup):
                    recovery_paths.append(backup)
                elif os.path.lexists(root):
                    recovery_paths.append(root)
                elif os.path.lexists(stage):
                    recovery_paths.append(stage)
            finally:
                if restored or os.path.lexists(backup):
                    try:
                        self._remove_local_state_restore_tree(stage)
                    except Exception as exc:  # noqa: BLE001 - live/backup state remains authoritative.
                        rollback_errors.append(f"{record['scope']} staging cleanup: {exc}")
                        if os.path.lexists(stage):
                            recovery_paths.append(stage)

        if rollback_errors:
            unique_paths = list(dict.fromkeys(recovery_paths))
            if not unique_paths:
                unique_paths = [
                    Path(record["backup"])
                    for record in records
                    if os.path.lexists(record["backup"])
                ]
            raise _LocalStateRestoreRecoveryError(
                "Local state restore publish failed and prior state could not be restored"
                f" ({'; '.join(rollback_errors)})",
                unique_paths,
            ) from publish_error
        raise publish_error

    def _publish_local_state_restore(self, records: list[dict[str, Any]]) -> None:
        try:
            for record in records:
                root = Path(record["root"])
                stage = Path(record["stage"])
                backup = Path(record["backup"])
                if os.path.lexists(root) and (
                    _path_is_link_like(root) or not root.is_dir()
                ):
                    raise ValueError(
                        f"Local state restore root is not a regular directory: {root}"
                    )
                if os.path.lexists(backup):
                    raise RuntimeError(
                        f"Local state restore backup already exists: {backup}"
                    )
                if record["expected"] and (
                    not stage.is_dir() or _path_is_link_like(stage)
                ):
                    raise RuntimeError(
                        f"Local state restore staging root is unavailable: {stage}"
                    )
                if not record["expected"] and os.path.lexists(stage):
                    raise RuntimeError(
                        f"Unexpected local state restore staging root: {stage}"
                    )
                if root.parent.stat().st_dev != stage.parent.stat().st_dev:
                    raise RuntimeError(
                        f"Local state restore staging is not on the target filesystem: {root}"
                    )
        except Exception as exc:
            cleanup_failures: list[Path] = []
            for record in records:
                stage = Path(record["stage"])
                try:
                    self._remove_local_state_restore_tree(stage)
                except Exception:
                    if os.path.lexists(stage):
                        cleanup_failures.append(stage)
            if cleanup_failures:
                raise _LocalStateRestoreRecoveryError(
                    "Local state restore preflight failed and staging could not be cleaned",
                    list(dict.fromkeys(cleanup_failures)),
                ) from exc
            raise

        try:
            for record in records:
                root = Path(record["root"])
                stage = Path(record["stage"])
                backup = Path(record["backup"])
                if os.path.lexists(root):
                    os.replace(root, backup)
                    record["backupMoved"] = True
                if record["expected"]:
                    os.replace(stage, root)
                    record["published"] = True
                fsync_directory_best_effort(root.parent)
        except Exception as exc:  # noqa: BLE001 - rollback every root before returning.
            self._rollback_local_state_restore_publish(records, exc)

        cleanup_failures: list[Path] = []
        for record in records:
            for key in ("backup", "stage"):
                path = Path(record[key])
                try:
                    self._remove_local_state_restore_tree(path)
                except Exception:
                    if os.path.lexists(path):
                        cleanup_failures.append(path)
            fsync_directory_best_effort(Path(record["root"]).parent)
        if cleanup_failures:
            raise _LocalStateRestoreRecoveryError(
                "Local state restore committed but temporary state could not be cleaned",
                list(dict.fromkeys(cleanup_failures)),
            )

    def _restore_local_state_checkpoint_locked(self, checkpoint, *, safety_backup=None) -> dict[str, Any]:
        archive_path = self._resolve_checkpoint_archive_path(checkpoint, "local_state_archive")
        roots = self._local_state_checkpoint_roots()
        state_roots = {
            str(item.get("id") or ""): ensure_dict(item)
            for item in ensure_list(checkpoint.get("stateRoots"))
            if isinstance(item, dict)
        }
        try:
            with zipfile.ZipFile(archive_path, "r") as archive:
                members, expected_exists = self._validated_local_state_restore_members(
                    archive,
                    checkpoint,
                    roots,
                    state_roots,
                )
                app_state_root = self._ports.user_constraints_path().parent.resolve()
                for scope, root in roots.items():
                    if os.path.lexists(root) and (_path_is_link_like(root) or not root.is_dir()):
                        raise ValueError(f"Local state restore root is not a regular directory: {root}")
                    target_root = root.resolve()
                    if not is_path_within(target_root, app_state_root):
                        raise ValueError(f"Unsafe local state restore root: {target_root}")
                if safety_backup is None:
                    safety_backup = self._create_local_state_checkpoint_locked({
                        "id": "restore_safety_" + secrets.token_hex(12),
                        "schema": "vrcforge.checkpoint.v1", "createdAt": utc_now_iso(),
                        "projectRoot": checkpoint.get("projectRoot", ""), "targetTool": "vrcforge_restore_checkpoint",
                        "safetyBackupForCheckpointId": checkpoint["id"],
                        "reason": "Current local skill state before checkpoint restore.",
                    })
                    if not safety_backup.get("ok"):
                        return {"ok": False, "checkpoint": checkpoint, "status": "restore_safety_backup_failed",
                                "error": safety_backup.get("error"), "safetyBackup": safety_backup}
                records, restored = self._stage_local_state_restore(
                    archive,
                    roots,
                    members,
                    expected_exists,
                )
            with zipfile.ZipFile(safety_backup["archivePath"]) as before:
                deleted = sorted(row.filename for row in before.infolist() if not row.is_dir())
            self._publish_local_state_restore(records)

            return {
                "ok": True,
                "checkpoint": checkpoint,
                "safetyBackup": safety_backup,
                "restoredArchive": str(archive_path),
                "restoredFileCount": len(restored),
                "restoredFiles": restored,
                "deletedFileCount": len(deleted),
                "deletedFiles": deleted,
                "cleaned": deleted,
                "error": "",
            }
        except Exception as exc:  # noqa: BLE001
            failure = {
                "ok": False,
                "checkpoint": checkpoint,
                "error": f"Local state restore failed: {exc}",
            }
            recovery_paths = getattr(exc, "recovery_paths", ())
            if recovery_paths:
                failure["recoveryPaths"] = [str(path) for path in recovery_paths]
            return failure

    def _build_checkpoint_rollback_coverage_audit(
        self,
        checkpoint: dict[str, Any],
        phase: str,
        restore_payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        restore_payload = restore_payload or {}
        pathspecs = ensure_string_list(checkpoint.get("pathspecs"))
        if checkpoint.get("strategy") == "local_state_archive":
            return self._build_local_state_rollback_coverage_audit(checkpoint, phase, restore_payload)
        if checkpoint.get("strategy") == "project_chat_archive":
            return self._build_project_chat_rollback_coverage_audit(checkpoint, phase, restore_payload)
        if checkpoint.get("strategy") == "scene_precision":
            return self._build_scene_precision_rollback_coverage_audit(checkpoint, phase, restore_payload)
        touches_assets = self._checkpoint_touches_top_level(checkpoint, "Assets")
        touches_packages = self._checkpoint_touches_top_level(checkpoint, "Packages")
        touches_project_settings = self._checkpoint_touches_top_level(checkpoint, "ProjectSettings")
        archive_files = ensure_string_list(checkpoint.get("archiveFiles"))
        from backend.unity.footprint import is_asset_footprint
        scoped_asset_checkpoint = bool(archive_files) or is_asset_footprint(checkpoint)
        if scoped_asset_checkpoint:
            touches_packages = False
            touches_project_settings = False
        project_root = Path(str(checkpoint.get("projectRoot") or "")).resolve() if checkpoint.get("projectRoot") else None
        stored_framework_snapshot = self._stored_checkpoint_framework_package_snapshot(checkpoint)
        framework_snapshot = (
            stored_framework_snapshot
            if phase != "checkpoint" and stored_framework_snapshot
            else self._checkpoint_framework_package_snapshot(project_root)
        )

        blocking_gaps: list[str] = []
        todos: list[dict[str, Any]] = []
        checks: list[dict[str, Any]] = []

        def add_check(check_id: str, title: str, status: str, details: dict[str, Any]) -> None:
            checks.append({"id": check_id, "title": title, "status": status, **details})
            if status == "missing":
                blocking_gaps.append(check_id)

        add_check(
            "scene_prefab_component_state",
            "Scene, prefab, and serialized component state",
            "covered" if touches_assets else "missing",
            {
                "pathspec": "Assets",
                **({"coverageScope": "exact_files", "archiveFiles": archive_files} if scoped_asset_checkpoint else {}),
                "covers": [
                    *(archive_files if scoped_asset_checkpoint else [
                        "scene files",
                        "prefabs",
                        "serialized Unity components",
                        "Modular Avatar and VRCFury components saved under Assets",
                        "NDMF plugin component settings saved under Assets",
                    ]),
                ],
            },
        )
        add_check(
            "generated_assets",
            "Generated assets",
            "covered" if touches_assets else "missing",
            {
                "pathspec": "Assets",
                **({"coverageScope": "exact_files", "archiveFiles": archive_files} if scoped_asset_checkpoint else {}),
                "covers": [
                    *(archive_files if scoped_asset_checkpoint else [
                        "VRCForge generated assets under Assets",
                        "optimizer, wardrobe, shader, and import artifacts saved as project assets",
                    ]),
                ],
            },
        )
        add_check(
            "packages_manifest",
            "Packages manifest and lock state",
            "covered" if touches_packages else ("not_applicable" if scoped_asset_checkpoint else "missing"),
            {
                "pathspec": "Packages",
                "covers": [
                    "Packages/manifest.json",
                    "Packages/packages-lock.json",
                    "MA, VRCF, NDMF, and optimizer package dependency versions",
                ],
                "frameworkPackages": framework_snapshot,
            },
        )
        add_check(
            "project_settings",
            "Project settings",
            "covered" if touches_project_settings else ("not_applicable" if scoped_asset_checkpoint else "missing"),
            {
                "pathspec": "ProjectSettings",
                "covers": ["Unity project settings that can affect import, build, and validation behavior"],
            },
        )

        cache_cleanup = ensure_dict(restore_payload.get("unityCacheCleanup"))
        cache_status = "planned" if touches_packages else "skipped"
        cache_details: dict[str, Any] = {
            "requiresPackagesRestore": touches_packages,
            "targets": [f"Library/{name}" for name in UNITY_RESTORE_GENERATED_CACHE_DIRS],
            "preserved": [f"Library/{name}" for name in UNITY_RESTORE_PRESERVED_CACHE_DIRS],
        }
        if phase == "restore":
            if not touches_packages:
                cache_status = "skipped"
            elif not cache_cleanup:
                cache_status = "missing"
            elif cache_cleanup.get("ok"):
                cache_status = "passed"
                cache_details["deleted"] = ensure_string_list(cache_cleanup.get("deleted"))
            else:
                cache_status = "warning"
                cache_details["errors"] = ensure_string_list(cache_cleanup.get("errors"))
        add_check(
            "package_cache_generated_folders",
            "Generated compiler folders",
            cache_status,
            cache_details,
        )

        reload_result = ensure_dict(restore_payload.get("unityReload"))
        if phase == "restore":
            if not self._checkpoint_restore_handler:
                reload_status = "missing"
            elif reload_result.get("editorReloaded") is False:
                reload_status = "todo"
                todos.append({
                    "id": "reopen_unity_after_restore",
                    "status": "todo",
                    "required": True,
                    "reason": "Project files were restored while the Unity Editor was closed; reopen the project to reimport and verify the restored state.",
                    "projectPath": str(checkpoint.get("projectRoot") or ""),
                })
            elif reload_result.get("ok"):
                reload_status = "passed"
            else:
                reload_status = "warning"
        else:
            reload_status = "planned" if self._checkpoint_restore_handler else "missing"
        add_check(
            "unity_reload_after_restore",
            "Unity reload after restore",
            reload_status,
            {
                "tool": "vrc_reload_after_checkpoint_restore",
                "reason": "Restored scenes/assets must be reloaded before MA/VRCF/NDMF scanners or validation can be trusted.",
                **({
                    "editorReopenRequired": True,
                    "readbackVerified": False,
                    "nextAction": "Reopen Unity to reimport and verify the restored project files.",
                } if reload_result.get("editorReloaded") is False else {}),
            },
        )

        validation_status = "todo"
        validation_details = {
            "required": True,
            "tools": ["vrcforge_run_validation_report", "vrcforge_build_test_readiness"],
            "covers": [
                "Unity compile status",
                "package dependency status",
                "MA/VRCF conflict context",
                "generated residue",
                "avatar hierarchy, FX, menu, parameter, material, and performance scanners where available",
            ],
        }
        post_restore_validation = ensure_dict(restore_payload.get("postRestoreValidation"))
        if phase == "restore" and post_restore_validation:
            validation_status = "passed" if post_restore_validation.get("ok") else "warning"
            validation_details["result"] = post_restore_validation
        else:
            todos.append(
                {
                    "id": "run_post_restore_validation",
                    "status": "todo",
                    "required": True,
                    "reason": "Rollback proof must run read-only validation after restore, especially for MA/VRCF/NDMF-heavy avatars.",
                    "tools": validation_details["tools"],
                }
            )
        add_check("validation_after_restore", "Validation after restore", validation_status, validation_details)

        if blocking_gaps:
            gate_status = "blocked"
        elif todos:
            gate_status = "todo"
        else:
            gate_status = "ready"
        return {
            "ok": not blocking_gaps,
            "schema": ROLLBACK_COVERAGE_AUDIT_SCHEMA,
            "phase": phase,
            "gateStatus": gate_status,
            "pathspecs": pathspecs,
            "checks": checks,
            "blockingGaps": blocking_gaps,
            "todos": todos,
            "caveats": [
                "Raw Unity MCP writes outside VRCForge cannot be checkpointed by this audit.",
                "Unity reload confirms restored files are reloaded; semantic avatar safety still requires the post-restore validation TODO.",
            ],
        }

    def _build_local_state_rollback_coverage_audit(
        self,
        checkpoint: dict[str, Any],
        phase: str,
        restore_payload: dict[str, Any],
    ) -> dict[str, Any]:
        pathspecs = ensure_string_list(checkpoint.get("pathspecs"))
        restored_files = ensure_string_list(restore_payload.get("restoredFiles"))
        deleted_files = ensure_string_list(restore_payload.get("deletedFiles"))
        checks = [
            {
                "id": "local_skill_package_store",
                "title": "Community skill package store",
                "status": "covered" if "skill-packages" in pathspecs else "missing",
                "pathspec": "skill-packages",
                "covers": ["installed .vsk package versions", "skill package registry", "installed package metadata"],
            },
            {
                "id": "local_projected_user_skills",
                "title": "Projected user skills",
                "status": "covered" if "skills" in pathspecs else "missing",
                "pathspec": "skills",
                "covers": ["SKILL.md projections created by .vsk imports", "user skill enable/disable metadata"],
            },
        ]
        blocking_gaps = [str(item["id"]) for item in checks if item["status"] == "missing"]
        todos: list[dict[str, Any]] = []
        if phase == "restore":
            checks.append(
                {
                    "id": "local_state_restore_applied",
                    "title": "Local state restore applied",
                    "status": "passed" if restore_payload.get("ok") else "missing",
                    "restoredFileCount": len(restored_files),
                    "deletedFileCount": len(deleted_files),
                }
            )
        else:
            todos.append(
                {
                    "id": "preview_or_restore_local_state_checkpoint",
                    "status": "todo",
                    "required": True,
                    "reason": "Preview or restore this checkpoint to verify the exact skill-package/user-skill delta.",
                    "tools": ["vrcforge_preview_restore_checkpoint", "vrcforge_restore_checkpoint"],
                }
            )
        gate_status = "blocked" if blocking_gaps else ("todo" if todos else "ready")
        return {
            "ok": not blocking_gaps,
            "schema": ROLLBACK_COVERAGE_AUDIT_SCHEMA,
            "phase": phase,
            "gateStatus": gate_status,
            "pathspecs": pathspecs,
            "checks": checks,
            "blockingGaps": blocking_gaps,
            "todos": todos,
            "caveats": [
                "This checkpoint covers VRCForge local skill-package state, not Unity project files.",
                "Unity project writes still require the Unity project checkpoint policy.",
            ],
        }

    def _build_project_chat_rollback_coverage_audit(
        self,
        checkpoint: dict[str, Any],
        phase: str,
        restore_payload: dict[str, Any],
    ) -> dict[str, Any]:
        pathspecs = ensure_string_list(checkpoint.get("pathspecs"))
        covered = pathspecs == [PROJECT_CHAT_CHECKPOINT_MEMBER]
        checks = [
            {
                "id": "project_chat_transcript_store",
                "title": "Project chat transcript store",
                "status": "covered" if covered else "missing",
                "pathspec": PROJECT_CHAT_CHECKPOINT_MEMBER,
                "covers": ["the exact project-owned chat transcript bytes and missing-file state"],
            }
        ]
        todos: list[dict[str, Any]] = []
        if phase == "restore":
            checks.append(
                {
                    "id": "project_chat_restore_applied",
                    "title": "Project chat restore applied",
                    "status": "passed" if restore_payload.get("ok") else "missing",
                    "restoredFileCount": len(ensure_string_list(restore_payload.get("restoredFiles"))),
                    "deletedFileCount": len(ensure_string_list(restore_payload.get("deletedFiles"))),
                }
            )
        else:
            todos.append(
                {
                    "id": "preview_or_restore_project_chat_checkpoint",
                    "status": "todo",
                    "required": True,
                    "reason": "Preview or restore the exact project chat file checkpoint to verify rollback.",
                    "tools": ["vrcforge_preview_restore_checkpoint", "vrcforge_restore_checkpoint"],
                }
            )
        blocking_gaps = [] if covered else ["project_chat_transcript_store"]
        return {
            "ok": covered,
            "schema": ROLLBACK_COVERAGE_AUDIT_SCHEMA,
            "phase": phase,
            "gateStatus": "blocked" if blocking_gaps else ("todo" if todos else "ready"),
            "pathspecs": pathspecs,
            "checks": checks,
            "blockingGaps": blocking_gaps,
            "todos": todos,
            "caveats": [
                "This checkpoint covers only the project chat transcript store; it does not collect other hidden project data.",
                "Content-addressed recovery artifacts remain local evidence unless an exact rollback cleanup removes the matching quarantine copy.",
            ],
        }

    def _checkpoint_framework_package_snapshot(self, project_root: Path | None) -> dict[str, Any]:
        packages: dict[str, Any] = {
            key: {
                "label": info["label"],
                "packageIds": list(info["packageIds"]),
                "detected": False,
                "manifestDependency": False,
                "lockDependency": False,
                "versions": [],
            }
            for key, info in ROLLBACK_FRAMEWORK_PACKAGES.items()
        }
        if project_root is None:
            return {"ok": False, "projectReadable": False, "packages": packages}

        packages_dir = project_root / "Packages"
        manifest_deps, manifest_error = self._read_package_dependency_file(packages_dir / "manifest.json")
        lock_deps, lock_error = self._read_package_dependency_file(packages_dir / "packages-lock.json")
        for key, info in ROLLBACK_FRAMEWORK_PACKAGES.items():
            item = packages[key]
            versions: list[str] = []
            for package_id in info["packageIds"]:
                if package_id in manifest_deps:
                    item["manifestDependency"] = True
                    versions.append(str(manifest_deps[package_id]))
                if package_id in lock_deps:
                    item["lockDependency"] = True
                    versions.append(str(lock_deps[package_id]))
            item["detected"] = bool(item["manifestDependency"] or item["lockDependency"])
            item["versions"] = sorted({version for version in versions if version})

        return {
            "ok": not (manifest_error or lock_error),
            "projectReadable": packages_dir.is_dir(),
            "manifestPath": "Packages/manifest.json",
            "manifestReadable": bool(manifest_deps) or (packages_dir / "manifest.json").is_file(),
            "manifestError": manifest_error,
            "lockPath": "Packages/packages-lock.json",
            "lockReadable": bool(lock_deps) or (packages_dir / "packages-lock.json").is_file(),
            "lockError": lock_error,
            "packages": packages,
        }

    def _read_package_dependency_file(self, path: Path) -> tuple[dict[str, Any], str]:
        if not path.is_file():
            return {}, ""
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
        except Exception as exc:  # noqa: BLE001
            return {}, str(exc)
        dependencies = payload.get("dependencies") if isinstance(payload, dict) else {}
        if not isinstance(dependencies, dict):
            return {}, ""
        result: dict[str, Any] = {}
        for key, value in dependencies.items():
            if isinstance(value, dict):
                result[str(key)] = value.get("version") or value.get("source") or ""
            else:
                result[str(key)] = value
        return result, ""

    def _stored_checkpoint_framework_package_snapshot(self, checkpoint: dict[str, Any]) -> dict[str, Any]:
        audit = ensure_dict(checkpoint.get("rollbackCoverageAudit"))
        for item in audit.get("checks") or []:
            if isinstance(item, dict) and item.get("id") == "packages_manifest":
                return ensure_dict(item.get("frameworkPackages"))
        return {}

    def _local_state_checkpoint_roots(self) -> dict[str, Path]:
        app_state_root = self._ports.user_constraints_path().parent
        return {
            "skill-packages": app_state_root / "skill-packages",
            "skills": self._ports.skills.user_skills_dir(),
        }

    def _inspect_current_local_state(self) -> dict[str, tuple[int, int]]:
        current = {}
        for scope, root in self._local_state_checkpoint_roots().items():
            if os.path.lexists(root) and (_path_is_link_like(root) or not root.is_dir()):
                raise ValueError(f"Local state root is not a regular directory: {root}")
            for path in root.rglob("*"):
                if _path_is_link_like(path):
                    raise ValueError(f"Local state contains a linked path: {path}")
                if path.is_dir():
                    continue
                if not path.is_file():
                    raise ValueError(f"Local state contains a non-regular path: {path}")
                size, crc = 0, 0
                with path.open("rb") as stream:
                    for block in iter(lambda: stream.read(1024 * 1024), b""):
                        size += len(block)
                        crc = zlib.crc32(block, crc)
                current[f"{scope}/{path.relative_to(root).as_posix()}"] = (size, crc)
        return current

    def _validate_local_state_archive_member(self, name: str) -> None:
        text = str(name or "").replace("\\", "/")
        if text.endswith("/"):
            text = text[:-1]
        member = PurePosixPath(text)
        parts = member.parts
        raw_parts = text.split("/")
        if (
            len(parts) < 2
            or parts[0] not in LOCAL_STATE_CHECKPOINT_SCOPE
            or any(part in {"", ".", ".."} for part in raw_parts)
        ):
            raise ValueError(f"Unsafe local state archive member: {name}")
        if (
            member.is_absolute()
            or Path(str(name)).is_absolute()
            or looks_like_absolute_path(text)
        ):
            raise ValueError(f"Unsafe local state archive member: {name}")

    def _cleanup_checkpoint_restore_unity_caches(
        self,
        checkpoint: dict[str, Any],
        restore_payload: dict[str, Any],
    ) -> dict[str, Any]:
        if not self._checkpoint_touches_packages(checkpoint):
            return {"ok": True, "skipped": True, "reason": "checkpoint does not restore Packages", "deleted": [], "errors": []}
        if checkpoint.get("strategy") == "archive":
            restored_paths = [
                *ensure_string_list(restore_payload.get("restoredFiles")),
                *ensure_string_list(restore_payload.get("deletedFiles")),
            ]
            if not any(
                Path(str(path).replace("\\", "/")).parts[:1] == ("Packages",)
                for path in restored_paths
            ):
                return {
                    "ok": True,
                    "skipped": True,
                    "reason": "checkpoint did not restore changed Packages files",
                    "deleted": [],
                    "errors": [],
                }
        project_root = Path(str(checkpoint.get("projectRoot") or "")).resolve()
        library_root = (project_root / "Library").resolve()
        deleted: list[str] = []
        errors: list[str] = []
        for name in UNITY_RESTORE_GENERATED_CACHE_DIRS:
            target = (library_root / name).resolve()
            if not is_path_within(target, library_root):
                errors.append(f"Unsafe Unity cache path skipped: {target}")
                continue
            if not target.exists():
                continue
            try:
                if target.is_dir():
                    shutil.rmtree(target)
                else:
                    target.unlink()
                deleted.append(str(target))
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{target}: {exc}")
        return {
            "ok": not errors,
            "skipped": False,
            "reason": "checkpoint restores Packages",
            "deleted": deleted,
            "preserved": [str((library_root / name).resolve()) for name in UNITY_RESTORE_PRESERVED_CACHE_DIRS],
            "errors": errors,
        }

    def _checkpoint_touches_packages(self, checkpoint: dict[str, Any]) -> bool:
        return self._checkpoint_touches_top_level(checkpoint, "Packages")

    def _checkpoint_touches_top_level(self, checkpoint: dict[str, Any], top_level: str) -> bool:
        archive_files = ensure_string_list(checkpoint.get("archiveFiles"))
        if checkpoint.get("strategy") == "archive" and archive_files:
            return any(PurePosixPath(name).parts[0] == top_level for name in archive_files)
        for pathspec in ensure_string_list(checkpoint.get("pathspecs")):
            parts = Path(str(pathspec).replace("\\", "/")).parts
            if top_level in parts:
                return True
        return False

    def _resolve_checkpoint_project_root(self, arguments: dict[str, Any]) -> Path | None:
        for key in (
            "project_root",
            "projectRoot",
            "project_path",
            "projectPath",
            "unity_project",
            "unityProject",
            "workspace_root",
            "workspaceRoot",
            "cwd",
        ):
            value = str(arguments.get(key) or "").strip()
            if value:
                return Path(value)
        checkpoint_id = str(arguments.get("checkpoint_id") or arguments.get("checkpointId") or "").strip()
        if checkpoint_id:
            checkpoint = self._load_checkpoint(checkpoint_id)
            if checkpoint and checkpoint.get("projectRoot"):
                return Path(str(checkpoint["projectRoot"]))
        if self._checkpoint_project_root_resolver is not None:
            value = str(self._checkpoint_project_root_resolver() or "").strip()
            if value:
                return Path(value)
        return None

    @staticmethod
    def _checkpoint_unavailable(
        checkpoint: dict[str, Any],
        *,
        error: str,
        reason_code: str,
        next_action: str,
    ) -> dict[str, Any]:
        projected = dict(checkpoint)
        projected.update(
            {
                "status": "unavailable",
                "available": False,
                "availabilityError": error,
                "availabilityReasonCode": reason_code,
                "nextAction": next_action,
            }
        )
        return {
            "ok": False,
            "status": "unavailable",
            "available": False,
            "checkpoint": projected,
            "reasonCode": reason_code,
            "nextAction": next_action,
            "error": error,
        }

    def _checkpoint_archive_metadata_available(
        self, checkpoint: dict[str, Any]
    ) -> dict[str, Any]:
        strategy = str(checkpoint.get("strategy") or "")
        if strategy not in {"archive", "local_state_archive", "project_chat_archive"}:
            return {"ok": True}
        from backend.unity.footprint import is_asset_footprint, validate_asset_footprint
        if strategy == "archive" and is_asset_footprint(checkpoint):
            try:
                validate_asset_footprint(Path(str(checkpoint.get("projectRoot") or "")), checkpoint)
            except (OSError, ValueError, TypeError) as exc:
                return self._checkpoint_unavailable(
                    checkpoint, error=f"Exact asset footprint metadata is invalid: {exc}",
                    reason_code="checkpoint_scope_metadata_invalid",
                    next_action="Create a new checkpoint before attempting this restore.")
        pathspecs = ensure_string_list(checkpoint.get("pathspecs"))
        archive_files = ensure_string_list(checkpoint.get("archiveFiles"))
        if archive_files and not is_asset_footprint(checkpoint) and any(
            not checkpoint_file_path(name)
            for name in archive_files
        ):
            return self._checkpoint_unavailable(
                checkpoint,
                error="Checkpoint archive file scope metadata is unsafe.",
                reason_code="checkpoint_scope_metadata_invalid",
                next_action="Create a new checkpoint before attempting this restore.",
            )
        if strategy == "project_chat_archive":
            valid_pathspecs = pathspecs == [PROJECT_CHAT_CHECKPOINT_MEMBER]
        elif strategy == "local_state_archive":
            valid_pathspecs = bool(pathspecs) and set(pathspecs) <= set(LOCAL_STATE_CHECKPOINT_SCOPE)
        else:
            valid_pathspecs = bool(pathspecs) and set(pathspecs) <= set(UNITY_PROJECT_CHECKPOINT_SCOPE)
        if not valid_pathspecs:
            return self._checkpoint_unavailable(
                checkpoint,
                error="Checkpoint recovery scope metadata is missing or unsafe.",
                reason_code="checkpoint_scope_metadata_invalid",
                next_action="Create a new checkpoint before attempting this restore.",
            )
        try:
            archive_path = self._resolve_checkpoint_archive_path(checkpoint, strategy)
        except (OSError, ValueError):
            return self._checkpoint_unavailable(
                checkpoint,
                error="Checkpoint archive metadata is missing or invalid.",
                reason_code="checkpoint_archive_metadata_invalid",
                next_action="Verify checkpoint storage settings or create a new checkpoint.",
            )
        try:
            exists = archive_path.is_file()
        except OSError:
            exists = False
        if not exists:
            return self._checkpoint_unavailable(
                checkpoint,
                error="Checkpoint archive file is missing from configured storage.",
                reason_code="checkpoint_archive_missing",
                next_action="Verify checkpoint storage settings or create a new checkpoint.",
            )
        return {"ok": True, "archivePath": archive_path}

    @staticmethod
    def _checkpoint_archive_metadata_digest(checkpoint: dict[str, Any]) -> str:
        protected_metadata = {
            key: checkpoint.get(key)
            for key in (
                "id",
                "strategy",
                "archivePath",
                "projectRoot",
                "pathspecs",
                "stateRoots",
                "fileCount",
                "uncompressedBytes",
                "sourceExisted",
                "sourceDigest",
                "archiveFiles",
                "archiveAbsentFiles",
                "archiveAbsentDirectories",
                "assetFootprint",
                "checkpointScope",
                "createdAssetPostState",
                "shellOperation",
                "shellStoragePath",
                "originalArchiveRefs",
            )
        }
        encoded = json.dumps(
            protected_metadata,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def _cached_archive_validation(
        self,
        checkpoint: dict[str, Any],
        archive_path: Path,
        validate: Callable[[Path], None],
    ) -> tuple[bool, str]:
        try:
            metadata = archive_path.stat()
            key = (
                os.path.normcase(str(archive_path.resolve())),
                int(metadata.st_size),
                int(metadata.st_mtime_ns),
                self._checkpoint_archive_metadata_digest(checkpoint),
            )
        except (OSError, TypeError, ValueError) as exc:
            return False, f"archive stat failed: {exc}"
        with self._checkpoint_cache_lock:
            cached = self._archive_validation_cache.get(key)
        if cached is not None:
            return cached
        try:
            validate(archive_path)
            result = (True, "")
        except Exception as exc:  # noqa: BLE001 - validation failure is returned, never bypassed.
            result = (False, str(exc))
        with self._checkpoint_cache_lock:
            self._archive_validation_cache[key] = result
            while len(self._archive_validation_cache) > 128:
                self._archive_validation_cache.pop(next(iter(self._archive_validation_cache)))
        return result

    def _checkpoint_available(self, checkpoint: dict[str, Any]) -> dict[str, Any]:
        if not checkpoint.get("ok"):
            return self._checkpoint_unavailable(
                checkpoint,
                error=str(checkpoint.get("error") or "Checkpoint is unavailable."),
                reason_code="checkpoint_creation_failed",
                next_action="Review the checkpoint failure and create a new checkpoint.",
            )
        if (checkpoint.get("shellOperation") and checkpoint.get("restoreMode") != "history"
                and (checkpoint.get("status") != "ready" or not isinstance(checkpoint.get("shellChanges"), dict))):
            return self._checkpoint_unavailable(
                checkpoint, error="Shell write after-state has not been captured.",
                reason_code="shell_checkpoint_not_settled",
                next_action="Wait for the exact process tree to settle before restoring this operation.",
            )
        if checkpoint.get("strategy") == "scene_precision":
            if str(checkpoint.get("consumedAt") or "").strip():
                return {
                    **self._checkpoint_unavailable(
                        checkpoint,
                        error="该一次性场景回滚点已被使用。",
                        reason_code="scene_rollback_already_consumed",
                        next_action="Create a new edit checkpoint before rolling back again.",
                    ),
                    "status": "rollback_failed",
                    "errorCode": "scene_rollback_already_consumed",
                    "snapshotLost": False,
                    "partialRestore": False,
                }
            journal_ids = ensure_string_list(checkpoint.get("sceneMutationJournalIds"))
            single_journal_id = str(checkpoint.get("sceneMutationJournalId") or "").strip()
            if checkpoint.get("noOp") is not True and not journal_ids and not single_journal_id:
                return {
                    **self._checkpoint_unavailable(
                        checkpoint,
                        error="rollback_failed / 快照已丢失：该检查点未绑定有效的内存场景回滚快照。",
                        reason_code="scene_snapshot_lost",
                        next_action="Cannot roll back an unbound or lost scene snapshot.",
                    ),
                    "status": "rollback_failed",
                    "errorCode": "scene_snapshot_lost",
                    "snapshotLost": True,
                    "partialRestore": False,
                }
            return {"ok": True}
        if checkpoint.get("strategy") == "local_state_archive":
            metadata = self._checkpoint_archive_metadata_available(checkpoint)
            if not metadata.get("ok"):
                return metadata
            archive_path = Path(metadata["archivePath"])

            def validate_local_state(path: Path) -> None:
                with zipfile.ZipFile(path, "r") as archive:
                    if archive.testzip() is not None:
                        raise ValueError("archive CRC validation failed")
                    for info in archive.infolist():
                        if not info.is_dir():
                            self._validate_local_state_archive_member(info.filename)
            valid, error = self._cached_archive_validation(
                checkpoint, archive_path, validate_local_state
            )
            if not valid:
                return self._checkpoint_unavailable(
                    checkpoint,
                    error=f"Local state checkpoint is unreadable: {error}",
                    reason_code="checkpoint_archive_unreadable",
                    next_action="Create a new checkpoint; do not restore the damaged archive.",
                )
            return {"ok": True}
        if checkpoint.get("strategy") == "project_chat_archive":
            metadata = self._checkpoint_archive_metadata_available(checkpoint)
            if not metadata.get("ok"):
                return metadata
            try:
                self._project_chat_checkpoint_source(checkpoint)
                self._read_project_chat_checkpoint_bytes(checkpoint)
            except Exception as exc:  # noqa: BLE001
                return self._checkpoint_unavailable(
                    checkpoint,
                    error=f"Project chat checkpoint is unreadable: {exc}",
                    reason_code="checkpoint_archive_unreadable",
                    next_action="Create a new checkpoint; do not restore the damaged archive.",
                )
            return {"ok": True}
        if checkpoint.get("strategy") == "archive":
            metadata = self._checkpoint_archive_metadata_available(checkpoint)
            if not metadata.get("ok"):
                return metadata
            archive_path = Path(metadata["archivePath"])

            def validate_project_archive(path: Path) -> None:
                with SnapshotArchive(path, "r") as archive:
                    if checkpoint.get("shellOperation"):
                        from shell_operation_checkpoint import read_shell_baseline

                        read_shell_baseline(archive, checkpoint.get("shellStoragePath", ""),
                                            ensure_dict(checkpoint.get("originalArchiveRefs")))
                        return
                    if archive.testzip() is not None:
                        raise ValueError("archive CRC validation failed")
                    allowed = set(UNITY_PROJECT_CHECKPOINT_SCOPE)
                    for info in archive.infolist():
                        if not info.is_dir():
                            self._normalize_project_archive_member(info.filename, allowed)
            valid, error = check_transaction_archive(checkpoint, archive_path) or self._cached_archive_validation(
                checkpoint, archive_path, validate_project_archive
            )
            if not valid:
                return self._checkpoint_unavailable(
                    checkpoint,
                    error=f"Archive checkpoint is unreadable: {error}",
                    reason_code="checkpoint_archive_unreadable",
                    next_action="Create a new checkpoint; do not restore the damaged archive.",
                )
            if checkpoint.get("originalArchiveRefs"):
                try:
                    with self._referenced_archive_members(checkpoint):
                        pass
                except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile) as exc:
                    return self._checkpoint_unavailable(
                        checkpoint, error=f"Original checkpoint archive is unavailable: {exc}",
                        reason_code="checkpoint_archive_unreadable",
                        next_action="Verify that the original checkpoint for this operation still exists.",
                    )
            return {"ok": True}
        git_root = Path(str(checkpoint.get("gitRoot") or ""))
        ref = str(checkpoint.get("checkpointRef") or "")
        pathspecs = ensure_string_list(checkpoint.get("pathspecs"))
        if not git_root.exists() or not ref or not pathspecs:
            return {"ok": False, "checkpoint": checkpoint, "error": "Checkpoint metadata is incomplete."}
        verify = run_git(git_root, ["cat-file", "-e", f"{ref}^{{commit}}"])
        if not verify["ok"]:
            return {"ok": False, "checkpoint": checkpoint, "error": "Checkpoint git ref is no longer available."}
        return {"ok": True}

    def _append_checkpoint(self, record: dict[str, Any]) -> None:
        if record.get("projectRoot") and not record.get("projectReceiptId"):
            marker_id, _ = read_project_creation_marker(str(record["projectRoot"]))
            if marker_id:
                record = {**record, "projectReceiptId": marker_id}
        log_path = self._ports.checkpoint_log_path()
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with ExitStack() as files:
            # Publish one complete JSONL row at a time. The archive's project
            # scope remains held while this handle syncs, without holding up
            # appends from other projects.
            with self._ports.state.checkpoint_storage_lock:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                self._ports.ensure_jsonl_append_boundary_locked(log_path)
                handle = files.enter_context(log_path.open("a", encoding="utf-8"))
                handle.write(line)
                handle.flush()
            flush_and_fsync(handle)
        self._maybe_record_adjustment_checkpoint(record)

    def _checkpoint_archive_files(self) -> list[dict[str, Any]]:
        return snapshot_lifecycle.archive_files(self._ports.checkpoint_store_dir())

    @staticmethod
    def _original_archive_dependents(archives, records) -> dict[str, set[str]]:
        live = {item["checkpointId"] for item in archives}
        dependents: dict[str, set[str]] = {}
        for cid, checkpoint in records.items():
            if cid not in live:
                continue
            for source in ensure_dict(checkpoint.get("originalArchiveRefs")).values():
                if isinstance(source, str) and source in live and source != cid:
                    dependents.setdefault(source, set()).add(cid)
        return dependents

    def _archive_retaining_apply_recoveries(self) -> Iterator[dict[str, Any]]:
        settled_attempts: set[tuple[str, str]] = set()
        for recovery in self._coalesced_apply_recoveries(include_resolved=True):
            if self._recovery_is_unsettled(recovery):
                yield recovery
                continue
            status = recovery.get("status")
            resolution = recovery.get("resolution")
            approval = str(recovery.get("approvalId") or "").strip()
            checkpoint = str(recovery.get("checkpointId") or recovery.get("checkpoint_id") or
                             ensure_dict(recovery.get("checkpoint")).get("id") or "").strip()
            attempt = (approval, checkpoint)
            if status == "partial" and resolution == "partial_step_stopped_resumable":
                # The original checkpoint is reused by a retry. A later attempt
                # for the same approval and checkpoint can close this reference.
                if attempt not in settled_attempts:
                    yield recovery
            elif approval and checkpoint and (
                status in {"done", "resolved", "restored", "rolled_back"}
                or (status == "partial" and resolution == "verified_partial_import")
            ):
                settled_attempts.add(attempt)

    def _recovery_checkpoint_archive_ids(self) -> set[str]:
        protected: set[str] = set()
        for checkpoint in self._read_checkpoint_entries(limit=None):
            pending = ensure_dict(checkpoint.get("restorePublication"))
            if pending.get("safetyCheckpointId"):
                protected.update((checkpoint["id"], pending["safetyCheckpointId"]))
        for recovery in self._archive_retaining_apply_recoveries():
            references = [
                recovery.get("checkpointId"),
                recovery.get("checkpoint_id"),
                ensure_dict(recovery.get("checkpoint")).get("id"),
                recovery.get("restoreSafetyCheckpointId"),
                ensure_dict(recovery.get("restoreSafetyCheckpoint")).get("id"),
                *ensure_list(recovery.get("restoreSafetyCheckpointIds")),
            ]
            protected.update(
                reference.strip() for reference in references
                if isinstance(reference, str) and reference.strip()
            )
        return protected

    def _remove_empty_checkpoint_archive_parents(self, start: Path) -> None:
        root = self._ports.checkpoint_store_dir().resolve()
        current = start
        while True:
            try:
                resolved = current.resolve()
            except OSError:
                break
            if resolved == root or root not in resolved.parents:
                break
            try:
                current.rmdir()
            except OSError:
                break
            current = current.parent

    def compact_checkpoint_ledger(
        self, *, force: bool = False, now: datetime | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        with self._ports.state.checkpoint_storage_lock:
            return ledger_compaction.compact_checkpoint_jsonl(
                self._ports.checkpoint_log_path(),
                on_replaced=self._invalidate_checkpoint_log_cache,
                now=now, force=force, cancel_check=cancel_check,
            )

    def compact_apply_recovery_ledger(
        self, *, force: bool = False, now: datetime | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        with self._ports.state.apply_recovery_ledger_lock:
            return ledger_compaction.compact_apply_recovery_jsonl(
                self._ports.apply_recovery_log_path(),
                schema=APPLY_RECOVERY_SCHEMA,
                on_replaced=self._apply_recovery_reader.invalidate,
                now=now, force=force, cancel_check=cancel_check,
            )

    def _invalidate_checkpoint_log_cache(self) -> None:
        with self._checkpoint_cache_lock:
            self._checkpoint_entry_cache.clear()

    def _read_checkpoint_entries(self, limit: int | None = 500, project_root: str = "") -> list[dict[str, Any]]:
        log_path = self._ports.checkpoint_log_path()
        normalized_project = normalize_filesystem_path(project_root) if project_root else ""

        def parse_line(raw_line: bytes, at_start: bool) -> dict[str, Any] | None:
            try:
                line = raw_line.decode("utf-8-sig" if at_start else "utf-8")
                payload = _load_strict_json(line)
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                return None
            return payload if _checkpoint_record_state(payload) == "valid" else None

        parsed = read_incremental_checkpoint_entries(
            self._checkpoint_entry_cache, self._checkpoint_cache_lock, log_path, parse_line,
        )
        if normalized_project:
            seen_roots: dict[str, bool] = {}
            filtered: list[dict[str, Any]] = []
            for payload in parsed:
                raw_root = str(payload.get("projectRoot") or "")
                matched = seen_roots.get(raw_root)
                if matched is None:
                    matched = normalize_filesystem_path(raw_root) == normalized_project
                    seen_roots[raw_root] = matched
                if matched:
                    filtered.append(payload)
            parsed = filtered
        if limit is None:
            return list(reversed(parsed))
        return list(reversed(parsed[-max(1, min(limit, 1000)) :]))

    def _load_checkpoint(self, checkpoint_id: str) -> dict[str, Any] | None:
        if not checkpoint_id:
            return None
        for entry in self._read_checkpoint_entries(limit=None):
            if entry.get("id") == checkpoint_id:
                return entry
        return None

    def _iter_apply_recovery_entries(
        self, *, on_bad_line: Callable[[], None] | None = None,
    ) -> Iterator[dict[str, Any]]:
        yield from self._apply_recovery_reader.iter_entries(
            self._ports.apply_recovery_log_path(), schema=APPLY_RECOVERY_SCHEMA, on_bad_line=on_bad_line,
        )

    def _append_apply_recovery_entry(
        self, entry: dict[str, Any], *, expected: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        now = utc_now_iso()
        payload = redact_sensitive(
            {
                "schema": APPLY_RECOVERY_SCHEMA,
                "updatedAt": now,
                **entry,
            }
        )
        if not payload.get("createdAt"):
            payload["createdAt"] = now
        log_path = self._ports.apply_recovery_log_path()
        line = json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n"
        with ExitStack() as files:
            with self._ports.state.apply_recovery_ledger_lock:
                if expected is not None:
                    latest = next((row for row in self._active_apply_recoveries() if row["id"] == entry.get("id")), None)
                    if latest != expected:
                        return None
                log_path.parent.mkdir(parents=True, exist_ok=True)
                handle = files.enter_context(log_path.open("a", encoding="utf-8"))
                handle.write(line)
                handle.flush()
            flush_and_fsync(handle)
        if payload.get("checkpointId") and not self._recovery_is_unsettled(payload):
            self.schedule_archive_prune()
        return payload

    def _recovery_is_unsettled(self, recovery: dict[str, Any]) -> bool:
        checker = getattr(self._ports.approval, "apply_recovery_is_active", None)
        if callable(checker):
            return bool(checker(recovery))
        return str(recovery.get("status") or "") in APPLY_RECOVERY_ACTIVE_STATUSES

    def _coalesced_apply_recoveries(
        self,
        *,
        include_resolved: bool = False,
        include_job_unavailable_current_project: bool = False,
        on_bad_line: Callable[[], None] | None = None,
    ) -> list[dict[str, Any]]:
        from unity_import_recovery import completed_import_readback_job, import_readback_job_unavailable

        states: dict[str, dict[str, Any]] = {}
        # Unresolved recoveries remain authoritative regardless of log age.
        for entry in self._iter_apply_recovery_entries(on_bad_line=on_bad_line):
            recovery_id = str(entry.get("id") or "").strip()
            if not recovery_id:
                continue
            states[recovery_id] = merge_apply_recovery_entry(states.get(recovery_id), entry)
        recoveries = list(states.values())
        for recovery in recoveries:
            if import_readback_job_unavailable(recovery):
                recovery["importJobUnavailable"] = True
                if "needsUserAttention" in recovery:
                    recovery["needsUserAttention"] = False
            if recovery.get("reminderDismissed") is True and "needsUserAttention" in recovery:
                recovery["needsUserAttention"] = False
            if (
                recovery.get("status") == "partial"
                and recovery.get("resolution") == "partial_step_stopped_resumable"
                and recovery.get("importOperation")
                and completed_import_readback_job(recovery.get("resultSummary"))
                and "needsUserAttention" in recovery
            ):
                recovery["needsUserAttention"] = False
            if recovery.get("importOperation") or recovery.get("targetTool") == "vrcforge_import_outfit_package":
                hint = ensure_dict(recovery.get("readbackHint"))
                path = hint.get("packagePath") or hint.get("unityPackagePath")
                if isinstance(path, str) and path.strip():
                    recovery["operationLabel"] = path.replace("\\", "/").rsplit("/", 1)[-1][:200]
        if not include_resolved:
            boundary_cache: dict[str, dict[str, Any]] = {}
            recoveries = [
                recovery for recovery in recoveries
                if (
                    self._recovery_is_unsettled(recovery)
                    or (
                        include_job_unavailable_current_project
                        and recovery.get("importJobUnavailable") is True
                        and recovery.get("status") in {"partial", "unknown"}
                    )
                )
                and self._record_belongs_to_current_project(recovery, boundary_cache=boundary_cache)[0]
            ]
        return sorted(
            recoveries,
            key=lambda item: str(item.get("updatedAt") or item.get("createdAt") or ""),
            reverse=True,
        )

    def _active_apply_recoveries(self) -> list[dict[str, Any]]:
        return self._coalesced_apply_recoveries(include_resolved=False)

    def pending_handoff_writes(
        self, session_id: str, project_root: str, *, on_read_problem: Callable[[], None] | None = None,
        receipt_reader: Callable[[str, str], Iterable[Mapping[str, Any]]] | None = None,
        live_handles: set[str] | None = None,
    ) -> list[dict[str, str]]:
        """Describe only this session's still-unconfirmed writes for compaction.

        A recovery row can outlive the runtime receipt that settled it (for
        example when the reply was lost after the write).  When the owning
        caller can provide an exact session/project receipt read, use only a
        matching verified terminal operation to hide that stale row.  This is
        deliberately a read-side projection: it never appends a recovery
        record or retries the write.
        """
        if not session_id:
            return []
        project = normalize_filesystem_path(project_root) if project_root else ""
        try:
            pending = self._coalesced_apply_recoveries(on_bad_line=on_read_problem)
        except OSError:
            if on_read_problem is not None:
                on_read_problem()
            return []
        scoped_pending = [
            row for row in pending
            if row.get("sessionId") == session_id
            and (normalize_filesystem_path(row["projectRoot"]) if row.get("projectRoot") else "") == project
        ]
        if not scoped_pending:
            return []
        receipts: tuple[Mapping[str, Any], ...] = ()
        if project and receipt_reader is not None:
            try:
                receipts = tuple(row for row in receipt_reader(session_id, project_root)
                                 if isinstance(row, Mapping) and row.get("sessionId") == session_id
                                 and row.get("projectRoot") and normalize_filesystem_path(row["projectRoot"]) == project)
            except (OSError, RuntimeError):
                # A receipt read is advisory for compaction.  Preserve the
                # conservative pending result if the exact owner read fails.
                if on_read_problem is not None:
                    on_read_problem()
        unresolved = [row for row in scoped_pending if not self._has_verified_runtime_receipt(row, receipts)]
        if live_handles is not None:
            for row in unresolved:
                live_handles.update(value for record in (row, ensure_dict(row.get("resultSummary")))
                                    for key in ("id", "operationId", "executionId", "approvalId", "checkpointId", "jobId")
                                    if isinstance(value := record.get(key), str) and value)
        return [
            {"id": row["id"], "operation": str(row.get("targetTool") or "Update project"),
             "reader": "vrcforge_preview_interrupted_apply_recovery"}
            for row in unresolved
        ]

    @staticmethod
    def _has_verified_runtime_receipt(
        recovery: Mapping[str, Any], receipts: Iterable[Mapping[str, Any]],
    ) -> bool:
        """Require the same operation and tool, with a verified committed result."""
        operation_id = str(recovery.get("operationId") or recovery.get("approvalId") or "").strip()
        target_tool = str(recovery.get("targetTool") or "").strip()
        if not operation_id or not target_tool:
            return False
        execution_id = str(recovery.get("executionId") or "").strip()
        checkpoint_id = recovery.get("checkpointId")
        terminal = {"done", "completed", "applied", "written", "ok", "executed", "verified"}
        for receipt in receipts:
            approval_ids = ensure_list(receipt.get("approvalIds"))
            steps = [step for step in ensure_list(receipt.get("steps")) if isinstance(step, Mapping)
                     and step.get("tool") == target_tool]
            for step in (receipt, *steps):
                summary = ensure_dict(step.get("resultSummary"))
                outcome = ensure_dict(step.get("outcome"))
                tool = step.get("tool") or step.get("targetTool") or step.get("writeTool")
                if tool != target_tool:
                    continue
                actual_execution = outcome.get("executionId") or summary.get("executionId") or step.get("executionId")
                actual_checkpoint = outcome.get("checkpointId") or summary.get("checkpointId") or step.get("checkpointId")
                same_checkpoint = bool(checkpoint_id and checkpoint_id == actual_checkpoint)
                if execution_id and execution_id != actual_execution and not same_checkpoint:
                    continue
                ids = (step.get("operationId"), step.get("approvalId"), step.get("actionId"),
                       outcome.get("operationId"), outcome.get("approvalId"))
                # A checkpoint identifies the approved target across retries.
                # The run-level approval alone cannot bind parallel writes.
                sole_approval = (step is not receipt and approval_ids == [operation_id]
                                 and (execution_id or same_checkpoint or len(steps) == 1))
                if operation_id not in ids and not sole_approval:
                    continue
                status = outcome.get("status") or summary.get("status") or step.get("status")
                committed = outcome.get("committed", summary.get("committed", step.get("committed")))
                readback = ensure_dict(outcome.get("readbackEvidence"))
                verified = outcome.get("readbackVerified", readback.get("readbackVerified",
                    summary.get("readbackVerified", step.get("readbackVerified"))))
                verification = ensure_dict(outcome.get("verification") or step.get("verification"))
                if (status in terminal and committed is True
                        and (verified is True or (verified is not False and verification.get("state") == "passed"))):
                    return True
        return False

    def _select_apply_recovery(self, params: dict[str, Any], *, include_resolved: bool = False) -> dict[str, Any] | None:
        recovery_ids = {str(params[key]).strip() for key in ("recovery_id", "recoveryId", "id") if params.get(key)}
        checkpoint_ids = {str(params[key]).strip() for key in ("checkpoint_id", "checkpointId") if params.get(key)}
        if len(recovery_ids) > 1 or len(checkpoint_ids) > 1:
            raise AgentGatewayError("Recovery selector aliases must identify the same exact record or checkpoint.", status_code=400)
        requested_id = next(iter(recovery_ids), "")
        checkpoint_id = next(iter(checkpoint_ids), "")
        recoveries = self._coalesced_apply_recoveries(
            include_resolved=include_resolved,
            include_job_unavailable_current_project=not include_resolved,
        )
        if requested_id:
            for recovery in recoveries:
                if recovery.get("id") == requested_id:
                    if checkpoint_id and str(recovery.get("checkpointId") or "") != checkpoint_id:
                        raise AgentGatewayError("checkpointId does not belong to the selected recoveryId.", status_code=400)
                    return recovery
            return None
        if checkpoint_id:
            for recovery in recoveries:
                if str(recovery.get("checkpointId") or "") == checkpoint_id:
                    return recovery
            return None
        return recoveries[0] if recoveries else None

    def _classify_apply_recovery_incident(self, text: str, target_tool: str = "") -> str:
        lowered = f"{text or ''} {target_tool or ''}".lower()
        if any(token in lowered for token in ("timeout", "timed out", "hang", "hung", "not responding")):
            return "unity_timeout_or_hang"
        if any(token in lowered for token in ("crash", "crashed", "exited", "exit", "process died", "quit")):
            return "unity_process_exit"
        if any(token in lowered for token in ("modal", "dialog", "busy", "locked", "license")):
            return "unity_modal_or_busy"
        if any(token in lowered for token in ("mcp", "bridge", "connect", "disconnected", "unavailable", "offline")):
            return "unity_bridge_unavailable"
        if any(token in lowered for token in ("package", "manifest", "dependency", "compile", "compiler")):
            return "package_or_compile_conflict"
        return "write_interrupted"

    def _read_adjustment_checkpoint_entries(self) -> list[dict[str, Any]]:
        if not self._ports.adjustment_checkpoint_log_path().exists():
            return []
        try:
            payload = json.loads(self._ports.adjustment_checkpoint_log_path().read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        raw_entries = payload.get("checkpoints") if isinstance(payload, dict) else []
        if not isinstance(raw_entries, list):
            return []
        entries = [item for item in raw_entries if isinstance(item, dict)]
        return sorted(entries, key=lambda item: str(item.get("updatedAt") or item.get("createdAt") or ""), reverse=True)

    def _write_adjustment_checkpoint_entries(self, entries: list[dict[str, Any]]) -> None:
        self._ports.adjustment_checkpoint_log_path().parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema": "vrcforge.adjustment_checkpoint_timeline.v1",
            "updatedAt": utc_now_iso(),
            "checkpoints": entries,
        }
        self._ports.adjustment_checkpoint_log_path().write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def _load_adjustment_checkpoint(self, entry_id: str) -> dict[str, Any] | None:
        if not entry_id:
            return None
        for entry in self._read_adjustment_checkpoint_entries():
            if entry.get("id") == entry_id:
                return entry
        return None

    def _normalize_adjustment_checkpoint_kind(self, value: Any, *, required: bool) -> str:
        kind = str(value or "").strip().lower().replace("_", "-")
        if kind in {"blendshape", "face-tuning", "facial", "face"}:
            return "face"
        if kind in {"material", "shader-material", "shader-tuning", "shader"}:
            return "shader"
        if required:
            raise AgentGatewayError("kind must be one of: face, shader.", status_code=400)
        return ""

    def _resolve_or_create_adjustment_base_checkpoint(self, params: dict[str, Any]) -> dict[str, Any]:
        checkpoint_id = str(params.get("checkpointId") or params.get("checkpoint_id") or "").strip()
        if checkpoint_id:
            checkpoint = self._load_checkpoint(checkpoint_id)
            if not checkpoint:
                return {"ok": False, "error": "checkpointId was not found."}
            return checkpoint
        target_tool = str(params.get("targetTool") or params.get("target_tool") or "vrcforge_manual_adjustment_checkpoint")
        if target_tool == "vrcforge_restore_checkpoint":
            return {"ok": False, "error": "restore checkpoints cannot be used as adjustment snapshots."}
        fake_approval = {"id": str(params.get("approvalId") or ""), "targetTool": target_tool}
        arguments = {
            "projectRoot": str(params.get("projectRoot") or params.get("project_root") or "").strip(),
            "avatarPath": str(params.get("avatarPath") or params.get("avatar_path") or "").strip(),
        }
        return self._ports.approval.create_pre_write_checkpoint(fake_approval, arguments) or {"ok": False, "error": "checkpoint creation was skipped."}

    def _build_adjustment_checkpoint_entry(
        self,
        params: dict[str, Any],
        checkpoint: dict[str, Any],
        *,
        kind: str,
        existing: dict[str, Any],
    ) -> dict[str, Any]:
        now = utc_now_iso()
        project_root = str(params.get("projectRoot") or params.get("project_root") or checkpoint.get("projectRoot") or existing.get("projectRoot") or "")
        project_receipt_id = str(
            checkpoint.get("projectReceiptId")
            or existing.get("projectReceiptId")
            or (read_project_creation_marker(project_root)[0] if project_root else "")
            or ""
        ).strip()
        entry = {
            "id": existing.get("id") or f"adj_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}_{secrets.token_hex(3)}",
            "schema": "vrcforge.adjustment_checkpoint.v1",
            "kind": kind,
            "createdAt": existing.get("createdAt") or now,
            "updatedAt": now,
            "checkpointId": str(checkpoint.get("id") or ""),
            "targetTool": str(checkpoint.get("targetTool") or params.get("targetTool") or params.get("target_tool") or ""),
            "projectRoot": project_root,
            **({"projectReceiptId": project_receipt_id} if project_receipt_id else {}),
            "avatarPath": str(params.get("avatarPath") or params.get("avatar_path") or existing.get("avatarPath") or ""),
            "label": str(params.get("label") or existing.get("label") or self._default_adjustment_checkpoint_label(kind, checkpoint)),
            "description": str(params.get("description") if "description" in params else existing.get("description") or ""),
            "tags": self._normalize_tags(params.get("tags") if "tags" in params else existing.get("tags")),
            "compareGroup": str(params.get("compareGroup") or params.get("compare_group") or existing.get("compareGroup") or kind),
            "source": str(params.get("source") or existing.get("source") or "manual"),
            "checkpoint": {
                "id": checkpoint.get("id"),
                "status": checkpoint.get("status"),
                "ok": checkpoint.get("ok"),
                "strategy": checkpoint.get("strategy"),
                "createdAt": checkpoint.get("createdAt"),
                "targetTool": checkpoint.get("targetTool"),
            },
            "restoreTool": "vrcforge_restore_checkpoint",
            "manualCrud": {"create": True, "read": True, "update": True, "delete": True, "overwrite": True},
        }
        if existing.get("revisions"):
            entry["revisions"] = ensure_list(existing.get("revisions"))
            entry["overwriteCount"] = int(existing.get("overwriteCount") or len(entry["revisions"]))
        return entry

    def _apply_adjustment_checkpoint_metadata(self, entry: dict[str, Any], params: dict[str, Any]) -> None:
        for source_key, target_key in (
            ("label", "label"),
            ("description", "description"),
            ("avatarPath", "avatarPath"),
            ("avatar_path", "avatarPath"),
            ("projectRoot", "projectRoot"),
            ("project_root", "projectRoot"),
            ("compareGroup", "compareGroup"),
            ("compare_group", "compareGroup"),
        ):
            if source_key in params:
                entry[target_key] = str(params.get(source_key) or "")
        if "tags" in params:
            entry["tags"] = self._normalize_tags(params.get("tags"))

    def _normalize_tags(self, value: Any) -> list[str]:
        if isinstance(value, list):
            raw = value
        elif isinstance(value, str):
            raw = re.split(r"[,;\s]+", value)
        else:
            raw = []
        tags: list[str] = []
        for item in raw:
            tag = re.sub(r"[^A-Za-z0-9_.:-]+", "-", str(item or "").strip()).strip("-")
            if tag and tag not in tags:
                tags.append(tag[:48])
        return tags[:24]

    def _default_adjustment_checkpoint_label(self, kind: str, checkpoint: dict[str, Any]) -> str:
        target_tool = str(checkpoint.get("targetTool") or "")
        prefix = "Face" if kind == "face" else "Shader"
        if target_tool:
            return f"{prefix} checkpoint before {target_tool}"
        return f"{prefix} checkpoint"

    def _maybe_record_adjustment_checkpoint(self, record: dict[str, Any]) -> None:
        if record.get("strategy") == "scene_precision":
            return
        target_tool = str(record.get("targetTool") or "")
        kind = ADJUSTMENT_CHECKPOINT_TARGETS.get(target_tool)
        if not kind or not record.get("ok") or not record.get("id"):
            return
        entries = self._read_adjustment_checkpoint_entries()
        checkpoint_id = str(record.get("id") or "")
        if any(entry.get("checkpointId") == checkpoint_id for entry in entries):
            return
        entry = self._build_adjustment_checkpoint_entry(
            {"source": "automatic", "projectRoot": record.get("projectRoot") or ""},
            record,
            kind=kind,
            existing={},
        )
        entry["source"] = "automatic"
        entries.insert(0, entry)
        self._write_adjustment_checkpoint_entries(entries)
