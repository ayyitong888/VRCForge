"""Unity validation scanners, findings and build-readiness projections."""
from __future__ import annotations

import json
import re
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from backend.common import redaction
from backend.unity import inspection as unity_inspection, validation_report_summary
from backend.workspace import selection as workspace_selection
from unity_dependency_preflight import validation_project_type
from outfit_import_planner import build_post_import_outfit_validation, detect_magenta_materials


BASE_VALIDATION_SOURCES = frozenset({
    "compile", "sdk_panel_alerts", "parameters", "menu", "fx",
    "animation_bindings", "materials", "wardrobe", "performance_pc",
})
READINESS_VALIDATION_SOURCES = frozenset({
    "dependencies", "environment", "package_manager", "avatar_items", "generated_residue",
})
AVATAR_VALIDATION_SOURCES = frozenset({
    "sdk_panel_alerts", "parameters", "menu", "fx", "wardrobe",
    "performance_pc", "performance_quest", "avatar_items", "dependencies",
})


_BATCH_SOURCES: ContextVar[dict | None] = ContextVar("validation_batch_sources", default=None)


@contextmanager
def bind_validation_batch(samples):
    token = _BATCH_SOURCES.set(samples)
    try:
        yield
    finally:
        _BATCH_SOURCES.reset(token)


def read_validation_sources(collect, params, include_readiness, include_quest, requested_sources=None, project_type="unknown"):
    """Share observations only. Each consumer projects its own findings and build gate."""
    if requested_sources is None:
        needed = set(BASE_VALIDATION_SOURCES)
        if include_readiness:
            needed.update(READINESS_VALIDATION_SOURCES)
        if include_quest:
            needed.add("performance_quest")
        if project_type in {"world", "unity"}:
            # Without explicit clips this scan resolves an Avatar descriptor.
            needed.discard("animation_bindings")
        if project_type == "world":
            needed.add("worlds_sdk")
    else:
        needed = set(requested_sources)
    if project_type in {"world", "unity"}:
        needed.difference_update(AVATAR_VALIDATION_SOURCES)
    if project_type != "world":
        needed.discard("worlds_sdk")
    samples = _BATCH_SOURCES.get()
    if samples is None:
        return collect(params, needed)
    key = (params["projectPath"], params["avatarPath"], params["maxErrors"], project_type)
    pool = samples.setdefault(key, {})
    missing = needed - pool.keys()
    if missing:
        pool.update(collect(params, missing))
    return {name: pool[name] for name in pool if name in needed}


def scan_thry_avatar_performance_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    return unity_inspection.run_unity_artifact_scan_sync(
        params,
        "vrc_scan_thry_avatar_performance",
        "thry_avatar_performance",
        {},
        "Thry avatar performance scan",
    )


GENERATED_ASSET_RESIDUE_DIRS = (
    Path("Assets") / "VRCForge" / "Generated",
    Path("Assets") / "VRCForge" / "Imported",
    Path("Assets") / "VRCForge" / "RollbackSmoke",
    Path("Assets") / "VRCForge" / "Temp",
)


def _validation_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validation_add_finding(
    findings: list[dict[str, Any]],
    section: str,
    severity: str,
    title: str,
    message: str,
    source: str,
    detail: Any = None,
) -> None:
    validation_report_summary._validation_add_finding(
        findings, section, severity, title, message, source, detail,
        redact_detail=redaction.redact_sensitive,
    )


def _validation_source_summary(payload: Any) -> dict[str, Any]:
    return validation_report_summary._validation_source_summary(
        payload, redact_detail=redaction.redact_sensitive,
    )


def _run_validation_source(name: str, runner: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    try:
        payload = runner()
        if not isinstance(payload, dict):
            payload = {"ok": True, "value": payload}
        payload.setdefault("ok", True)
        if not payload.get("ok"):
            error = payload.get("error") or payload.get("message") or "Scanner returned ok=false."
            if isinstance(error, dict):
                error = error.get("message") or error.get("detail") or json.dumps(error, ensure_ascii=False)
            return {"ok": False, "error": str(error), "payload": payload, "source": name}
        return {"ok": bool(payload.get("ok")), "payload": payload}
    except HTTPException as exc:
        return {"ok": False, "error": str(exc.detail)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc), "source": name}


