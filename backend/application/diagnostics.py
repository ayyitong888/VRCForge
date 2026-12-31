"""Compose Doctor health reports, supervised repairs and support snapshots."""
from __future__ import annotations

import asyncio
import hashlib
import os
import re
import secrets
import sys
import time
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock, RLock
from typing import TYPE_CHECKING, Any, Callable, Literal

import vrcforge_runtime_paths as runtime_paths
from agent_goal_store import GOAL_DELIVERY_RESULT_SCHEMA
from backend.common import redaction
from backend.common.paths import path_is_reparse_or_link
from backend.common.values import ensure_dict, utc_now_iso
from backend.diagnostics import doctor as doctor_checks
from backend.diagnostics.logs import DashboardLogs
from backend.diagnostics.sidebar import DoctorSidebar, unity_readiness
from backend.diagnostics.support import SupportArchive
from backend.sessions import project_index, transcripts
from backend.tools.contracts import AgentGatewayError
from backend.unity import (
    animation as unity_animation, backup as unity_backup, build as unity_build,
    inspection as unity_inspection, job_status as unity_job_status,
    validation as unity_validation, validation_report_summary,
)
from backend.workspace.connection import build_agent_connection_request
from backend.workspace import processes as workspace_processes, selection as workspace_selection
from core_upgrade_readiness import (
    CORE_COMPILE_BLOCKER, CORE_COMPILE_FAILURE_INSTRUCTION, CORE_COMPILE_FAILURE_MESSAGE, core_compile_failure_guidance,
)
from dashboard_api_models import ConnectionRequest, DiagnosticsConfigRequest, ShaderMaterialScanRequest, SupportBundleRequest, UnityMcpRepairRequest
from diagnostic_safety import TRACE_REQUIRES_DEVELOPER_OPTIONS, available_log_levels, build_safety_posture
from doctor_service import DoctorService, DoctorServiceError, PhaseLog
from runtime_error_schema import runtime_error, runtime_error_from_exception
from sdk_panel_alerts import apply_sdk_panel_coverage, sdk_panel_alert_report
from session_store_integrity import SESSION_STORE_INTEGRITY_SCHEMA, SessionStoreTarget, repair_session_store, scan_session_store, scan_session_stores

if TYPE_CHECKING:
    from backend.application.workspace import WorkspaceSnapshots
    from package_install_workflow_service import PackageDetectionService, PackageInstallWorkflowService
    from shader_vision_protection_service import ShaderVisionProtectionService
    from wardrobe_outfit_workflow_service import WardrobeArtifactReadService
    from agent_skill_registry import AgentSkillRegistryService
    from backend.approval.recovery import AgentCheckpointRecoveryService
    from backend.approval.transactions import AgentApprovalTransactionService
    from backend.external.config import ExternalConfigStore
    from backend.skills.packages import SkillPackages
    from backend.tasks.goals import AgentGoalService
    from doctor_readiness_report_service import DoctorReadinessReportService
    from sub_agent_collaboration_service import SubAgentCollaborationService
    from unity_status_service import UnityStatusService
    from vrchat_blendshape_agent import Settings

DOCTOR_RULE_COPY: dict[str, tuple[str, str]] = {
    "app.config": ("Provider and vision settings must remain recoverable without silently discarding unknown or legacy values.", "Run Safe fix to create a verified backup and canonicalize a valid document."),
    "app.runtime_settings": ("The runtime settings file controls Unity bridge defaults and legacy provider fallback.", "Repair the file manually when fallback mode is active; Doctor never replaces malformed settings with an empty document."),
    "doctor.port": ("Loopback listener ownership prevents accidental public exposure and ambiguous runtime connections.", "Close the foreign process or change the configured port; Doctor never kills a process."),
    "desktop.install_integrity": ("Installed desktop and backend bytes must match the package that was built and shipped.", "Reinstall from a verified VRCForge package if version or file hashes do not match."),
    "checkpoint.backend": ("Every write depends on readable checkpoint evidence for rollback.", "Run Safe fix to recreate missing storage and quarantine malformed JSONL rows."),
    "skills.registry": ("Only eligible Skills should be exposed to the runtime and external agents.", "Run Safe fix to quarantine broken user manifests and disable signature failures without deleting evidence."),
    "session.storage": ("Chat, goal, run, and sub-agent continuity depends on durable stores that do not silently lose corrupt records.", "Run Safe fix for app-owned data; Unity-project data remains approval-gated."),
    "unity.mcp.package": ("The project-scoped MCP Core is bundled with the VRCForge Unity plugin.", "Repair the VRCForge plugin install; no separate MCP package is required."),
}


class TraceLoggingRequiresDeveloperOptions(ValueError):
    pass


