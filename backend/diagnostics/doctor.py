"""Doctor check projections and read-only rules."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import vrcforge_runtime_paths as runtime_paths
from backend.common.values import ensure_dict
from doctor_service import sanitize_doctor_text, sanitize_doctor_value
from runtime_settings_safety import load_runtime_settings_safely, runtime_settings_diagnostic
from vrchat_blendshape_agent import load_settings

def _status_from_counts(error_count: int = 0, warning_count: int = 0, unknown_count: int = 0) -> str:
    if error_count > 0:
        return "error"
    if warning_count > 0:
        return "warning"
    if unknown_count > 0:
        return "unknown"
    return "ok"


def _doctor_section_for_id(check_id: str) -> str:
    if check_id.startswith("desktop.") or check_id.startswith("backend.") or check_id.startswith("doctor.") or check_id.startswith("app."):
        return "Runtime"
    if check_id.startswith("unity."):
        return "Unity environment"
    if check_id.startswith("package."):
        return "SDK / dependencies"
    if check_id.startswith("provider."):
        return "Providers"
    if check_id.startswith("agent.") or check_id.startswith("external."):
        return "External agents"
    if check_id.startswith("skills."):
        return "Skills"
    if check_id.startswith("checkpoint."):
        return "Rollback"
    if check_id.startswith("session."):
        return "Session storage"
    if check_id.startswith("security."):
        return "Security"
    return "Doctor"


def _doctor_section_id(check_id: str) -> str:
    section = _doctor_section_for_id(check_id)
    return {
        "Runtime": "runtime",
        "Unity environment": "unity",
        "SDK / dependencies": "packages",
        "Providers": "providers",
        "External agents": "external",
        "Skills": "skills",
        "Rollback": "rollback",
        "Session storage": "sessions",
        "Security": "security",
    }.get(section, "doctor")


def _doctor_fix_command_for_id(check_id: str) -> str:
    commands = {
        "unity.project_root": "Open Project Picker and select the Unity project root used by the bridge.",
        "unity.plugin": "Run Unity plugin install/repair for the selected project.",
        "unity.mcp.package": "Repair the VRCForge Unity plugin; MCP Core is bundled and needs no separate package.",
        "unity.mcp.bridge": "Use Repair bridge to start the local MCP server and reconnect Unity, then Retry.",
        "unity.mcp.instance": "Use Repair bridge to wait for or relaunch the selected Unity project, then Retry.",
        "unity.tools": "Wait for Unity compile, then repair/reinstall the VRCForge plugin if tools remain missing.",
        "package.vrchat_sdk": "Install the VRChat Avatar SDK through VCC, ALCOM, or vrc-get.",
        "package.modular_avatar": "Install Modular Avatar if this avatar or outfit workflow requires it.",
        "package.vrcfury": "Install VRCFury only if this avatar uses VRCFury components.",
        "package.manager": "Install vrc-get or use VCC/ALCOM UI for package changes.",
        "provider.configured": "Open Settings > Providers and choose BYOK, Ollama, or manual/read-only mode.",
        "provider.test": "Open Settings > Providers and run an explicit provider test.",
        "provider.local_ollama": "Start Ollama and run the provider test when using local/offline mode.",
        "agent.gateway": "Open Settings > Agent Connectors before enabling or revoking external access.",
        "skills.registry": "Open Skill Manager, inspect broken skills, and disable or remove unsafe packages.",
        "checkpoint.backend": "Open logs and repair checkpoint storage before approving writes.",
        "external.security_contract": "Keep external agents on write-request tools; approve writes only inside VRCForge.",
    }
    return commands.get(check_id, "")


def _looks_like_local_path(value: str) -> bool:
    stripped = value.strip()
    if not stripped or stripped.startswith(("http://", "https://")):
        return False
    if stripped.startswith(("/api/", "/mcp", "/artifacts/")):
        return False
    return bool(re.match(r"^[A-Za-z]:[\\/]", stripped) or stripped.startswith("\\\\") or stripped.startswith("/"))


def _redact_local_path(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        name = Path(text).name
    except (OSError, ValueError):
        name = ""
    return f".../{name}" if name else "<redacted path>"


def _redact_doctor_url(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parsed = urlsplit(text)
        if parsed.scheme.lower() in {"http", "https", "ws", "wss"} and parsed.hostname:
            host = parsed.hostname
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            port = f":{parsed.port}" if parsed.port is not None else ""
            return f"{parsed.scheme.lower()}://{host}{port}"
    except (TypeError, ValueError):
        pass
    if "://" in text or "@" in text:
        return "<redacted url>"
    return text.split("?", 1)[0].split("#", 1)[0]


def _redact_doctor_detail(value: Any, key_hint: str = "") -> Any:
    key = key_hint.lower()
    if isinstance(value, dict):
        redacted: dict[str, Any] = {}
        for item_key, item_value in value.items():
            lower_key = str(item_key).lower()
            if "url" in lower_key:
                redacted[str(item_key)] = _redact_doctor_url(item_value)
            elif any(marker in lower_key for marker in ("path", "directory", "folder", "root")):
                redacted[str(item_key)] = _redact_local_path(item_value)
            else:
                redacted[str(item_key)] = _redact_doctor_detail(item_value, lower_key)
        return redacted
    if isinstance(value, list):
        return [_redact_doctor_detail(item, key_hint) for item in value]
    if isinstance(value, str):
        if "url" in key or re.match(r"^(?:https?|wss?)://", value.strip(), flags=re.IGNORECASE):
            return _redact_doctor_url(value)
        if _looks_like_local_path(value) or any(marker in key for marker in ("path", "directory", "folder", "root")):
            return _redact_local_path(value)
    return value


def _doctor_check(
    check_id: str,
    title: str,
    status: str,
    message: str,
    why_it_matters: str,
    how_to_fix: str,
    detail: Any = None,
    actions: list[str] | None = None,
    fixable: bool = False,
    fix_modes: list[str] | None = None,
) -> dict[str, Any]:
    if status not in {"ok", "warning", "error", "unknown"}:
        status = "unknown"
    safe_title = sanitize_doctor_text(title)
    safe_message = sanitize_doctor_text(message)
    safe_why = sanitize_doctor_text(why_it_matters)
    safe_how = sanitize_doctor_text(how_to_fix)
    return {
        "id": check_id,
        "section": _doctor_section_for_id(check_id),
        "sectionId": _doctor_section_id(check_id),
        "title": safe_title,
        "status": status,
        "message": safe_message,
        "whatFailed": "" if status == "ok" else safe_message,
        "whyItMatters": safe_why,
        "howToFix": safe_how,
        "fixCommand": _doctor_fix_command_for_id(check_id),
        "fixable": fixable,
        "fixModes": fix_modes or (["safe"] if fixable else []),
        "actions": actions or ["retry", "open_logs", "copy_diagnostic_summary"],
        "detail": sanitize_doctor_value(_redact_doctor_detail(detail)),
    }


def _doctor_check_from_component(
    check_id: str,
    title: str,
    component: dict[str, Any] | None,
    why_it_matters: str,
    how_to_fix: str,
    missing_status: str = "unknown",
    actions: list[str] | None = None,
    fixable: bool = False,
) -> dict[str, Any]:
    component = component if isinstance(component, dict) else {}
    status = str(component.get("status") or missing_status)
    message = str(component.get("message") or "Check did not report a result.")
    return _doctor_check(
        check_id,
        title,
        status,
        message,
        why_it_matters,
        how_to_fix,
        component.get("detail"),
        actions=actions,
        fixable=fixable,
    )


def _doctor_summary(checks: list[dict[str, Any]]) -> dict[str, int]:
    return {
        "okCount": sum(1 for check in checks if check.get("status") == "ok"),
        "warningCount": sum(1 for check in checks if check.get("status") == "warning"),
        "errorCount": sum(1 for check in checks if check.get("status") == "error"),
        "unknownCount": sum(1 for check in checks if check.get("status") == "unknown"),
    }


def agent_read_receipt(report: dict[str, Any]) -> dict[str, Any]:
    """Doctor's ok flag describes the environment, not success of the read."""
    checks = report.get("checks")
    if report.get("schema") != "vrcforge.doctor.v1" or not checks:
        return report
    degraded = next((check for check in checks if check["id"] == "doctor.degraded"), None)
    if degraded:
        return {"status": "failed", "error": degraded["message"], "summary": degraded["message"]}
    counts = report["summary"]
    return {"status": "ok", "summary": (
        f"Doctor results — errors {counts['errorCount']}, warnings {counts['warningCount']}, "
        f"unknown {counts['unknownCount']}, passed {counts['okCount']}."
    )}