def _validation_add_source_failure(
    findings: list[dict[str, Any]],
    section: str,
    source: str,
    result: dict[str, Any],
    severity: str = "Warning",
) -> None:
    if result.get("ok"):
        return
    _validation_add_finding(
        findings,
        section,
        severity,
        f"{section} scan failed",
        str(result.get("error") or "Scanner returned ok=false."),
        source,
        result,
    )


def _compile_validation(findings: list[dict[str, Any]], result: dict[str, Any]) -> None:
    _validation_add_source_failure(findings, "Unity compile", "compile", result, severity="Error")
    if not result.get("ok"):
        return
    payload = result.get("payload") if isinstance(result.get("payload"), dict) else {}
    raw_result = payload.get("result") if isinstance(payload.get("result"), dict) else payload
    stdout = str(raw_result.get("stdout") or "")
    error_count = validation_report_summary._validation_max_number(raw_result, "errorCount")
    has_errors = "hasErrors: True" in stdout or error_count > 0
    if has_errors:
        _validation_add_finding(
            findings,
            "Unity compile",
            "Error",
            "Unity compile errors detected",
            f"Unity reports {int(error_count)} compile error(s).",
            "compile",
            _validation_source_summary(raw_result),
        )
    else:
        _validation_add_finding(findings, "Unity compile", "Info", "Unity compile clean", "No Unity compile errors were reported.", "compile")


def _parameters_validation(findings: list[dict[str, Any]], result: dict[str, Any]) -> None:
    _validation_add_source_failure(findings, "Expression parameters", "parameters", result)
    if not result.get("ok"):
        return
    payload = result.get("payload") or {}
    error_count = validation_report_summary._validation_max_number(payload, "errorCount")
    warning_count = validation_report_summary._validation_max_number(payload, "warningCount")
    suggestions = validation_report_summary._validation_list_count(payload, "suggestions", "optimizationSuggestions")
    used_bits = validation_report_summary._validation_max_number(payload, "usedBits", "syncedBits", "memoryCost", "parameterCost")
    if error_count:
        _validation_add_finding(findings, "Expression parameters", "Error", "Parameter errors detected", f"{int(error_count)} parameter error(s) were reported.", "parameters")
    if warning_count or used_bits > 256:
        message = f"{int(warning_count)} warning(s) were reported."
        if used_bits > 256:
            message = f"Parameter usage appears over budget ({used_bits:g} > 256)."
        _validation_add_finding(findings, "Expression parameters", "Warning", "Parameter budget or consistency warning", message, "parameters")
    if suggestions:
        _validation_add_finding(findings, "Expression parameters", "Suggestion", "Parameter optimization suggestions available", f"{suggestions} optimization suggestion(s) were reported.", "parameters")
    if not (error_count or warning_count or suggestions or used_bits > 256):
        _validation_add_finding(findings, "Expression parameters", "Info", "Parameter scan completed", "No parameter errors were reported by the scanner.", "parameters")


def _menu_validation(findings: list[dict[str, Any]], result: dict[str, Any]) -> None:
    _validation_add_source_failure(findings, "Expression menu", "menu", result)
    if not result.get("ok"):
        return
    payload = result.get("payload") or {}
    missing = validation_report_summary._validation_list_count(payload, "missingReferences", "missingParameterControls", "brokenControls")
    warnings = validation_report_summary._validation_list_count(payload, "warnings")
    if missing:
        _validation_add_finding(findings, "Expression menu", "Warning", "Expression menu missing references", f"{missing} missing or broken menu reference(s) were reported.", "menu")
    elif warnings:
        _validation_add_finding(findings, "Expression menu", "Warning", "Expression menu warnings", f"{warnings} warning(s) were reported.", "menu")
    else:
        _validation_add_finding(findings, "Expression menu", "Info", "Expression menu scan completed", "No menu reference warnings were reported.", "menu")