@dataclass
class DiagnosticSettings:
    logs: DashboardLogs
    transition_lock: Lock
    advanced_state: Callable[[], dict[str, Any]]
    permission_state: Callable[[], dict[str, Any]]
    recent_audit_logs: Callable[..., list[dict[str, Any]]]

    def load_diagnostics_config(self) -> dict[str, Any]:
        state = self.diagnostics_state()
        return {
            "schema": state["schema"],
            "logLevel": state["logLevel"],
            "debugLogging": state["debugLogging"],
        }

    def save_diagnostics_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        log_level = payload.get("logLevel", payload.get("log_level"))
        debug_logging = payload.get("debugLogging", payload.get("debug_logging"))
        with self.transition_lock:
            if str(log_level or "").strip().lower() == "trace" and not self.developer_options_enabled_for_diagnostics():
                raise ValueError("Trace logging requires Developer Options.")
            self.logs.manager.update_config(log_level=log_level, debug_logging=debug_logging)
            state = self.diagnostics_state()
        return {
            "schema": state["schema"],
            "logLevel": state["logLevel"],
            "debugLogging": state["debugLogging"],
        }

    def diagnostics_state(self) -> dict[str, Any]:
        state = self.logs.manager.status()
        posture = self.safety_posture_state()
        developer_enabled = bool(posture["developerOptions"]["enabled"])
        return {
            **state,
            "logLevels": available_log_levels(developer_enabled),
            "traceRequiresDeveloperOptions": TRACE_REQUIRES_DEVELOPER_OPTIONS,
            "safetyPosture": posture,
        }

    def developer_options_enabled_for_diagnostics(self) -> bool:
        try:
            state = self.advanced_state()
        except Exception:  # noqa: BLE001 - trace availability fails closed.
            return False
        return bool(state.get("developerOptionsEnabled"))

    def safety_posture_state(self) -> dict[str, Any]:
        try:
            permission = self.permission_state()
        except Exception:  # noqa: BLE001 - posture uses safe defaults, never raw exception text.
            permission = {}
        try:
            advanced = self.advanced_state()
        except Exception:  # noqa: BLE001 - posture uses safe defaults, never raw exception text.
            advanced = {}
        return build_safety_posture(permission, advanced, self.logs.manager.log_level)

    async def emit_safety_posture_snapshot(self, phase: Literal["startup", "normal_shutdown"]) -> None:
        posture = await asyncio.to_thread(self.safety_posture_state)
        message = (
            "Safety posture captured at startup."
            if phase == "startup"
            else "Safety posture captured for normal shutdown."
        )
        await self.logs.emit_log_async(
            "info",
            "safety",
            message,
            {"phase": phase, "posture": posture},
            essential=True,
        )

    def reconcile_diagnostic_trace_policy(self) -> bool:
        with self.transition_lock:
            if self.logs.manager.log_level != "trace" or self.developer_options_enabled_for_diagnostics():
                return False
            self.logs.manager.downgrade_trace_for_startup()
            return True

    def debug_logging_enabled(self) -> bool:
        return self.logs.manager.log_level in {"debug", "trace"}

    def read_recent_logs_tool(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        values = params if isinstance(params, dict) else {}
        raw_source = values.get("source", "memory")
        if not isinstance(raw_source, str) or not raw_source.strip():
            raise ValueError("Log source must be memory or disk.")
        source = raw_source.strip().casefold()
        limit = max(1, min(int(values.get("limit", 80)), 500))
        if source == "memory":
            if "file" in values or "offset" in values:
                raise ValueError("The file and offset fields are valid only when source is disk.")
            snapshot = self.logs.recent_log_snapshot()
            return {
                "ok": True,
                "source": "memory",
                "logs": snapshot[-limit:],
                "agentLogs": self.recent_audit_logs(limit=limit),
                "truncated": len(snapshot) > limit,
            }
        if source != "disk":
            raise ValueError("Log source must be memory or disk.")
        file_name = values.get("file")
        if file_name is None:
            if "offset" in values:
                raise ValueError("The offset field requires an explicit disk filename.")
            return {"ok": True, "source": "disk", "files": self.logs.manager.history_file_names(), "truncated": False}
        if not isinstance(file_name, str) or not file_name.strip():
            raise ValueError("A log filename is required when source is disk.")
        offset = values.get("offset")
        if offset is not None and (type(offset) is not int or offset < 0):
            raise ValueError("Log offset must be an integer greater than or equal to 0.")
        result = self.logs.manager.read_history(file_name, limit=limit, offset=offset)
        return {"ok": True, **result}

    def update_app_diagnostics_guarded(self, request: DiagnosticsConfigRequest) -> dict[str, Any]:
        with self.transition_lock:
            if request.log_level == "trace" and not self.developer_options_enabled_for_diagnostics():
                raise TraceLoggingRequiresDeveloperOptions("Trace logging requires Developer Options.")
            self.logs.manager.update_config(
                log_level=request.log_level,
                debug_logging=request.debug_logging,
            )
            return self.diagnostics_state()


@dataclass
class Diagnostics:
    skills: AgentSkillRegistryService
    checkpoints: AgentCheckpointRecoveryService
    state_root: Callable[[], Path]
    approvals: AgentApprovalTransactionService
    gateway_lock: RLock
    local_write_guard: Callable[[], AbstractContextManager]
    runtime_run_path: Callable[[], Path]
    goals: AgentGoalService
    progress_path: Callable[[], Path]
    questions_path: Callable[[], Path]
    subagents: SubAgentCollaborationService
    skill_packages: SkillPackages
    skill_package_lock: RLock
    artifact_url: Callable[[str], str]
    config_lock: RLock
    log_dir: Path
    config_path: Path
    external_config: ExternalConfigStore
    listener_address: Callable[[], tuple[str, int]]
    gateway_url: Callable[[], str]
    lease_owned: Callable[[], bool]
    version: str
    detect_package: Callable[[Path | None, list[str]], dict[str, Any]]
    build_health: Callable[..., dict[str, Any]]
    build_bootstrap: Callable[..., dict[str, Any]]
    readiness_report: DoctorReadinessReportService
    sidebar: DoctorSidebar
    reload_config: Callable[[], Any]
    unity_status: UnityStatusService
    unity_repair_lock: Lock
    load_settings: Callable[[ConnectionRequest], Settings]
    logs: DashboardLogs
    recent_audit_logs: Callable[..., list[dict[str, Any]]]
    data_root_status: Callable[[Path], dict[str, Any]]
    settings: DiagnosticSettings
    archive: SupportArchive
    doctor_service: Callable[[], DoctorService] = field(init=False)

    def _package_doctor_check(
        self,
        check_id: str,
        title: str,
        project_path: Path | None,
        package_ids: list[str],
        why_it_matters: str,
        how_to_fix: str,
        optional: bool = False,
    ) -> dict[str, Any]:
        info = self.detect_package(project_path, package_ids)
        if project_path is None:
            status = "unknown"
            message = "No Unity environment root is selected; dependency version detection was skipped."
        elif info.get("resolution") == "version_mismatch":
            status = "warning"
            message = info["warning"]
        elif info.get("installed") is None:
            status = "unknown"
            message = info.get("warning") or f"{title} package resolution has not been confirmed."
        elif info.get("installed"):
            status = "ok"
            version = str(info.get("version") or "").strip()
            suffix = f" {version}" if version else ""
            message = f"{title} is detected{suffix}."
        else:
            status = "warning" if optional else "error"
            message = f"{title} was not detected."
        return doctor_checks._doctor_check(check_id, title, status, message, why_it_matters, how_to_fix, info)

    def _detect_checkpoint_doctor(self, _context: dict[str, Any]) -> dict[str, Any]:
        inspection = self.checkpoints.inspect_checkpoint_storage()
        status = str(inspection.get("status") or "unknown")
        message = {
            "ok": "Checkpoint storage and its JSONL projection are healthy.",
            "warning": "Checkpoint storage needs a safe repair before new writes are trusted.",
            "error": "Checkpoint storage is unsafe or unreadable; writes must remain blocked.",
        }.get(status, "Checkpoint storage could not be fully inspected.")
        return {"status": status, "message": message, "detail": inspection}

    def _repair_checkpoint_doctor(self, _context: dict[str, Any], _mode: str, phases: PhaseLog) -> dict[str, Any]:
        before = self.checkpoints.inspect_checkpoint_storage()
        phases.add("inspect", "ok" if before.get("fixable") else "warning", "Checkpoint storage was inspected under its writer lock.")
        result = self.checkpoints.repair_checkpoint_storage(expected_snapshot=str(before.get("snapshot") or ""))
        status = str(result.get("status") or "failed")
        phases.add(
            "repair",
            "ok" if status in {"healthy", "repaired"} else "warning" if status in {"busy", "needs_user_action"} else "error",
            "Checkpoint storage repair finished without deleting recovery evidence.",
            {"status": status, "changed": bool(result.get("changed")), "quarantined": bool(result.get("quarantineId"))},
        )
        return {
            "status": status if status in {"healthy", "repaired", "busy", "needs_user_action"} else "failed",
            "changed": bool(result.get("changed")),
        }

    def _skill_doctor_snapshot(self) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
        registry = self.skills.build_skill_registry()
        skills = registry.get("skills") if isinstance(registry.get("skills"), list) else []
        rows: list[dict[str, Any]] = []
        repair_candidates: list[dict[str, Any]] = []
        for skill in skills:
            if not isinstance(skill, dict):
                continue
            state, reason = doctor_checks._skill_triage_state(skill)
            skill_id = str(skill.get("name") or "unknown")
            rows.append(
                {
                    "id": skill_id,
                    "name": str(skill.get("title") or skill_id)[:120],
                    "state": state,
                    "reason": reason,
                }
            )
            if state == "broken" and str(skill.get("source") or "") == "user":
                try:
                    manifest_digest = hashlib.sha256(
                        self.skills.read_user_skill_manifest_bytes(skill)
                    ).hexdigest()
                except AgentGatewayError:
                    manifest_digest = ""
                repair_candidates.append(
                    {
                        "kind": "user_manifest",
                        "id": skill_id,
                        "storagePath": skill.get("storagePath"),
                        "manifestDigest": manifest_digest,
                    }
                )

        try:
            service = self.skill_packages.skill_package_service()
            installed = service.list_installed()
        except Exception:
            installed = []
            rows.append(
                {
                    "id": "skill-package-registry",
                    "name": "Skill package registry",
                    "state": "broken",
                    "reason": "registry_unreadable",
                }
            )
        for entry in installed:
            if not isinstance(entry, dict) or not doctor_checks._skill_signature_failed(entry):
                continue
            package_id = str(entry.get("skill_id") or entry.get("skillId") or entry.get("id") or "").strip()
            if package_id:
                repair_candidates.append({"kind": "package_signature", "id": package_id, "enabled": bool(entry.get("enabled", True))})
                rows.append({"id": package_id, "name": package_id, "state": "broken", "reason": "signature_failure"})
        rows.sort(key=lambda item: (item["state"] != "broken", item["name"].casefold(), item["id"]))
        return registry, rows, repair_candidates

    def _detect_skills_doctor(self, _context: dict[str, Any]) -> dict[str, Any]:
        registry, rows, _candidates = self._skill_doctor_snapshot()
        broken = sum(1 for row in rows if row["state"] == "broken")
        attention = sum(1 for row in rows if row["state"] != "eligible")
        status = "error" if broken else "warning" if attention else "ok"
        return {
            "status": status,
            "message": "Skill registry is healthy." if status == "ok" else "Skill registry contains unavailable or broken entries.",
            "detail": {
                "schema": registry.get("schema"),
                "count": len(rows),
                "brokenCount": broken,
                "attentionCount": attention,
                "rows": rows,
            },
        }

    def _quarantine_broken_user_skill(self, candidate: dict[str, Any]) -> bool:
        storage_value = str(candidate.get("storagePath") or "").strip()
        if not storage_value:
            return False
        source = Path(storage_value)
        safe_root = self.skills.validated_user_skills_root()
        if safe_root is None:
            return False
        root = safe_root.resolve()
        try:
            if (
                not os.path.lexists(source)
                or path_is_reparse_or_link(source)
                or not source.is_file()
            ):
                return False
            skill_dir = source.parent
            if (
                skill_dir.parent != safe_root
                or path_is_reparse_or_link(skill_dir)
                or not skill_dir.is_dir()
            ):
                return False
            resolved_source = source.resolve(strict=True)
            resolved_source.relative_to(root)
        except (OSError, ValueError):
            return False
        if resolved_source.parent != skill_dir.resolve(strict=True):
            return False
        expected_digest = str(candidate.get("manifestDigest") or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", expected_digest):
            return False
        raw = resolved_source.read_bytes()
        if hashlib.sha256(raw).hexdigest() != expected_digest:
            return False
        app_state_root = self.state_root()
        quarantine_root = app_state_root / "quarantine" / "skills"
        quarantine_chain = (
            app_state_root,
            app_state_root / "quarantine",
            quarantine_root,
        )
        try:
            if any(
                os.path.lexists(path)
                and (path_is_reparse_or_link(path) or not path.is_dir())
                for path in quarantine_chain
            ):
                return False
            quarantine_root.mkdir(parents=True, exist_ok=True)
            if any(path_is_reparse_or_link(path) or not path.is_dir() for path in quarantine_chain):
                return False
        except OSError:
            return False
        destination = quarantine_root / f"{skill_dir.name}.{hashlib.sha256(raw).hexdigest()[:16]}.quarantine"
        if os.path.lexists(destination):
            return not os.path.lexists(skill_dir)
        os.replace(skill_dir, destination)
        return True

    def _repair_skills_doctor(self, _context: dict[str, Any], _mode: str, phases: PhaseLog) -> dict[str, Any]:
        changed = False
        failures = 0
        with (
            self.local_write_guard(),
            self.skill_package_lock,
            self.skills.write_lock,
        ):
            _registry, rows, candidates = self._skill_doctor_snapshot()
            candidate_ids = {str(candidate.get("id") or "") for candidate in candidates}
            unresolved_broken = any(
                row.get("state") == "broken" and str(row.get("id") or "") not in candidate_ids
                for row in rows
            )
            for candidate in candidates:
                try:
                    if candidate.get("kind") == "user_manifest":
                        candidate_changed = self._quarantine_broken_user_skill(candidate)
                    else:
                        result = self.skill_packages.skill_package_service().set_enabled(str(candidate.get("id") or ""), False)
                        candidate_changed = bool(result.changed)
                    changed = candidate_changed or changed
                except Exception:
                    failures += 1
        phases.add(
            "quarantine_or_disable",
            "error" if failures else "ok",
            "Broken user manifests were quarantined and signature failures were disabled without deletion.",
            {"candidateCount": len(candidates), "changed": changed, "failureCount": failures},
        )
        if failures or unresolved_broken:
            return {"status": "needs_user_action", "changed": changed}
        if changed:
            return {"status": "repaired", "changed": True}
        return {"status": "needs_user_action" if candidates else "healthy", "changed": False}

    def _session_store_targets(self, context: dict[str, Any]) -> list[SessionStoreTarget]:
        subagent_targets = self.subagents.maintenance_targets()
        targets = [
            SessionStoreTarget(
                "session.chat.app",
                project_index.chat_transcripts_path(),
                "app_owned",
                "json",
                required_list_field="chats",
                required_list_item_kind="chat",
                document_version_field="version",
                known_document_versions=transcripts.CHAT_DOCUMENT_VERSIONS,
                guard_root=project_index.chat_transcripts_path().parent,
                max_bytes=transcripts.CHAT_TRANSCRIPTS_MAX_BYTES,
                max_list_items=transcripts.CHAT_TRANSCRIPTS_MAX_CHATS,
            ),
            SessionStoreTarget(
                "session.chat.index",
                project_index.chat_project_index_path(),
                "app_owned",
                "json",
                required_list_field="projectPaths",
                required_list_item_kind="nonempty_string",
                document_version_field="version",
                known_document_versions=(1,),
                guard_root=project_index.chat_project_index_path().parent,
                max_bytes=transcripts.CHAT_TRANSCRIPTS_MAX_BYTES,
                max_list_items=project_index.CHAT_REQUESTED_PROJECT_PATH_LIMIT,
            ),
            SessionStoreTarget(
                "session.runtime-runs",
                self.runtime_run_path(),
                "app_owned",
                "jsonl",
                ("vrcforge.runtime_run.v1",),
                schema_required=True,
                required_string_fields=("id", "createdAt", "event"),
                guard_root=self.runtime_run_path().parent,
                stream_jsonl=True,
            ),
            SessionStoreTarget(
                "session.agent-goals",
                self.goals.log_path,
                "app_owned",
                "jsonl",
                ("vrcforge.agent_goal.v1", "vrcforge.agent_goal.v2"),
                schema_required=True,
                required_string_fields=("event",),
                guard_root=self.goals.log_path.parent,
            ),
            SessionStoreTarget(
                "session.agent-progress",
                self.progress_path(),
                "app_owned",
                "jsonl",
                ("vrcforge.agent_progress.v1",),
                schema_required=True,
                required_string_fields=("id", "createdAt", "event"),
                guard_root=self.progress_path().parent,
            ),
            SessionStoreTarget(
                "session.agent-questions",
                self.questions_path(),
                "app_owned",
                "jsonl",
                ("vrcforge.agent_question.v1",),
                schema_required=True,
                required_string_fields=("id", "createdAt", "event"),
                guard_root=self.questions_path().parent,
            ),
            SessionStoreTarget(
                "session.subagent-events",
                subagent_targets.event_log_path,
                "app_owned",
                "jsonl",
                (subagent_targets.log_schema,),
                schema_required=True,
                required_string_fields=("timestamp", "taskId", "event"),
                required_object_fields=("task",),
                guard_root=subagent_targets.artifact_dir,
            ),
        ]
        with transcripts.CHAT_TRANSCRIPTS_LOCK:
            remembered_project_paths = project_index.requested_chat_project_paths()
        project_values = {
            str(item).strip()
            for item in [*project_index.load_chat_project_index_paths(), *remembered_project_paths]
            if str(item).strip()
        }
        selected = str(context.get("selected_project_path") or "").strip()
        if selected:
            project_values.add(selected)
        for project_path in sorted(project_values):
            project_root = project_index.resolve_chat_project_root(project_path)
            if project_root is None:
                continue
            path = project_root / ".vrcforge" / "chat-transcripts.json"
            suffix = hashlib.sha256(project_index.normalize_chat_project_key(project_path).encode("utf-8", errors="replace")).hexdigest()[:16]
            targets.append(
                SessionStoreTarget(
                    f"session.chat.project.{suffix}",
                    path,
                    "project_owned",
                    "json",
                    required_list_field="chats",
                    required_list_item_kind="chat",
                    document_version_field="version",
                    known_document_versions=transcripts.CHAT_DOCUMENT_VERSIONS,
                    guard_root=project_root,
                    max_bytes=transcripts.CHAT_TRANSCRIPTS_MAX_BYTES,
                    max_list_items=transcripts.CHAT_TRANSCRIPTS_MAX_CHATS,
                )
            )
        for result_path in sorted(self.goals.result_dir.glob("*.json")):
            suffix = hashlib.sha256(result_path.name.encode()).hexdigest()[:16]
            targets.append(
                SessionStoreTarget(
                    f"session.goal-result.{suffix}",
                    result_path,
                    "app_owned",
                    "json",
                    (GOAL_DELIVERY_RESULT_SCHEMA,),
                    schema_required=True,
                    required_string_fields=("deliveryId", "goalId", "clientTurnId", "completedAt"),
                    required_object_fields=("response",),
                    guard_root=self.goals.result_dir,
                )
            )
        subagent_results = subagent_targets.result_dir
        for result_path in sorted(subagent_results.glob("*.json")):
            suffix = hashlib.sha256(result_path.name.encode()).hexdigest()[:16]
            targets.append(
                SessionStoreTarget(
                    f"session.subagent-result.{suffix}",
                    result_path,
                    "app_owned",
                    "json",
                    (subagent_targets.result_schema,),
                    schema_required=True,
                    required_string_fields=("taskId",),
                    required_object_fields=("result",),
                    guard_root=subagent_results,
                )
            )
        return targets

    def _unavailable_session_project_stores(self, context: dict[str, Any]) -> list[dict[str, Any]]:
        values = {str(item).strip() for item in project_index.load_chat_project_index_paths() if str(item).strip()}
        selected = str(context.get("selected_project_path") or "").strip()
        if selected:
            values.add(selected)
        unavailable: list[dict[str, Any]] = []
        for value in sorted(values):
            if project_index.resolve_chat_project_root(value) is not None:
                continue
            suffix = hashlib.sha256(value.encode("utf-8", errors="replace")).hexdigest()[:16]
            unavailable.append(
                {
                    "schema": SESSION_STORE_INTEGRITY_SCHEMA,
                    "storeId": f"session.chat.unavailable.{suffix}",
                    "basename": "chat-transcripts.json",
                    "scope": "project_owned",
                    "format": "json",
                    "status": "unsupported",
                    "reason": "project_unavailable",
                    "exists": False,
                    "digest": "",
                    "recordCount": 0,
                    "invalidCount": 0,
                    "unknownSchemaCount": 0,
                    "semanticIssueCount": 1,
                    "requiresApproval": False,
                }
            )
        return unavailable

    def _detect_session_storage_doctor(self, context: dict[str, Any]) -> dict[str, Any]:
        report = scan_session_stores(self._session_store_targets(context))
        stores = [
            *(report.get("stores") if isinstance(report.get("stores"), list) else []),
            *self._unavailable_session_project_stores(context),
        ]
        app_damage = [item for item in stores if item.get("scope") == "app_owned" and item.get("status") == "needs_repair"]
        project_damage = [item for item in stores if item.get("scope") == "project_owned" and item.get("status") == "needs_repair"]
        if project_damage and self.approvals.permission_audit_context()["fullPermission"]:
            for item in project_damage:
                item["requiresApproval"] = False
        unsupported = [item for item in stores if item.get("status") in {"error", "unsupported"}]
        status = "error" if app_damage else "warning" if project_damage or unsupported else "ok"
        return {
            "status": status,
            "message": "Session stores are healthy." if status == "ok" else "One or more session stores need explicit recovery.",
            "detail": {
                "storeCount": len(stores),
                "appRepairCount": len(app_damage),
                "projectApprovalCount": sum(item["requiresApproval"] for item in project_damage),
                "unsupportedCount": len(unsupported),
                "stores": stores,
            },
        }

    def _repair_session_storage_doctor(self, context: dict[str, Any], _mode: str, phases: PhaseLog) -> dict[str, Any]:
        changed = False
        approval_queued = 0
        failures = 0
        recovered_store_count = 0
        detected_invalid_count = 0
        invalid_quarantined_count = 0
        approval_queued_invalid_count = 0
        unresolved_count = len(self._unavailable_session_project_stores(context))
        for target in self._session_store_targets(context):
            scan = scan_session_store(target)
            if scan.get("status") in {"error", "unsupported"}:
                unresolved_count += 1
                continue
            if scan.get("status") != "needs_repair":
                continue
            detected_invalid_count += int(scan.get("invalidCount") or 0)
            if target.scope == "project_owned":
                project_root = target.path.parent.parent
                try:
                    pending = None if self.approvals.permission_audit_context()["fullPermission"] else next(
                        (
                            approval
                            for approval in self.approvals.list_approvals(include_expired=False)
                            if approval.get("status") == "pending"
                            and approval.get("targetTool") == "vrcforge_repair_project_chat_store"
                            and ensure_dict(approval.get("arguments")).get("storeId") == target.store_id
                            and ensure_dict(approval.get("arguments")).get("expectedDigest") == str(scan.get("digest") or "")
                        ),
                        None,
                    )
                    request = {"ok": True, "status": "pending", "approval": pending} if pending else self.approvals.create_apply_request(
                        {
                            "target_tool": "vrcforge_repair_project_chat_store",
                            "arguments": {
                                "projectRoot": str(project_root),
                                "projectPath": str(project_root),
                                "expectedDigest": str(scan.get("digest") or ""),
                                "storeId": target.store_id,
                            },
                            "reason": "Repair a damaged project chat transcript store through the supervised write lane.",
                            "preview": {
                                "storeId": target.store_id,
                                "scope": "project_owned",
                                "reason": str(scan.get("reason") or "needs_repair"),
                            },
                            "agent_name": "doctor",
                            "requires_explicit_approval": True,
                            "never_auto_approve": True,
                            "explicit_approval_reason": "Project chat recovery requires confirmation in restricted modes.",
                        },
                        internal_wrapper=True,
                    )
                except Exception:
                    failures += 1
                    continue
                if request.get("ok") and request.get("status") == "pending":
                    approval_queued += 1
                    approval_queued_invalid_count += int(scan.get("invalidCount") or 0)
                    continue
                result = ensure_dict(request.get("result"))
                if request.get("status") != "done" or not result.get("verified"):
                    changed = bool(result.get("changed")) or changed
                    failures += 1
                    continue
            elif target.store_id.startswith("session.subagent"):
                with self.subagents.maintenance_lock():
                    result = repair_session_store(target, scan)
            else:
                lock = transcripts.CHAT_TRANSCRIPTS_LOCK if target.store_id.startswith("session.chat") else self.gateway_lock
                with lock:
                    result = repair_session_store(target, scan)
            changed = bool(result.get("changed")) or changed
            if result.get("status") in {"repaired", "quarantined", "already_repaired"}:
                recovered_store_count += 1
            if result.get("status") in {"repaired", "quarantined"}:
                invalid_quarantined_count += int(result.get("invalidCount") or 0)
            if result.get("status") in {"failed", "conflict"}:
                failures += 1
            elif result.get("status") in {"repaired", "quarantined", "already_repaired"}:
                # A mixed JSONL can contain both syntax damage and future or
                # semantically unfamiliar records. Repair only the damaged bytes,
                # then report the preserved remainder honestly instead of claiming
                # the store healthy merely because the write succeeded.
                post_repair = scan_session_store(target)
                if post_repair.get("status") in {"error", "unsupported", "needs_repair"}:
                    unresolved_count += 1
        if failures:
            phase_status = "error"
            phase_message = "One or more session-store repairs failed."
        elif unresolved_count:
            phase_status = "warning"
            phase_message = "Unsupported or unreadable session evidence was preserved for manual recovery."
        elif approval_queued:
            phase_status = "warning"
            phase_message = "Project-owned session recovery was queued for explicit approval; no project evidence was changed yet."
        else:
            phase_status = "ok"
            phase_message = "Repairable session evidence was isolated with exact backups."
        phases.add(
            "repair_session_stores",
            phase_status,
            phase_message,
            {
                "changed": changed,
                "approvalQueuedCount": approval_queued,
                "recoveredStoreCount": recovered_store_count,
                "detectedInvalidCount": detected_invalid_count,
                "invalidQuarantinedCount": invalid_quarantined_count,
                "approvalQueuedInvalidCount": approval_queued_invalid_count,
                "unresolvedCount": unresolved_count,
                "failureCount": failures,
            },
        )
        if failures:
            return {"status": "needs_user_action", "changed": changed}
        if unresolved_count:
            return {"status": "needs_user_action", "changed": changed}
        if approval_queued:
            return {"status": "queued_for_approval", "changed": changed}
        return {"status": "repaired" if changed else "healthy", "changed": changed}

    def _repair_unity_bridge_doctor(self, context: dict[str, Any], mode: str, phases: PhaseLog) -> dict[str, Any]:
        project_path = str(context.get("selected_project_path") or "").strip()
        if not project_path:
            # An explicitly projectless Doctor view has no bridge target.
            phases.add("unity_project", "warning", "Select a Unity project before repairing its bridge.")
            return {"status": "needs_user_action", "changed": False}
        request = UnityMcpRepairRequest(
            projectPath=project_path,
            allowUnityRelaunch=mode == "force",
            waitSeconds=120 if mode == "force" else 90,
            closeTimeoutSeconds=60,
        )
        result = self.repair_unity_mcp_bridge_sync(request)
        for item in result.get("phases") or []:
            if isinstance(item, dict):
                phases.add(str(item.get("id") or "bridge"), str(item.get("status") or "warning"), str(item.get("message") or "Bridge repair phase completed."))
        return {"status": result["status"], "changed": result.get("changed", False)}

    def build_doctor_service_context(
        self,
        project_path: str | None = None, *, health: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if health is None:
            health = self.build_health() if project_path is None else self.build_health(project_path)
        selected_project = (
            doctor_checks._selected_project_path_from_health(health, workspace_selection.DASHBOARD_STATE.selected_project_path)
            if project_path is None else project_path
        )
        gateway_config = self.external_config.ensure_config()
        host, port = self.listener_address()
        skill_registry_readable = True
        try:
            package_service = self.skill_packages.skill_package_service()
            package_registry = package_service.load_registry()
            installed_packages = package_service.list_installed()
            governance = package_registry.get("governance") if isinstance(package_registry.get("governance"), dict) else {}
            trusted = governance.get("trusted_signers") or governance.get("trustedSigners") or []
            trusted_count = len(trusted) if isinstance(trusted, (list, dict)) else 0
        except Exception:
            installed_packages = []
            trusted_count = 0
            skill_registry_readable = False
        execution_mode = str(gateway_config.execution_mode or "approval")
        broad_writes = bool(gateway_config.enabled and execution_mode in {"auto", "roslyn_full_auto"})
        full_permission = execution_mode == "roslyn_full_auto"
        packaged = bool(getattr(sys, "frozen", False))
        backend_path = Path(sys.executable) if packaged else runtime_paths.ROOT_DIR / "backend" / "vrcforge_backend.exe"
        return {
            "health": health,
            "selected_project_path": selected_project,
            "app_config": {"path": self.config_path},
            "doctor_port": {
                "host": host,
                "port": port,
                "gatewayUrl": self.gateway_url(),
                "currentPid": os.getpid(),
                "ownerPid": os.getpid() if self.lease_owned() else None,
                "ownerLeaseOwned": self.lease_owned(),
            },
            "desktop_install": {
                "packaged": packaged,
                "manifestPath": runtime_paths.ROOT_DIR / "payload-integrity.json",
                "desktopVersion": os.environ.get("VRCFORGE_DESKTOP_VERSION", self.version),
                "desktopPath": runtime_paths.ROOT_DIR / "VRCForge.exe",
                "backendPath": backend_path,
                "versionPath": runtime_paths.ROOT_DIR / "VERSION",
                "stateDir": runtime_paths.USER_DATA_DIR,
            },
            "security": {
                "external_writes": {
                    "broadPermissions": broad_writes,
                    "approvalRequired": not broad_writes,
                    "checkpointRequired": True,
                    "fullPermission": full_permission,
                },
                "bind_auth": {"publicBind": host not in {"127.0.0.1", "::1", "localhost"}, "tokenRequired": gateway_config.require_token, "tokenStrong": len(gateway_config.token) >= 32},
                "mcp_exposure": {"broadExposure": host not in {"127.0.0.1", "::1", "localhost"}, "writeToolsSupervised": True},
                "process_exec": {
                    "unsafeExec": full_permission or (broad_writes and gateway_config.developer_options_enabled),
                    "approvalRequired": not broad_writes,
                    "policyBounded": not full_permission,
                    "fullPermission": full_permission,
                },
            },
            "security_meta": {
                "developerOptionsEnabled": gateway_config.developer_options_enabled,
                "tokenCreatedAt": getattr(gateway_config, "token_created_at", ""),
                "tokenRotatedAt": getattr(gateway_config, "token_rotated_at", ""),
                "trustedSignerCount": trusted_count,
                "installedSkillPackageCount": len(installed_packages),
                "skillRegistryReadable": skill_registry_readable,
            },
        }

    def _merge_registered_doctor_checks(
        self,
        checks: list[dict[str, Any]], health: dict[str, Any], project_path: str,
    ) -> list[dict[str, Any]]:
        merged = {str(check.get("id") or ""): check for check in checks}
        context = self.build_doctor_service_context(project_path, health=health)
        for detected in self.doctor_service().detect_all(context):
            check_id = str(detected.get("id") or "")
            status = str(detected.get("status") or "unknown")
            if status == "skipped":
                status = "ok"
            why, how = DOCTOR_RULE_COPY.get(
                check_id,
                ("This posture contributes to VRCForge runtime safety and recoverability.", "Review the diagnostic detail and keep this check within its supervised policy."),
            )
            fixable = bool(detected.get("fixable"))
            actions = (
                ["repair_unity_bridge", "fix", "retry", "open_logs", "copy_diagnostic_summary"]
                if check_id in {"unity.mcp.bridge", "unity.mcp.instance"}
                else ["fix", "retry", "open_logs", "copy_diagnostic_summary"]
                if fixable
                else ["retry", "open_logs", "copy_diagnostic_summary"]
            )
            merged[check_id] = doctor_checks._doctor_check(
                check_id,
                str(detected.get("title") or check_id),
                status,
                str(detected.get("message") or "Check completed."),
                why,
                how,
                detected.get("detail"),
                actions=actions,
                fixable=fixable,
                fix_modes=["safe", "force"] if check_id in {"app.config", "unity.mcp.bridge", "unity.mcp.instance"} else (["safe"] if fixable else []),
            )
        ordered_ids = [str(check.get("id") or "") for check in checks]
        extras = [check_id for check_id in merged if check_id not in ordered_ids]
        return [merged[check_id] for check_id in ordered_ids if check_id in merged] + [merged[check_id] for check_id in extras]

    def read_agentic_app_doctor(self, projectPath: str | None = None) -> dict[str, Any]:
        project_path = projectPath.strip() if projectPath is not None else None
        try:
            if project_path is None:
                report = self.readiness_report.build_app_doctor_report()
            else:
                health = self.build_health(project_path)
                report = self.readiness_report.build_app_doctor_report(health=health, project_path=project_path)
                if project_path and (snapshot := unity_readiness(health)):
                    report["unityReadiness"] = doctor_checks._redact_doctor_detail(snapshot)
            report["dataRoot"] = self.data_root_status(self.log_dir)
            try:
                diagnostic_params = {"includeResolved": True}
                if project_path is not None:
                    diagnostic_params["projectRoot"] = project_path
                report["restoreFailureDiagnostics"] = self.checkpoints.doctor_restore_diagnostics(diagnostic_params)
            except Exception:  # noqa: BLE001 - keep the main Doctor report available without raw exception details.
                report["restoreFailureDiagnostics"] = {"ok": False, "error": "Recovery failure diagnostics are unavailable."}
            return report
        except Exception as exc:  # noqa: BLE001 - doctor must not break first-run desktop startup.
            checks = [
                doctor_checks._doctor_check(
                    "desktop.runtime",
                    "Desktop runtime connection",
                    "ok",
                    "Desktop can reach the local VRCForge runtime.",
                    "The desktop UI needs the loopback runtime for chat, tools, approvals, checkpoints, and diagnostics.",
                    "Restart VRCForge or use Retry if this check ever disappears.",
                    {"endpoint": "http://127.0.0.1:8757"},
                ),
                doctor_checks._doctor_check(
                    "doctor.degraded",
                    "Doctor report",
                    "warning",
                    f"Doctor diagnostics failed: {exc}",
                    "Doctor should explain optional subsystem failures without blocking normal chat.",
                    "Open logs, copy the diagnostic summary, and continue in manual/read-only mode.",
                    {},
                ),
            ]
            return {
                "ok": False,
                "schema": "vrcforge.doctor.v1",
                "scope": "vrcforge.environment.v1",
                "projectContentInspected": False,
                "generatedAt": datetime.now(timezone.utc).isoformat(),
                "version": self.version,
                "summary": doctor_checks._doctor_summary(checks),
                "sections": doctor_checks._doctor_sections(checks),
                "selectedUnityEnvironment": {
                    "configured": bool(workspace_selection.DASHBOARD_STATE.selected_project_path if project_path is None else project_path),
                    "label": doctor_checks._redact_local_path(workspace_selection.DASHBOARD_STATE.selected_project_path if project_path is None else project_path),
                },
                "dataRoot": self.data_root_status(self.log_dir),
                "checks": checks,
            }

    async def repair_agentic_app_unity_mcp(self, request: UnityMcpRepairRequest) -> dict[str, Any]:
        await self.logs.emit_log_async(
            "info",
            "doctor",
            "Unity MCP bridge repair requested.",
            {
                "projectPath": request.project_path or workspace_selection.DASHBOARD_STATE.selected_project_path,
                "allowUnityRelaunch": request.allow_unity_relaunch,
            },
        )
        result = await asyncio.to_thread(self.repair_unity_mcp_bridge_sync, request)
        await self.logs.emit_log_async(
            "success" if result.get("ok") else "warn",
            "doctor",
            "Unity MCP bridge repair finished.",
            {
                "status": result.get("status"),
                "ok": result.get("ok"),
                "phaseCount": len(result.get("phases") or []),
            },
        )
        return result

    def _run_doctor_fix_sync(
        self,
        check_id: str,
        mode: str = "safe",
        *,
        project_path: str | None = None,
    ) -> dict[str, Any]:
        project_override = project_path.strip() if project_path is not None else None
        if check_id == "app.config":
            with self.config_lock:
                result = self.doctor_service().fix(check_id, mode)
                if result.get("status") == "repaired":
                    self.reload_config()
                return result
        if project_override is not None and check_id in {"session.storage", "unity.mcp.package", "unity.mcp.bridge", "unity.mcp.instance"}:
            return self.doctor_service().fix(
                check_id, mode, context_source=lambda: self.build_doctor_service_context(project_override),
            )
        return self.doctor_service().fix(check_id, mode)

    def doctor_report_for_agent_sync(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = dict(params or {})
        raw_project = params.get("projectPath") if "projectPath" in params else params.get("project_path")
        project_path = str(raw_project).strip() if isinstance(raw_project, str) else None
        report = self.read_agentic_app_doctor(projectPath=project_path or None)
        snapshot = report.pop("unityReadiness", None)
        if project_path and snapshot and (receipt := self.sidebar.observe({"projectPath": project_path, **snapshot})):
            report["unitySidebar"] = receipt
        return report

    def doctor_safe_fix_for_agent_sync(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = dict(params or {})
        check_id = str(params.get("checkId") or params.get("check_id") or "").strip()
        if not check_id:
            raise AgentGatewayError("checkId is required.", status_code=400)
        requested_mode = str(params.get("mode") or "safe").strip().lower()
        if requested_mode != "safe":
            raise AgentGatewayError("Only mode='safe' is allowed for Agent Doctor repairs.", status_code=400)
        raw_project = params.get("projectPath") if "projectPath" in params else params.get("project_path")
        project_path = str(raw_project).strip() if isinstance(raw_project, str) and raw_project.strip() else None
        try:
            result = self._run_doctor_fix_sync(check_id, "safe", project_path=project_path)
        except DoctorServiceError as exc:
            raise AgentGatewayError(runtime_error("request_rejected", message=str(exc.detail)[:400]), status_code=exc.status_code) from exc
        ok = bool(result.get("ok"))
        changed = bool(result.get("changed"))
        repair_status = str(result.get("status") or "")
        verified = ok and repair_status in {"healthy", "repaired"}
        receipt_status = (
            "done" if verified
            else "pending" if repair_status == "queued_for_approval"
            else "blocked" if repair_status == "needs_user_action"
            else "failed"
        )
        return {
            **result,
            "doctorStatus": repair_status,
            "status": receipt_status,
            "mutationStarted": changed,
            "mutationApplied": ok and changed,
            "committed": ok,
            "commitState": (
                "no_change" if ok and not changed
                else ("committed" if ok else ("not_started" if not changed else "unknown"))
            ),
            "verified": verified,
            "readbackVerified": verified,
            "readback": {
                "status": repair_status,
                "before": result.get("before"),
                "after": result.get("after"),
            },
        }

    def _unity_repair_status_summary(
        self,
        status: dict[str, Any],
        project_root: Path | None = None,
    ) -> dict[str, Any]:
        tools = status.get("tools") if isinstance(status.get("tools"), dict) else {}
        mcp_health = status.get("mcpHealth") if isinstance(status.get("mcpHealth"), dict) else {}
        _ = project_root
        selected_instance_matched = bool(status.get("selectedInstanceMatched"))
        return {
            "connected": bool(status.get("connected")),
            "mcpServerReachable": bool(status.get("mcpServerReachable")),
            "executionReady": bool(status.get("executionReady")),
            "blockerCode": str(status.get("blockerCode") or ""),
            "mcpServerVersion": str(mcp_health.get("version") or mcp_health.get("serverVersion") or ""),
            "unityMcpPackageVersion": str(status.get("unityMcpPackageVersion") or ""),
            "unityInstanceRegistered": bool(status.get("unityInstanceRegistered")),
            "selectedInstanceMatched": selected_instance_matched,
            "activeInstanceCount": int(status.get("activeInstanceCount") or 0),
            "coreVersion": str(status.get("coreVersion") or ""),
            "coreVersionMatched": bool(status.get("coreVersionMatched")),
            "vrcForgeToolsRegistered": bool(status.get("vrcForgeToolsRegistered")),
            "totalTools": int(tools.get("totalTools") or 0),
            "vrcForgeToolsCount": int(tools.get("vrcForgeToolsCount") or 0),
            "missingRequiredVrcForgeTools": status.get("missingRequiredVrcForgeTools") or [],
            "readiness": status.get("readiness") if isinstance(status.get("readiness"), dict) else self.unity_status.readiness(status),
            "toolsError": str(tools.get("error") or ""),
            "error": str(status.get("error") or ""),
        }

    def unity_repair_execution_ready(
        self,
        settings: Settings,
        summary: dict[str, Any],
        phases: list[dict[str, Any]],
        phase_id: str,
    ) -> bool:
        if not workspace_processes.unity_repair_tools_ready(summary):
            return False
        probe_ok, probe_detail = workspace_processes.verify_unity_mcp_execution_connection(settings, self.logs)
        phases.append(
            doctor_checks._repair_phase(
                phase_id,
                "ok" if probe_ok else "warning",
                "Unity MCP tool execution probe succeeded."
                if probe_ok
                else "Unity MCP tool list is available, but executing a VRCForge read-only tool failed.",
                probe_detail,
            )
        )
        return probe_ok

    def wait_for_unity_tools_ready(
        self,
        settings: Settings,
        project_root: Path,
        wait_seconds: int,
        *,
        poll_interval_seconds: float = 2.0,
    ) -> tuple[bool, dict[str, Any]]:
        deadline = time.monotonic() + max(1, wait_seconds)
        latest: dict[str, Any] = {}
        while time.monotonic() < deadline:
            status = self.unity_status.build_unity_status_snapshot(settings, project_root)
            latest = self._unity_repair_status_summary(status, project_root)
            if latest.get("blockerCode") == CORE_COMPILE_BLOCKER:
                return False, latest
            if workspace_processes.unity_repair_tools_ready(latest):
                return True, latest
            if poll_interval_seconds > 0:
                time.sleep(min(poll_interval_seconds, max(0.0, deadline - time.monotonic())))
        if not latest:
            latest = self._unity_repair_status_summary(
                self.unity_status.build_unity_status_snapshot(settings, project_root),
                project_root,
            )
        return False, latest

    def repair_unity_mcp_bridge_sync(self, request: UnityMcpRepairRequest) -> dict[str, Any]:
        generated_at = utc_now_iso()
        if not self.unity_repair_lock.acquire(blocking=False):
            return {
                "ok": False,
                "schema": "vrcforge.unity_mcp_repair.v1",
                "status": "busy",
                "generatedAt": generated_at,
                "projectPath": request.project_path,
                "phases": [
                    doctor_checks._repair_phase(
                        "repair_lock",
                        "warning",
                        "Another Unity MCP repair is already running. Wait for it to finish, then retry.",
                    )
                ],
                "before": {},
                "after": {},
            }
        try:
            return self._repair_unity_mcp_bridge_sync_unlocked(request, generated_at=generated_at)
        finally:
            self.unity_repair_lock.release()

    def _repair_unity_mcp_bridge_sync_unlocked(self, request: UnityMcpRepairRequest, *, generated_at: str) -> dict[str, Any]:
        phases: list[dict[str, Any]] = []
        try:
            project_root = workspace_processes.resolve_unity_mcp_repair_project(request.project_path)
            settings = self.load_settings(ConnectionRequest(settings_path=str(workspace_selection.DASHBOARD_STATE.settings_path)))
            status = self.unity_status.build_unity_status_snapshot(settings, project_root)
            summary = self._unity_repair_status_summary(status, project_root)
            if summary["blockerCode"] == CORE_COMPILE_BLOCKER:
                return {
                    "ok": False, "schema": "vrcforge.unity_mcp_repair.v1", "status": "needs_user_action",
                    "generatedAt": generated_at, "projectPath": str(project_root), "before": summary, "after": summary,
                    "phases": [doctor_checks._repair_phase("unity_compile", "warning", CORE_COMPILE_FAILURE_MESSAGE + " " + CORE_COMPILE_FAILURE_INSTRUCTION)],
                    **core_compile_failure_guidance(),
                }
            if not status["connected"] and status.get("unityMcpPackageVersion") == "":
                phases.append(
                    doctor_checks._repair_phase(
                        "core_missing",
                        "warning",
                        "The selected project needs the bundled VRCForge Core. Use the Core installer, then retry the connection.",
                    )
                )
                return {
                    "ok": False,
                    "schema": "vrcforge.unity_mcp_repair.v1",
                    "status": "failed",
                    "nextAction": {"tool": "vrcforge_install_unity_core", "arguments": {"projectPath": str(project_root)}},
                    "generatedAt": generated_at,
                    "projectPath": str(project_root),
                    "phases": phases,
                    "before": summary,
                    "after": summary,
                }

            if workspace_processes.unity_repair_tools_ready(summary):
                phases.append(doctor_checks._repair_phase("core_ready", "ok", "The project-scoped VRCForge MCP Core is reachable."))
                return {
                    "ok": True,
                    "schema": "vrcforge.unity_mcp_repair.v1",
                    "status": "healthy",
                    "generatedAt": generated_at,
                    "projectPath": str(project_root),
                    "phases": phases,
                    "before": summary,
                    "after": summary,
                }

            launch = workspace_processes.open_unity_project_sync({"projectPath": str(project_root)})
            changed = launch["status"] == "launched"
            phases.append(doctor_checks._repair_phase(
                "open_unity", "ok", "Started the matching Unity Editor." if changed else "The selected project is already open.",
            ))
            ready, after = self.wait_for_unity_tools_ready(settings, project_root, request.wait_seconds)
            compilation_failed = after.get("blockerCode") == CORE_COMPILE_BLOCKER
            detail = after.get("error") or (after.get("readiness") or {}).get("blockerCode")
            phases.append(
                doctor_checks._repair_phase("unity_compile", "warning", CORE_COMPILE_FAILURE_MESSAGE + " " + CORE_COMPILE_FAILURE_INSTRUCTION)
                if compilation_failed else doctor_checks._repair_phase(
                    "core_ready", "ok" if ready else "warning",
                    "The selected project's Core is ready." if ready else "The selected project's Core is not ready yet.", detail,
                )
            )
            result = {
                "ok": ready,
                "schema": "vrcforge.unity_mcp_repair.v1",
                "status": "repaired" if ready else "needs_user_action" if compilation_failed else "failed",
                "changed": changed,
                "generatedAt": generated_at,
                "projectPath": str(project_root),
                "phases": phases,
                "before": summary,
                "after": after,
            }
            if compilation_failed:
                result.update(core_compile_failure_guidance())
            return result
        except Exception as exc:  # noqa: BLE001 - Doctor repair should report actionable failure instead of crashing the UI.
            phases.append(doctor_checks._repair_phase("repair", "error", str(exc)))
            return {
                "ok": False,
                "schema": "vrcforge.unity_mcp_repair.v1",
                "status": "failed",
                "generatedAt": generated_at,
                "projectPath": request.project_path,
                "phases": phases,
                "before": {},
                "after": {},
            }

    def build_support_bundle(self, request: SupportBundleRequest) -> dict[str, Any]:
        self.archive.directory.mkdir(parents=True, exist_ok=True)
        generated_at = datetime.now(timezone.utc)
        bundle_path = self.archive.directory / f"vrcforge-support-{generated_at.strftime('%Y%m%d-%H%M%S-%f')}-{secrets.token_hex(3)}.zip"
        log_limit = max(1, min(int(request.log_limit), 500))
        metadata = {
            "schema": "vrcforge.support-bundle.v1",
            "generatedAt": generated_at.isoformat(),
            "version": self.version,
            "portableMode": runtime_paths.PORTABLE_MODE,
            "logLevel": self.logs.manager.log_level,
            "debugLogging": self.settings.debug_logging_enabled(),
            "includeFullPathsRequested": bool(request.include_full_paths),
            "includeFullPaths": False,
            "privacy": {
                "redactsSecrets": True,
                "includesScreenshots": False,
                "includesPaidAssetContents": False,
                "includesFullPaths": False,
                "redactsBeforeDisk": False,
                "redactsOnExport": True,
                "includesIdentityMapping": False,
            },
        }
        try:
            bootstrap = self.build_bootstrap(refresh_projects=False)
        except Exception as exc:  # noqa: BLE001
            bootstrap = {"ok": False, "error": runtime_error_from_exception("support_bundle_section_failed", exc)}
        try:
            doctor = self.read_agentic_app_doctor()
        except Exception as exc:  # noqa: BLE001
            doctor = {"ok": False, "error": runtime_error_from_exception("support_bundle_section_failed", exc)}
        try:
            checkpoints = self.checkpoints.list_checkpoints({"limit": 50})
        except Exception as exc:  # noqa: BLE001
            checkpoints = {"ok": False, "error": runtime_error_from_exception("support_bundle_section_failed", exc)}
        diagnostics = self.settings.diagnostics_state()
        diagnostics.pop("identities", None)
        safety_posture = diagnostics.get("safetyPosture") or self.settings.safety_posture_state()
        members = {
            "metadata.json": metadata,
            "bootstrap.json": bootstrap,
            "doctor.json": doctor,
            "diagnostics.json": diagnostics,
            "safety-posture.json": safety_posture,
            "diagnostic-log.txt": self.logs.manager.tail_lines(log_limit),
            "agent-audit.json": self.recent_audit_logs(limit=log_limit),
            "sub-agent-events.json": self.subagents.recent_events(limit=log_limit),
            "sub-agent-tasks.json": self.subagents.list_tasks(include_events=False, limit=log_limit),
            "checkpoints.json": checkpoints,
        }
        self.archive.write_archive(bundle_path, members, request.include_full_paths)
        self.logs.emit_log(
            "success",
            "diagnostics",
            "Support bundle exported.",
            {"bundlePath": str(bundle_path), "debugLogging": self.settings.debug_logging_enabled(), "logLimit": log_limit},
        )
        return {
            "ok": True,
            "schema": "vrcforge.support-bundle.v1",
            "bundlePath": str(bundle_path),
            "bundleUrl": self.artifact_url(str(bundle_path)),
            "bytes": bundle_path.stat().st_size,
            "debugLogging": self.settings.debug_logging_enabled(),
            "redacted": True,
        }


@dataclass
class ValidationDiagnostics:
    """Collect Unity scans, workspace health and package diagnostics for Build & Test."""

    load_settings: Callable[[ConnectionRequest], Settings]
    dependency_preflight: Callable[[Path], dict[str, Any]]
    package_detection: PackageDetectionService
    package_install: PackageInstallWorkflowService
    unity_status: UnityStatusService
    workspace: WorkspaceSnapshots
    wardrobe: WardrobeArtifactReadService
    shaders: ShaderVisionProtectionService

    def validation_dependency_status_sync(self, params: dict[str, Any]) -> dict[str, Any]:
        params = params or {}
        project_value = str(params.get("projectPath") or params.get("project_path") or workspace_selection.DASHBOARD_STATE.selected_project_path or "").strip()
        project_path = unity_validation._validation_resolve_project_path(project_value)
        checks = self.dependency_preflight(project_path)["checks"] if project_path else {}
        return {
            "ok": True,
            "projectConfigured": bool(project_value),
            "projectReadable": project_path is not None,
            "packages": {
                "vrchat_sdk": checks.get("vrchatSdk", {}),
                "worlds_sdk": checks.get("worlds", {}),
                "modular_avatar": self.package_detection.detect(project_path, list(unity_inspection.ADDON_FRAMEWORKS["modular_avatar"]["packageIds"])),
                "vrcfury": self.package_detection.detect(project_path, list(unity_inspection.ADDON_FRAMEWORKS["vrcfury"]["packageIds"])),
            },
        }


    def validation_environment_status_sync(self, params: dict[str, Any]) -> dict[str, Any]:
        params = params or {}
        project_value = str(
            params.get("projectPath")
            or params.get("project_path")
            or workspace_selection.DASHBOARD_STATE.selected_project_path
            or ""
        ).strip()
        settings = self.load_settings(build_agent_connection_request({**params, "projectPath": project_value}))
        project_root = Path(project_value) if project_value else None
        unity_status = self.unity_status.build_unity_status_snapshot(settings, project_root)
        components = self.workspace.build_health_components(
            settings,
            selected_project_path=project_value,
            unity_status_override=unity_status,
        )
        selected = {
            key: components.get(key)
            for key in (
                "unityPluginInstalled",
                "mcpPackageConfigured",
                "unityMcpBridgeReachable",
                "unityMcpInstance",
                "vrcForgeUnityTools",
            )
        }
        return {
            "ok": not any(
                isinstance(component, dict) and component.get("status") == "error"
                for component in selected.values()
            ),
            "version": self.workspace.version,
            "components": selected,
            "unityStatus": unity_status,
        }


    def _collect_validation_sources(self, base_params, selected):
        avatar_path = base_params["avatarPath"]
        collectors: dict[str, Callable[[], dict[str, Any]]] = {
            "compile": lambda: unity_job_status.read_agent_compile_errors(base_params),
            "sdk_panel_alerts": lambda: unity_build.read_vrchat_sdk_builder_alerts_sync(base_params) if avatar_path else {
                "ok": True, "available": False, "reasonCode": "avatar_path_required", "alerts": [],
            },
            "parameters": lambda: unity_animation.scan_avatar_parameters_gateway_sync(base_params),
            "menu": lambda: self.wardrobe.scan_avatar_controls(base_params),
            "fx": lambda: unity_inspection.scan_fx_animator_sync(base_params),
            "animation_bindings": lambda: unity_inspection.scan_animation_bindings_sync(base_params),
            "materials": lambda: self.shaders.scan_shader_materials(ShaderMaterialScanRequest(**base_params)),
            "wardrobe": lambda: self.wardrobe.scan_wardrobe(base_params),
            "performance_pc": lambda: unity_backup.scan_avatar_performance_sync({**base_params, "isMobile": False}),
            "dependencies": lambda: self.validation_dependency_status_sync(base_params),
            "worlds_sdk": lambda: self.validation_dependency_status_sync(base_params),
            "environment": lambda: self.validation_environment_status_sync(base_params),
            "package_manager": lambda: self.package_install.package_manager_status(base_params),
            "avatar_items": lambda: self.wardrobe.scan_avatar_items(base_params),
            "generated_residue": lambda: unity_validation.scan_generated_asset_residue_sync(base_params),
            "performance_quest": lambda: unity_backup.scan_avatar_performance_sync({**base_params, "isMobile": True}),
        }
        return {name: unity_validation._run_validation_source(name, runner)
                for name, runner in collectors.items() if name in selected}

    def build_validation_report_sync(self, params: dict[str, Any]) -> dict[str, Any]:
        params = params or {}
        avatar_path = str(params.get("avatar_path") or params.get("avatarPath") or "").strip()
        project_path = str(params.get("project_path") or params.get("projectPath") or workspace_selection.DASHBOARD_STATE.selected_project_path or "").strip()
        include_quest = bool(params.get("include_quest", params.get("includeQuest", True)))
        include_sources = bool(params.get("include_sources", params.get("includeSources", False)))
        include_readiness = bool(params.get("include_readiness", params.get("includeReadiness", True)))
        gate_build = bool(params.get("gate_build", params.get("gateBuild", True)))
        max_errors = int(params.get("max_errors") or params.get("maxErrors") or 50)
        raw_sources = params.get("sources")
        requested_sources = (
            frozenset(str(item).strip() for item in raw_sources if str(item).strip())
            if isinstance(raw_sources, (list, tuple, set, frozenset))
            else None
        ) or None
        base_params = {
            "avatarPath": avatar_path,
            "projectPath": project_path,
            "maxErrors": max(1, min(max_errors, 200)),
            "includeConsoleFallback": True,
        }
        project_type = unity_validation.validation_project_type(project_path)
        project_type = "avatar" if project_type == "avatar_world" else project_type
        sources = unity_validation.read_validation_sources(
            self._collect_validation_sources, base_params, include_readiness, include_quest,
            requested_sources=requested_sources,
            project_type=project_type,
        )
        findings: list[dict[str, Any]] = []
        if "compile" in sources:
            unity_validation._compile_validation(findings, sources["compile"])
        if project_type in {"avatar", "avatar_world"} and avatar_path:
            unity_validation._validation_add_finding(findings, "Selected avatar", "Info", "Avatar path selected", "Validation ran against the selected avatar path.", "selected_avatar", {"avatarPath": avatar_path})
        elif project_type in {"avatar", "avatar_world", "unknown"}:
            unity_validation._validation_add_finding(findings, "Selected avatar", "Warning", "No avatar path selected", "Validation could not confirm a selected avatar path. Some scanners may fall back to the current Unity selection or all avatars.", "selected_avatar")
        for key, fn in (
            ("dependencies", unity_validation._dependency_validation),
            ("worlds_sdk", lambda findings, result: unity_validation._world_sdk_validation(findings, result)),
            ("environment", unity_validation._environment_validation),
            ("package_manager", unity_validation._package_manager_validation),
            ("avatar_items", unity_validation._hierarchy_validation),
            ("generated_residue", unity_validation._generated_residue_validation),
            ("parameters", unity_validation._parameters_validation),
            ("menu", unity_validation._menu_validation),
            ("fx", unity_validation._fx_validation),
            ("animation_bindings", unity_validation._binding_validation),
            ("materials", unity_validation._material_validation),
            ("wardrobe", unity_validation._wardrobe_validation),
        ):
            if key in sources:
                fn(findings, sources[key])
        if include_readiness and requested_sources is None and project_type not in {"world", "unity"}:
            unity_validation._coverage_gap_validation(findings)
        if "performance_pc" in sources:
            unity_validation._performance_validation(findings, sources["performance_pc"], "Performance PC", "performance_pc")
        if include_quest and project_type not in {"world", "unity"} and "performance_quest" in sources:
            unity_validation._performance_validation(findings, sources["performance_quest"], "Performance Quest", "performance_quest")

        source_summaries = {
            name: (
                {"ok": bool(result.get("ok")), "error": result.get("error")}
                if not result.get("ok")
                else {"ok": True, "summary": unity_validation._validation_source_summary(result.get("payload"))}
            )
            for name, result in sources.items()
        }
        if include_sources:
            for name, result in sources.items():
                if result.get("ok") and isinstance(result.get("payload"), dict):
                    source_summaries[name]["payload"] = (
                        validation_report_summary.material_source_payload(result["payload"], redact_detail=redaction.redact_sensitive)
                        if name == "materials" else redaction.redact_sensitive(result["payload"])
                    )

        dependency_payload = (
            sources.get("dependencies", {}).get("payload", {})
            if isinstance(sources.get("dependencies"), dict)
            else {}
        )
        dependency_packages = (
            dependency_payload.get("packages", {})
            if isinstance(dependency_payload, dict)
            else {}
        )
        vrchat_sdk = (
            dependency_packages.get("vrchat_sdk", {})
            if isinstance(dependency_packages, dict)
            else {}
        )
        if project_type in {"world", "unity"}:
            sdk_alert_coverage, sdk_findings = (
                {"status": "not_applicable", "available": False, "exact": False, "sdkVersion": "",
                 "reasonCode": "not_applicable_to_project_type", "authoritativeForSdkPanelAlerts": False,
                 "readFrom": None, "returnedAlertCount": None, "countsByCategory": None},
                [],
            )
        else:
            sdk_alert_coverage, sdk_findings = sdk_panel_alert_report(
                sources["sdk_panel_alerts"].get("payload") if "sdk_panel_alerts" in sources else None,
                sdk_version=str(vrchat_sdk.get("version") or "") if isinstance(vrchat_sdk, dict) else "",
            )
        for finding in sdk_findings:
            unity_validation._validation_add_finding(
                findings, "VRChat SDK", finding["severity"], finding["title"],
                finding["message"], "sdk_panel_alerts", finding["detail"],
            )
        counts = validation_report_summary._validation_severity_counts(findings)
        gate = validation_report_summary._validation_gate(findings, enabled=gate_build)
        if project_type not in {"world", "unity"}:
            gate = apply_sdk_panel_coverage(gate, sdk_alert_coverage)
        gate.setdefault("checksStatus", gate.get("status", "unknown"))
        gate["authoritativeForSdkPanelAlerts"] = sdk_alert_coverage["authoritativeForSdkPanelAlerts"]

        return {
            "ok": counts["Error"] == 0,
            "toolExecutionStatus": "completed",
            "schema": "vrcforge.validation.v1",
            "readOnly": True,
            "autoFix": False,
            "generatedAt": unity_validation._validation_now(),
            "avatarPath": avatar_path,
            "projectType": project_type,
            "projectPathConfigured": bool(project_path),
            "sdkControlPanelAlertCoverage": sdk_alert_coverage,
            "authoritativeForSdkPanelAlerts": sdk_alert_coverage["authoritativeForSdkPanelAlerts"],
            "summary": {
                "findingCount": len(findings),
                "severityCounts": counts,
                "gateStatus": gate["status"],
                "checksStatus": gate["checksStatus"],
                "sourceCount": len(sources),
                "failedSourceCount": sum(1 for result in sources.values() if not result.get("ok")),
            },
            "sections": validation_report_summary._validation_section_summaries(findings),
            "findings": findings,
            "sources": source_summaries,
            "gate": gate,
            "severitySystem": {
                "Error": "Blocks Build & Test when the validation gate is enabled.",
                "Warning": "Likely issue that should be reviewed before Build & Test.",
                "Suggestion": "Optional optimization or cleanup.",
                "Info": "Context only.",
                "Ignored": "User-dismissed item.",
            },
            "rules": {
                "validationIsReadOnly": True,
                "validationNeverFixes": True,
                "fixesRequirePlanPreviewApprovalCheckpointApplyValidateRestore": True,
            },
        }


    def build_test_readiness_sync(self, params: dict[str, Any]) -> dict[str, Any]:
        if params and params.get("scenePath"):
            return unity_build.world_readiness_sync(params)
        params = params or {}
        avatar_path = str(params.get("avatar_path") or params.get("avatarPath") or "").strip()
        project_path = str(params.get("project_path") or params.get("projectPath") or workspace_selection.DASHBOARD_STATE.selected_project_path or "").strip()
        include_quest = bool(params.get("include_quest", params.get("includeQuest", True)))
        max_errors = int(params.get("max_errors") or params.get("maxErrors") or 50)
        validation = self.build_validation_report_sync(
            {
                "avatarPath": avatar_path,
                "projectPath": project_path,
                "includeQuest": include_quest,
                "includeSources": False,
                "includeReadiness": True,
                "gateBuild": True,
                "maxErrors": max_errors,
            }
        )
        try:
            package_diagnostics = self.package_install.diagnose_install(
                {
                    "projectPath": project_path,
                    "maxCompileErrors": max_errors,
                }
            )
        except Exception as exc:  # noqa: BLE001 - readiness must stay diagnostic-only.
            package_diagnostics = {
                "ok": False,
                "schema": "vrcforge.package_install_diagnostics.v1",
                "error": str(exc),
                "symptoms": [],
                "suggestedFixPlans": [],
            }

        counts = validation.get("summary", {}).get("severityCounts", {}) if isinstance(validation.get("summary"), dict) else {}
        gate = validation.get("gate") if isinstance(validation.get("gate"), dict) else {}
        sdk_alert_coverage = validation.get("sdkControlPanelAlertCoverage")
        sdk_alerts_authoritative = bool(validation.get("authoritativeForSdkPanelAlerts"))
        if gate.get("status") == "blocked":
            status = "blocked"
        elif not sdk_alerts_authoritative or counts.get("Warning", 0) or counts.get("Suggestion", 0):
            status = "review"
        else:
            status = "ready"

        checks = [
            {
                "id": "unity_compile",
                "label": "Unity compile",
                "section": unity_validation._readiness_section_status(validation, "Unity compile"),
            },
            {
                "id": "vrchat_sdk",
                "label": "VRChat SDK",
                "section": unity_validation._readiness_section_status(validation, "VRChat SDK"),
            },
            {
                "id": "selected_avatar",
                "label": "Selected avatar",
                "section": unity_validation._readiness_section_status(validation, "Selected avatar"),
            },
            {
                "id": "mcp_bridge",
                "label": "MCP bridge",
                "section": unity_validation._readiness_section_status(validation, "MCP bridge"),
            },
            {
                "id": "package_manager",
                "label": "Package manager",
                "section": unity_validation._readiness_section_status(validation, "Package manager"),
            },
        ]
        return {
            "ok": status != "blocked",
            "toolExecutionStatus": "completed",
            "schema": "vrcforge.build_test_readiness.v1",
            "readOnly": True,
            "autoBuild": False,
            "autoPublish": False,
            "generatedAt": unity_validation._validation_now(),
            "status": status,
            "avatarPath": avatar_path,
            "projectPathConfigured": bool(project_path),
            "sdkControlPanelAlertCoverage": sdk_alert_coverage,
            "authoritativeForSdkPanelAlerts": sdk_alerts_authoritative,
            "gate": gate,
            "checks": checks,
            "validationSummary": validation.get("summary"),
            "validationSections": validation.get("sections"),
            "packageDiagnostics": redaction.redact_sensitive(package_diagnostics),
            "suggestedFixPlans": unity_validation._build_test_fix_suggestions(validation, package_diagnostics),
            "rules": {
                "readOnly": True,
                "noAutomaticPublish": True,
                "noHiddenAccountUploadAutomation": True,
                "noUnattendedVrchatSdkPublish": True,
                "fixesRequirePreviewApprovalCheckpointApplyValidateRestore": True,
            },
        }