def agent_report_evidence(report: dict[str, Any]) -> dict[str, Any]:
    """Show findings first. Pointers address the original, unsorted retained report."""
    evidence = {key: report[key] for key in (
        "generatedAt", "scope", "selectedUnityEnvironment", "projectContentInspected", "summary", "unitySidebar",
    ) if key in report}
    evidence["findings"] = [
        {"id": check["id"], "status": status, "title": check["title"], "message": check["message"],
         "fixable": check["fixable"], "jsonPointer": f"/checks/{index}"}
        for status in ("error", "warning", "unknown")
        for index, check in enumerate(report["checks"]) if check["status"] == status
    ]
    recovery = report.get("restoreFailureDiagnostics")
    if recovery and (recovery.get("recoveries") or recovery.get("error")):
        evidence["restoreFailureDiagnostics"] = {
            "jsonPointer": "/restoreFailureDiagnostics", "count": len(recovery.get("recoveries", [])),
            **({"error": recovery["error"]} if recovery.get("error") else {}),
        }
    return evidence


def _doctor_sections(checks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    sections: dict[str, list[dict[str, Any]]] = {}
    for check in checks:
        section = str(check.get("section") or "Doctor")
        sections.setdefault(section, []).append(check)
    order = ["Runtime", "Unity environment", "SDK / dependencies", "Providers", "External agents", "Skills", "Rollback", "Session storage", "Security", "Doctor"]
    names = [name for name in order if name in sections] + sorted(name for name in sections if name not in order)
    return [
        {
            "id": _doctor_section_id(str(sections[name][0].get("id") or "")),
            "name": name,
            "summary": _doctor_summary(sections[name]),
            "checkIds": [str(check.get("id") or "") for check in sections[name]],
        }
        for name in names
    ]


def _selected_project_path_from_health(health: dict[str, Any], selected_project_path: str) -> str:
    projects = health.get("projects") if isinstance(health.get("projects"), dict) else {}
    state = health.get("state") if isinstance(health.get("state"), dict) else {}
    return str(
        projects.get("selectedProjectPath")
        or state.get("selectedProjectPath")
        or selected_project_path
        or ""
    ).strip()


def _doctor_component_detect(component_key: str) -> Callable[[dict[str, Any]], dict[str, Any]]:
    def detect(context: dict[str, Any]) -> dict[str, Any]:
        health = context.get("health") if isinstance(context.get("health"), dict) else {}
        components = health.get("components") if isinstance(health.get("components"), dict) else {}
        component = components.get(component_key) if isinstance(components.get(component_key), dict) else {}
        status = str(component.get("status") or "unknown")
        if status not in {"ok", "warning", "error", "unknown"}:
            status = "unknown"
        return {
            "status": status,
            "message": str(component.get("message") or "The component did not report a result."),
            "detail": component.get("detail") if isinstance(component.get("detail"), dict) else {},
        }

    return detect


def _skill_triage_state(skill: dict[str, Any]) -> tuple[str, str]:
    validation = skill.get("validation") if isinstance(skill.get("validation"), dict) else {}
    status = str(validation.get("status") or "ok")
    reasons = [str(item).lower() for item in validation.get("reasons") or [] if isinstance(item, str)]
    combined = " ".join(reasons)
    if any(marker in combined for marker in ("missing env", "missing binaries", "unsupported os", "unavailable", "dependencies")):
        return "missing_requirements", "requirements_missing"
    if any(marker in combined for marker in ("allowed tools", "disallowed", "entrypoint tool", "allowlist")):
        return "blocked_allowlist", "tool_policy_blocked"
    if status == "error" or skill.get("loadError"):
        return "broken", "manifest_or_integrity_error"
    if not skill.get("enabled", True):
        return "missing_requirements", "disabled"
    if not skill.get("available", True) or status == "warning":
        return "missing_requirements", "requirements_unavailable"
    return "eligible", "eligible"


def _skill_signature_failed(entry: dict[str, Any]) -> bool:
    candidates = [
        entry.get("signatureStatus"),
        entry.get("signature_status"),
        ensure_dict(entry.get("signature")).get("status"),
        ensure_dict(entry.get("governance")).get("signatureStatus"),
    ]
    return any(str(value or "").strip().lower() in {"invalid", "failed", "tampered", "mismatch"} for value in candidates)


def _detect_runtime_settings_doctor(_context: dict[str, Any]) -> dict[str, Any]:
    # Refresh the path-bound diagnostic from disk on every Doctor run. The
    # loader is read-only and falls back in memory, so external corruption is
    # visible without making Doctor itself unavailable.
    load_runtime_settings_safely(runtime_paths.RUNTIME_SETTINGS_PATH, loader=load_settings)
    diagnostic = runtime_settings_diagnostic(runtime_paths.RUNTIME_SETTINGS_PATH)
    return {
        "status": diagnostic.get("status", "unknown"),
        "message": diagnostic.get("message", "Runtime settings status is unavailable."),
        "detail": {"code": diagnostic.get("code"), "fallbackActive": diagnostic.get("fallbackActive")},
    }


def _detect_security_developer_options(context: dict[str, Any]) -> dict[str, Any]:
    enabled = bool(ensure_dict(context.get("security_meta")).get("developerOptionsEnabled"))
    return {
        "status": "warning" if enabled else "ok",
        "message": "Developer Options are enabled." if enabled else "Developer Options are disabled.",
        "detail": {"enabled": enabled, "readOnly": True},
    }


def _detect_security_token_age(context: dict[str, Any]) -> dict[str, Any]:
    security_meta = ensure_dict(context.get("security_meta"))
    reference_at = str(security_meta.get("tokenRotatedAt") or security_meta.get("tokenCreatedAt") or "").strip()
    if not reference_at:
        return {"status": "unknown", "message": "Gateway token age is unknown for this legacy configuration.", "detail": {"ageKnown": False, "readOnly": True}}
    try:
        reference = datetime.fromisoformat(reference_at.replace("Z", "+00:00"))
        age_days = max(0, (datetime.now(timezone.utc) - reference.astimezone(timezone.utc)).days)
    except (ValueError, TypeError):
        return {"status": "unknown", "message": "Gateway token age metadata is invalid.", "detail": {"ageKnown": False, "readOnly": True}}
    return {
        "status": "warning" if age_days > 90 else "ok",
        "message": "Gateway token rotation is overdue." if age_days > 90 else "Gateway token age is within policy.",
        "detail": {"ageKnown": True, "ageDays": age_days, "readOnly": True},
    }


def _detect_security_trusted_signers(context: dict[str, Any]) -> dict[str, Any]:
    meta = ensure_dict(context.get("security_meta"))
    registry_readable = meta.get("skillRegistryReadable") is True
    signer_count = int(meta.get("trustedSignerCount") or 0)
    installed_count = int(meta.get("installedSkillPackageCount") or 0)
    if not registry_readable:
        return {
            "status": "error",
            "message": "Skill signer trust posture could not be established because the package registry is unreadable.",
            "detail": {"registryReadable": False, "readOnly": True},
        }
    warn = installed_count > 0 and signer_count == 0
    return {
        "status": "warning" if warn else "ok",
        "message": "Installed Skill packages have no trusted signer policy." if warn else "Skill signer trust posture is bounded.",
        "detail": {"trustedSignerCount": signer_count, "installedPackageCount": installed_count, "readOnly": True},
    }


def _repair_phase(phase_id: str, status: str, message: str, detail: Any = None) -> dict[str, Any]:
    if status not in {"ok", "warning", "error", "skipped"}:
        status = "warning"
    return {
        "id": phase_id,
        "status": status,
        "message": message,
        "detail": _redact_doctor_detail(detail),
    }