def _fx_validation(findings: list[dict[str, Any]], result: dict[str, Any]) -> None:
    _validation_add_source_failure(findings, "FX animator", "fx", result)
    if not result.get("ok"):
        return
    payload = result.get("payload") or {}
    mismatches = validation_report_summary._validation_list_count(payload, "parameterTypeMismatches", "typeMismatches", "mismatches")
    warnings = validation_report_summary._validation_list_count(payload, "warnings")
    if mismatches:
        _validation_add_finding(findings, "FX animator", "Warning", "FX parameter/type mismatch", f"{mismatches} FX parameter/type mismatch(es) were reported.", "fx")
    elif warnings:
        _validation_add_finding(findings, "FX animator", "Warning", "FX animator warnings", f"{warnings} warning(s) were reported.", "fx")
    else:
        _validation_add_finding(findings, "FX animator", "Info", "FX animator scan completed", "No FX parameter/type warnings were reported.", "fx")


def _binding_validation(findings: list[dict[str, Any]], result: dict[str, Any]) -> None:
    _validation_add_source_failure(findings, "Animation bindings", "animation_bindings", result)
    if not result.get("ok"):
        return
    payload = result.get("payload") or {}
    broken = validation_report_summary._validation_list_count(payload, "brokenBindings", "missingBindings", "missingObjectBindings", "unsupportedBindings")
    warnings = validation_report_summary._validation_list_count(payload, "warnings")
    summary = payload.get("summary") if isinstance(payload.get("summary"), dict) else {}
    warnings = max(warnings, int(summary.get("unsupportedWarningCount") or 0))
    if broken:
        _validation_add_finding(findings, "Animation bindings", "Warning", "Broken animation bindings", f"{broken} broken or unsupported animation binding(s) were reported.", "animation_bindings")
    elif warnings:
        _validation_add_finding(findings, "Animation bindings", "Warning", "Animation binding warnings", f"{warnings} warning(s) were reported.", "animation_bindings")
    else:
        _validation_add_finding(findings, "Animation bindings", "Info", "Animation binding scan completed", "No broken binding warnings were reported.", "animation_bindings")


def _material_validation(findings: list[dict[str, Any]], result: dict[str, Any]) -> None:
    _validation_add_source_failure(findings, "Materials / shaders", "materials", result)
    if not result.get("ok"):
        return
    payload = result.get("payload") or {}
    # Post-import magenta / broken-shader gate. A material whose shader reference is
    # missing or compiled to Unity's internal error shader renders magenta/pink in
    # the editor, which almost always means the outfit prefab was imported before its
    # shader/material support package. This is a blocking Error (not a soft warning)
    # so a visibly broken outfit cannot pass validation quietly.
    inventory = payload.get("inventory") if isinstance(payload.get("inventory"), dict) else payload
    magenta = detect_magenta_materials(inventory)
    if magenta:
        post_import = build_post_import_outfit_validation(inventory)
        affected = post_import.get("affectedRenderers") or []
        _validation_add_finding(
            findings,
            "Materials / shaders",
            "Error",
            "Magenta / missing-shader materials after import",
            (
                f"{len(magenta)} material(s) imported with a missing or error shader "
                "(they render magenta/pink in Unity). Import the shader and the outfit's "
                "material/texture support package before the clothing prefab, then re-import "
                "the prefab and re-run validation."
            ),
            "materials",
            {
                "magentaCount": post_import.get("magentaCount"),
                "magentaMaterials": post_import.get("magentaMaterials"),
                "affectedRenderers": affected,
                "remediation": post_import.get("remediation"),
                "postImportSchema": post_import.get("schema"),
            },
        )
        return
    unsupported = validation_report_summary._validation_max_number(payload, "unsupportedShaderCount", "unsupportedMaterialCount")
    missing = validation_report_summary._validation_list_count(payload, "missingMaterials", "missingShaders")
    if unsupported or missing:
        _validation_add_finding(
            findings,
            "Materials / shaders",
            "Warning",
            "Material/shader compatibility warnings",
            f"{int(unsupported)} unsupported shader/material item(s), {missing} missing reference(s).",
            "materials",
            _validation_source_summary(payload),
        )
    else:
        _validation_add_finding(findings, "Materials / shaders", "Info", "Material scan completed", "No material/shader compatibility warnings were reported.", "materials")


def _wardrobe_validation(findings: list[dict[str, Any]], result: dict[str, Any]) -> None:
    _validation_add_source_failure(findings, "Wardrobe", "wardrobe", result)
    if not result.get("ok"):
        return
    payload = result.get("payload") or {}
    inconsistencies = validation_report_summary._validation_list_count(payload, "inconsistencies", "errors", "warnings")
    candidate_count = validation_report_summary._validation_max_number(payload, "wardrobeCandidateCount")
    if inconsistencies:
        _validation_add_finding(findings, "Wardrobe", "Warning", "Wardrobe consistency warnings", f"{inconsistencies} wardrobe consistency warning(s) were reported.", "wardrobe")
    elif candidate_count:
        _validation_add_finding(findings, "Wardrobe", "Suggestion", "Wardrobe candidates need confirmation", f"{int(candidate_count)} loose or candidate wardrobe group(s) require user selection before writes.", "wardrobe")
    else:
        _validation_add_finding(findings, "Wardrobe", "Info", "Wardrobe scan completed", "No wardrobe consistency warnings were reported.", "wardrobe")


def _performance_validation(findings: list[dict[str, Any]], result: dict[str, Any], section: str, source: str) -> None:
    _validation_add_source_failure(findings, section, source, result)
    if not result.get("ok"):
        return
    payload = result.get("payload") or {}
    rank = str(payload.get("rank") or payload.get("performanceRank") or payload.get("overallRank") or "")
    if not rank and isinstance(payload.get("summary"), dict):
        rank = str(payload["summary"].get("rank") or payload["summary"].get("performanceRank") or payload["summary"].get("overallRank") or "")
    lowered = rank.lower()
    if any(value in lowered for value in ("poor", "very poor", "verypoor")):
        _validation_add_finding(findings, section, "Warning", f"{section} performance warning", f"Performance rank is {rank or 'not ideal'}.", source, _validation_source_summary(payload))
    else:
        _validation_add_finding(findings, section, "Info", f"{section} performance headline", f"Performance scan completed{f' with rank {rank}' if rank else ''}.", source, _validation_source_summary(payload))


def _validation_resolve_project_path(project_value: str) -> Path | None:
    if not project_value:
        return None
    try:
        project_path = Path(project_value)
    except (OSError, ValueError):
        return None
    return project_path if project_path.is_dir() else None


def scan_generated_asset_residue_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    project_value = str(params.get("projectPath") or params.get("project_path") or workspace_selection.DASHBOARD_STATE.selected_project_path or "").strip()
    project_path = _validation_resolve_project_path(project_value)
    roots: list[dict[str, Any]] = []
    total_files = 0
    total_dirs = 0
    if project_path is None:
        return {
            "ok": True,
            "projectConfigured": bool(project_value),
            "projectReadable": False,
            "residueCount": 0,
            "generatedItemCount": 0,
            "classification": "inventory_only",
            "residueConfirmed": False,
            "roots": roots,
            "warning": "Project path is not configured or is not readable; generated asset residue scan skipped.",
        }
    for relative_root in GENERATED_ASSET_RESIDUE_DIRS:
        root = project_path / relative_root
        if not root.exists():
            continue
        file_count = 0
        dir_count = 0
        samples: list[str] = []
        try:
            for child in root.rglob("*"):
                if child.is_dir():
                    dir_count += 1
                    continue
                if not child.is_file():
                    continue
                file_count += 1
                if len(samples) < 10:
                    try:
                        samples.append(child.relative_to(project_path).as_posix())
                    except ValueError:
                        samples.append(child.name)
        except OSError as exc:
            roots.append({"root": relative_root.as_posix(), "readable": False, "error": str(exc)})
            continue
        total_files += file_count
        total_dirs += dir_count
        roots.append(
            {
                "root": relative_root.as_posix(),
                "readable": True,
                "fileCount": file_count,
                "dirCount": dir_count,
                "samplePaths": samples,
            }
        )
    return {
        "ok": True,
        "projectConfigured": True,
        "projectReadable": True,
        "residueCount": total_files + total_dirs,
        "generatedItemCount": total_files + total_dirs,
        "classification": "inventory_only",
        "residueConfirmed": False,
        "fileCount": total_files,
        "dirCount": total_dirs,
        "roots": roots,
    }


def _dependency_validation(findings: list[dict[str, Any]], result: dict[str, Any]) -> None:
    _validation_add_source_failure(findings, "VRChat SDK", "dependencies", result)
    if not result.get("ok"):
        return
    payload = result.get("payload") if isinstance(result.get("payload"), dict) else {}
    packages = payload.get("packages") if isinstance(payload.get("packages"), dict) else {}
    vrchat_sdk = packages.get("vrchat_sdk") if isinstance(packages.get("vrchat_sdk"), dict) else {}
    modular_avatar = packages.get("modular_avatar") if isinstance(packages.get("modular_avatar"), dict) else {}
    vrcfury = packages.get("vrcfury") if isinstance(packages.get("vrcfury"), dict) else {}
    if not payload.get("projectConfigured"):
        _validation_add_finding(findings, "VRChat SDK", "Warning", "No Unity project selected", "VRChat SDK package detection needs a selected Unity project.", "dependencies")
    elif not payload.get("projectReadable"):
        _validation_add_finding(findings, "VRChat SDK", "Warning", "Unity project path is not readable", "VRChat SDK package detection could not read the configured Unity project.", "dependencies")
    elif vrchat_sdk.get("installed") is None or vrchat_sdk.get("status") in {"unknown", "pending"}:
        _validation_add_finding(findings, "VRChat SDK", "Warning", "VRChat SDK status is unknown", vrchat_sdk.get("message") or "Package resolution has not been confirmed.", "dependencies", vrchat_sdk)
    elif vrchat_sdk.get("installed"):
        _validation_add_finding(findings, "VRChat SDK", "Info", "VRChat SDK detected", "VRChat SDK package metadata is present.", "dependencies", vrchat_sdk)
    else:
        _validation_add_finding(findings, "VRChat SDK", "Error", "VRChat SDK not detected", "Avatar validation and Build & Test require the VRChat Avatar SDK package.", "dependencies")

    for section, label, package_info, source in (
        ("Modular Avatar conflicts", "Modular Avatar", modular_avatar, "modular_avatar"),
        ("VRCFury conflicts", "VRCFury", vrcfury, "vrcfury"),
    ):
        if package_info.get("resolution") == "version_mismatch":
            _validation_add_finding(findings, section, "Warning", f"{label} version differs from the VPM lock", package_info["warning"], source, package_info)
        elif package_info.get("installed") is None:
            _validation_add_finding(findings, section, "Info", f"{label} status is unknown", package_info.get("warning") or "Package resolution has not been confirmed.", source)
        elif package_info.get("installed"):
            _validation_add_finding(findings, section, "Info", f"{label} package detected", f"{label} metadata is present; conflict scanners can use this context.", source, package_info)
        else:
            _validation_add_finding(findings, section, "Info", f"{label} package not detected", f"{label} is optional unless this avatar uses it.", source)


def _world_sdk_validation(findings: list[dict[str, Any]], result: dict[str, Any]) -> None:
    _validation_add_source_failure(findings, "VRChat Worlds SDK", "worlds_sdk", result)
    if not result.get("ok"):
        return
    payload = result.get("payload") if isinstance(result.get("payload"), dict) else {}
    packages = payload.get("packages") if isinstance(payload.get("packages"), dict) else {}
    package = packages.get("worlds_sdk") if isinstance(packages.get("worlds_sdk"), dict) else {}
    status = str(package.get("status") or "unknown")
    if package.get("installed") is True:
        _validation_add_finding(findings, "VRChat Worlds SDK", "Info", "VRChat Worlds SDK detected", "VRChat Worlds SDK package metadata is present.", "worlds_sdk", package)
    elif package.get("installed") is False:
        _validation_add_finding(findings, "VRChat Worlds SDK", "Error", "VRChat Worlds SDK not detected", "World validation and Build & Test require the VRChat Worlds SDK package.", "worlds_sdk", package)
    else:
        _validation_add_finding(findings, "VRChat Worlds SDK", "Warning", "VRChat Worlds SDK status is unknown", package.get("message") or f"VRChat Worlds SDK package status is {status}.", "worlds_sdk", package)


def _environment_validation(findings: list[dict[str, Any]], result: dict[str, Any]) -> None:
    _validation_add_source_failure(findings, "VRCForge Unity plugin", "environment", result, severity="Error")
    if not result.get("ok"):
        return
    payload = result.get("payload") if isinstance(result.get("payload"), dict) else {}
    components = payload.get("components") if isinstance(payload.get("components"), dict) else {}

    def component_status(key: str) -> tuple[str, dict[str, Any]]:
        component = components.get(key) if isinstance(components.get(key), dict) else {}
        return str(component.get("status") or "unknown").lower(), component

    plugin_status, plugin = component_status("unityPluginInstalled")
    if plugin_status == "ok":
        _validation_add_finding(findings, "VRCForge Unity plugin", "Info", "VRCForge Unity plugin installed", "The Unity-side VRCForge tool surface is present.", "environment", plugin)
    elif plugin_status in {"warning", "unknown"}:
        _validation_add_finding(findings, "VRCForge Unity plugin", "Warning", "VRCForge Unity plugin needs attention", "Install or repair the VRCForge Unity plugin before live scans or Build & Test.", "environment", plugin)
    else:
        _validation_add_finding(findings, "VRCForge Unity plugin", "Error", "VRCForge Unity plugin unavailable", "VRCForge cannot rely on live Unity tools until the plugin is repaired.", "environment", plugin)

    for key, title in (("mcpPackageConfigured", "VRCForge MCP Core"), ("unityMcpBridgeReachable", "Unity MCP bridge"), ("unityMcpInstance", "Unity MCP instance"), ("vrcForgeUnityTools", "VRCForge Unity tools")):
        status, component = component_status(key)
        if status == "ok":
            _validation_add_finding(findings, "MCP bridge", "Info", f"{title} available", f"{title} is available for read-only scans and supervised requests.", "environment", component)
        elif status in {"warning", "unknown"}:
            _validation_add_finding(findings, "MCP bridge", "Warning", f"{title} needs attention", f"{title} is not confirmed; Unity-facing validation may be incomplete.", "environment", component)
        else:
            _validation_add_finding(findings, "MCP bridge", "Error", f"{title} unavailable", f"{title} is required for live Unity validation.", "environment", component)


def _package_manager_validation(findings: list[dict[str, Any]], result: dict[str, Any]) -> None:
    _validation_add_source_failure(findings, "Package manager", "package_manager", result)
    if not result.get("ok"):
        return
    payload = result.get("payload") if isinstance(result.get("payload"), dict) else {}
    managers = payload.get("managers") if isinstance(payload.get("managers"), list) else []
    if payload.get("preferredCli"):
        _validation_add_finding(findings, "Package manager", "Info", "VPM CLI available", "A supported VPM CLI is available for supervised package repair plans.", "package_manager", payload.get("preferredCli"))
    elif managers:
        _validation_add_finding(findings, "Package manager", "Warning", "Package manager detected but not CLI-ready", "A package manager was detected, but VRCForge could not find a preferred CLI for automated repair plans.", "package_manager", {"managerCount": len(managers)})
    else:
        _validation_add_finding(findings, "Package manager", "Warning", "No VPM CLI detected", "Install vrc-get or use VCC/ALCOM UI for package install and repair workflows.", "package_manager")


def _hierarchy_validation(findings: list[dict[str, Any]], result: dict[str, Any]) -> None:
    _validation_add_source_failure(findings, "Hierarchy paths", "avatar_items", result)
    if not result.get("ok"):
        return
    payload = result.get("payload") if isinstance(result.get("payload"), dict) else {}
    item_count = validation_report_summary._validation_max_number(payload, "itemCount", "count")
    _validation_add_finding(
        findings,
        "Hierarchy paths",
        "Info",
        "Avatar hierarchy scan completed",
        f"Hierarchy scan completed{f' with {int(item_count)} item(s)' if item_count else ''}.",
        "avatar_items",
        _validation_source_summary(payload),
    )


def _generated_residue_validation(findings: list[dict[str, Any]], result: dict[str, Any]) -> None:
    _validation_add_source_failure(findings, "Generated asset residue", "generated_residue", result)
    if not result.get("ok"):
        return
    payload = result.get("payload") if isinstance(result.get("payload"), dict) else {}
    generated_item_count = int(payload.get("generatedItemCount") or payload.get("residueCount") or 0)
    confirmed_residue_count_value = payload.get("orphanCount", payload.get("unreferencedCount"))
    confirmed_residue_count = (
        int(confirmed_residue_count_value or 0)
        if confirmed_residue_count_value is not None
        else None
    )
    if not payload.get("projectReadable"):
        _validation_add_finding(findings, "Generated asset residue", "Info", "Generated asset residue scan skipped", "A readable Unity project is required to scan generated residue directories.", "generated_residue")
    elif confirmed_residue_count:
        _validation_add_finding(findings, "Generated asset residue", "Suggestion", "Confirmed generated asset residue found", f"{confirmed_residue_count} generated item(s) were confirmed unreferenced or orphaned.", "generated_residue", payload)
    elif generated_item_count:
        _validation_add_finding(findings, "Generated asset residue", "Info", "Generated assets found; residue not established", f"{generated_item_count} item(s) exist in VRCForge-owned generated locations, but directory presence alone does not prove they are unused.", "generated_residue", payload)
    else:
        _validation_add_finding(findings, "Generated asset residue", "Info", "No generated asset residue found", "No VRCForge generated residue was found in known generated locations.", "generated_residue")


def _coverage_gap_validation(findings: list[dict[str, Any]]) -> None:
    for section in ("PhysBones", "Contacts", "Particles"):
        _validation_add_finding(
            findings,
            section,
            "Info",
            f"{section} scanner pending",
            f"{section} is reserved in vrcforge.validation.v1; this build reports section coverage but does not run a dedicated scanner yet.",
            "coverage",
        )


def _readiness_section_status(validation: dict[str, Any], section_name: str) -> dict[str, Any]:
    for section in validation.get("sections") or []:
        if isinstance(section, dict) and section.get("name") == section_name:
            return section
    return {
        "name": section_name,
        "id": validation_report_summary.VALIDATION_SECTION_IDS.get(section_name) or re.sub(r"[^a-z0-9]+", "_", section_name.lower()).strip("_"),
        "status": "not_run",
        "counts": validation_report_summary._validation_severity_counts([]),
        "findingIds": [],
    }


def _build_test_fix_suggestions(validation: dict[str, Any], package_diagnostics: dict[str, Any]) -> list[dict[str, Any]]:
    suggestions: list[dict[str, Any]] = []
    gate = validation.get("gate") if isinstance(validation.get("gate"), dict) else {}
    if gate.get("status") == "blocked":
        suggestions.append(
            {
                "id": "resolve_validation_errors_request",
                "title": "Create supervised fix plan for blocking validation errors",
                "category": "validation",
                "automatic": False,
                "requiresPreviewApprovalCheckpointValidationRollback": True,
                "findingIds": gate.get("blockingFindingIds") or [],
            }
        )
    for item in package_diagnostics.get("suggestedFixPlans") or []:
        if not isinstance(item, dict):
            continue
        normalized = dict(item)
        normalized.setdefault("automatic", False)
        normalized["requiresPreviewApprovalCheckpointValidationRollback"] = True
        suggestions.append(normalized)
    return suggestions
