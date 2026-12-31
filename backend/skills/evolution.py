"""Read three Skill revisions and save a confirmed personal fusion."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import Any

from backend.skills.catalog import normalize_skill_id, parse_skill_markdown, render_skill_markdown
from backend.tools.contracts import AgentGatewayError


def _read_document(path: Path, max_bytes: int) -> tuple[str, bytes]:
    raw: list[bytes] = []
    parsed = parse_skill_markdown(path, max_bytes=max_bytes, on_read=raw.append)
    if not parsed["body"]:
        raise OSError(f"Skill body could not be read: {path.name}")
    return parsed["body"], raw[0]


def _create_output_parent(path: Path) -> list[Path]:
    missing: list[Path] = []
    parent = path.parent
    while not parent.exists():
        missing.append(parent)
        next_parent = parent.parent
        if next_parent == parent:
            raise OSError(f"Output parent does not exist: {path.parent}")
        parent = next_parent
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        for directory in missing:
            try:
                directory.rmdir()
            except OSError:
                break
        raise
    return missing


def _remove_owned_output(path: Path, digest: str | None, created_parents: list[Path]) -> None:
    if digest and os.path.lexists(path) and path.is_file() and not path.is_symlink():
        try:
            if hashlib.sha256(path.read_bytes()).hexdigest() == digest:
                path.unlink()
        except OSError:
            pass
    for directory in created_parents:
        try:
            directory.rmdir()
        except OSError:
            break


def _personal_history(service: Any, package_id: str, current_version: str) -> dict[str, tuple[Path, Any]]:
    """Keep the verified documents, not just version labels that would have to be re-opened."""
    archives = {}
    for version in service._installed_versions(package_id):
        if not re.fullmatch(r"\d+\.\d+\.\d+", version):
            continue
        try:
            root, preview = service._verified_installed_projection_candidate(package_id, version)
        except (OSError, ValueError):
            continue
        if preview.manifest.get("derivedFrom"):
            archives[version] = root, preview
    if current_version not in archives:
        raise AgentGatewayError("The current personal Skill or its lineage cannot be verified.", status_code=409)
    origin = archives[current_version][1].manifest["derivedFrom"]["packageId"]
    return {version: pair for version, pair in archives.items()
            if pair[1].manifest["derivedFrom"]["packageId"] == origin}


def _next_personal_version(archives) -> str:
    if not archives:
        return "1.0.0"
    series, patch = next(reversed(archives)).rsplit(".", 1)
    return f"{series}.{int(patch) + 1}"



def compare_skill_versions(
    skills: Any,
    service: Any,
    params: dict[str, Any],
    *,
    user_skill_manifest_max_bytes: int,
) -> tuple[dict[str, Any], tuple[Path, Any] | None, dict[str, tuple[Path, Any]]]:
    """Resolve the user's Skill first. The verified upstream stays local to this read or save."""
    name = str(params.get("userSkillName") or "").strip()
    if not name:
        raise AgentGatewayError("userSkillName is required.", status_code=400)
    sources: dict[str, Any] = {}
    missing: list[str] = []
    package_id = str(params.get("packageId") or "").strip().lower()
    base_version = str(params.get("baseVersion") or "").strip()
    owner = ""
    projected_version = ""
    personal_history = {}
    try:
        skill = skills.find_user_skill(name)
        if not skill or skill.get("loadError"):
            raise ValueError("The selected user Skill is unavailable.")
        user_path = skills.validated_user_skill_source(skill)
        state = skills._load_projected_skill_state(user_path) or {}
        owner = str(state.get("packageId") or "")
        projected_version = str(state.get("packageVersion") or "")
        body, raw = _read_document(user_path, user_skill_manifest_max_bytes)
        sources["userModified"] = {
            "source": "current-user-projection", "version": projected_version or None,
            "projectionDigest": hashlib.sha256(raw).hexdigest(), "instructions": body,
        }
    except (OSError, ValueError, AgentGatewayError) as exc:
        missing.append("userModified")
        sources["userModified"] = {"source": "current-user-projection", "available": False, "reason": str(exc)}

    try:
        if not owner or not projected_version:
            raise ValueError("The user projection has no recorded package version.")
        origin, base = owner, projected_version
        if owner.startswith("personal."):
            owner = service._normalize_installed_skill_id(owner)
            personal_history = _personal_history(service, owner, projected_version)
            _, personal = personal_history[projected_version]
            lineage = personal.manifest["derivedFrom"]
            origin, base = lineage["packageId"], lineage["mergedVersion"]
        package_id = package_id or origin
        base_version = base_version or base
        if (package_id, base_version) != (origin, base):
            raise ValueError("The requested official base does not match the user projection.")
        sources["projectionBase"] = {
            "packageId": owner, "projectedPackageVersion": projected_version, "officialBaseVersion": base,
        }
        if owner != origin:
            sources["projectionBase"]["personalVersions"] = list(personal_history)
        if "userModified" not in missing:
            sources["userModified"]["baseVersion"] = base
    except (OSError, ValueError, KeyError, AgentGatewayError) as exc:
        missing.append("projectionBase")
        sources["projectionBase"] = {"available": False, "reason": str(exc)}

    installed = service.list_installed(package_ids={package_id}) if package_id else []
    current = installed[0] if installed else {}
    current_version = current.get("version")
    versions = service._installed_versions(package_id) if current else []
    governance = service.load_registry()["governance"]
    upstream = None
    source_name = ""
    for key, version, origin in (
        ("previousOfficial", base_version, "signed-package-archive"),
        ("newOfficial", current_version, "verified-installed-package"),
    ):
        row = {"source": origin, "version": version or None}
        sources[key] = row
        try:
            if not version or version not in versions:
                raise ValueError("No installed archive is available for this version.")
            if key == "newOfficial" and (not current.get("official") or
                    base_version in versions and versions.index(version) <= versions.index(base_version)):
                raise ValueError("A newer verified official package version is not installed.")
            root, preview = service._verified_installed_projection_candidate(package_id, version)
            if (preview.signature_status != "signed" or preview.signer_fingerprint not in governance["official_signers"]
                    or preview.signer_fingerprint in governance["revoked_signers"]):
                raise ValueError("The archived Skill has no valid official signature.")
            relative = preview.manifest["entrypoints"]["skill"]
            path = root.joinpath(*PurePosixPath(relative).parts)
            instructions, _ = _read_document(path, service.max_file_size)
            row.update({"entrypoint": relative, "signatureStatus": preview.signature_status,
                        "signerFingerprint": preview.signer_fingerprint, "instructions": instructions})
            if key == "newOfficial":
                upstream = root, preview
                source_name = preview.manifest.get("skill_name") or preview.manifest.get("skillName")
        except (OSError, ValueError, KeyError, AgentGatewayError) as exc:
            missing.append(key)
            row.update({"available": False, "reason": str(exc)})
    if "userModified" not in missing and "previousOfficial" not in missing:
        user = sources["userModified"]
        user["modified"] = user["instructions"] != sources["previousOfficial"]["instructions"]
    return {
        "ok": True, "schema": "vrcforge.skill_version_comparison.v1",
        "packageId": package_id or None, "skillName": name, "sourceSkillName": source_name or None,
        "baseVersion": base_version or None, "mergedVersion": current_version,
        "complete": not missing, "missing": missing, "sources": sources,
    }, upstream, personal_history


def save_personal_fusion(
    skills: Any,
    service: Any,
    controller: Any,
    projection: Any,
    params: dict[str, Any],
    *,
    user_skill_manifest_max_bytes: int,
) -> dict[str, Any]:
    """Export and install one agentic personal Skill through existing VSK flows."""
    task_capture = str(params.get("captureMode") or "").strip().lower() == "task"
    package_id = str(params.get("packageId") or "").strip().lower()
    base_version = str(params.get("baseVersion") or "").strip()
    merged_version = str(params.get("mergedVersion") or "").strip()
    source_skill_name = str(params.get("sourceSkillName") or "").strip()
    skill_id = normalize_skill_id(str(params.get("skillId") or ""))
    output_path = Path(str(params.get("outputPath") or "").strip()).expanduser().absolute()
    instructions = str(params.get("instructions") or "").strip()
    if not all((package_id, base_version, merged_version, source_skill_name, skill_id, instructions, str(params.get("outputPath") or "").strip())):
        raise AgentGatewayError(
            "packageId, baseVersion, mergedVersion, sourceSkillName, skillId, instructions, and outputPath are required.",
            status_code=400,
        )
    if output_path.suffix.lower() != ".vsk" or os.path.lexists(output_path):
        raise AgentGatewayError("outputPath must name a new .vsk file.", status_code=409)

    expected_projection_digest = None
    personal_package_id = f"personal.{skill_id}"
    history = {}
    if not task_capture:
        comparison, upstream, compared_history = compare_skill_versions(
            skills,
            service,
            {
                "packageId": package_id,
                "baseVersion": base_version,
                "userSkillName": str(params.get("userSkillName") or source_skill_name),
            },
            user_skill_manifest_max_bytes=user_skill_manifest_max_bytes,
        )
        user_source = comparison["sources"].get("userModified", {})
        if (
            not comparison["complete"] or upstream is None
            or not user_source.get("modified")
            or user_source.get("projectionDigest") != str(params.get("userModifiedDigest") or "")
            or comparison.get("mergedVersion") != merged_version
        ):
            raise AgentGatewayError(
                "Skill source versions changed or are incomplete. Read and compare the three current bodies before saving.",
                status_code=409,
            )
        upstream_root, upstream_preview = upstream
        if comparison["sources"]["projectionBase"]["packageId"] == personal_package_id:
            history = compared_history
    else:
        entries = service.list_installed(package_ids={package_id})
        if not entries or entries[0]["version"] != merged_version:
            raise AgentGatewayError("The selected source package version is not currently installed.", status_code=409)
        versions = service._installed_versions(package_id)
        if base_version not in versions or merged_version not in versions or versions.index(base_version) > versions.index(merged_version):
            raise AgentGatewayError("Task capture lineage versions are unavailable or out of order.", status_code=409)
        try:
            upstream_root, upstream_preview = service._verified_installed_projection_candidate(package_id, merged_version)
            base_preview = (upstream_preview if base_version == merged_version else
                            service._verified_installed_projection_candidate(package_id, base_version)[1])
        except (OSError, ValueError) as exc:
            raise AgentGatewayError("Task capture lineage must refer to readable archived Skill versions.", status_code=409) from exc
        if entries[0].get("official"):
            official_signers = service.load_registry().get("governance", {}).get("official_signers", {})
            if any(
                preview.signature_status != "signed" or preview.signer_fingerprint not in official_signers
                for preview in (base_preview, upstream_preview)
            ):
                raise AgentGatewayError("Task capture source is not backed by verified official Skill versions.", status_code=409)
    manifest = dict(upstream_preview.manifest)
    if str(manifest.get("skill_name") or manifest.get("skillName") or "") != source_skill_name:
        raise AgentGatewayError("sourceSkillName does not match the verified official package.", status_code=409)
    if str(manifest.get("execution") or manifest.get("executionMode") or "agentic") != "agentic":
        raise AgentGatewayError("Personal fusion currently supports agentic Skills only.", status_code=400)

    installed_personal = next(
        (row for row in service.list_installed(package_ids={personal_package_id}) if row.get("id") == personal_package_id),
        None,
    )
    existing_skill = skills.find_user_skill(skill_id)
    if existing_skill and str(existing_skill.get("packageId") or "") != personal_package_id:
        raise AgentGatewayError(f"Personal Skill id already belongs to another source: {skill_id}.", status_code=409)
    if existing_skill and not installed_personal:
        raise AgentGatewayError(f"Personal Skill package metadata is missing: {personal_package_id}.", status_code=409)
    if installed_personal:
        current_personal_version = installed_personal["version"]
        if not history:
            history = _personal_history(service, personal_package_id, current_personal_version)
        if current_personal_version not in history:
            raise AgentGatewayError("The installed personal Skill changed after comparison.", status_code=409)
        personal_root, personal_preview = history[current_personal_version]
        if personal_preview.manifest["derivedFrom"]["packageId"] != package_id:
            raise AgentGatewayError("Existing personal Skill package has no valid derivedFrom lineage.", status_code=409)
        if existing_skill:
            existing_path = skills.validated_user_skill_source(existing_skill)
            state = skills._load_projected_skill_state(existing_path)
            if not state or state.get("packageId") != personal_package_id or state.get("packageVersion") != current_personal_version:
                raise AgentGatewayError("Existing personal Skill projection no longer matches its package.", status_code=409)
            expected_projection_digest = projection._projection_digest(existing_path.parent)
            if state.get("projectionDigest") != expected_projection_digest:
                if task_capture or params.get("userSkillName") != skill_id:
                    raise AgentGatewayError("This personal Skill has edits outside the reviewed instructions.", status_code=409)
                # Only the compared body was presented for approval. Retain edited attachments and metadata.
                prepared = projection._prepare_legacy_projection_source(personal_root, personal_preview.manifest, skill_id)
                with_current_body = replace(prepared, skill_file=existing_path)
                if projection._expected_projection_digest(with_current_body) != expected_projection_digest:
                    raise AgentGatewayError("Personal Skill support file edits were not part of this comparison.", status_code=409)
                edited = parse_skill_markdown(existing_path, max_bytes=user_skill_manifest_max_bytes)
                original = parse_skill_markdown(prepared.skill_file)
                if {**edited, "body": original["body"]} != original:
                    raise AgentGatewayError("Personal Skill metadata edits were not part of this comparison.", status_code=409)
    personal_version = _next_personal_version(history)

    source_relative = str(manifest["entrypoints"]["skill"])
    upstream_skill_path = upstream_root.joinpath(*PurePosixPath(source_relative).parts)
    metadata = parse_skill_markdown(upstream_skill_path)
    metadata.update({"name": skill_id, "title": str(params.get("title") or metadata.get("title") or skill_id), "instructions": instructions})
    manifest["id"] = personal_package_id
    manifest["skill_name"] = skill_id
    manifest["name"] = str(params.get("title") or metadata.get("title") or skill_id)
    manifest["author"] = "VRCForge User"
    manifest["version"] = personal_version
    manifest["description"] = str(params.get("description") or "Personal Skill fused from an official Skill version and user edits.")[:4_000]
    manifest["derivedFrom"] = {
        "packageId": package_id,
        "baseVersion": base_version,
        "mergedVersion": merged_version,
    }
    for key in ("official", "officialPublisher", "verified", "signatureStatus", "signerFingerprint"):
        manifest.pop(key, None)

    created_parents = _create_output_parent(output_path)
    output_digest: str | None = None
    package_installed = False
    try:
        with tempfile.TemporaryDirectory(prefix="vrcforge-personal-skill-") as temp_name:
            source_root = Path(temp_name)
            skill_relative = PurePosixPath(source_relative)
            new_skill_path = source_root.joinpath(*skill_relative.parts)
            new_skill_path.parent.mkdir(parents=True, exist_ok=True)
            new_skill_path.write_text(render_skill_markdown(metadata), encoding="utf-8")
            for normalized, data in service._collect_source_files(upstream_root)[0].items():
                if normalized in {skill_relative.as_posix(), "manifest.json"}:
                    continue
                target_path = source_root.joinpath(*PurePosixPath(normalized).parts)
                target_path.parent.mkdir(parents=True, exist_ok=True)
                target_path.write_bytes(data)
            (source_root / "manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
            )
            exported = service.export_dev(source_root, output_path, overwrite=False)
        output_digest = hashlib.sha256(output_path.read_bytes()).hexdigest()
        imported = controller.import_personal_fusion_package(
            {"packagePath": str(output_path), "source": "personal-skill-fusion", "devMode": True},
            expected_projection_digest=expected_projection_digest,
        )
        package_installed = True
        projected = imported.get("projectedSkill")
        if projected and projected.get("ok", True):
            controller.set_enabled({"skillPackageId": personal_package_id, "enabled": True})
    except Exception as exc:
        if not package_installed:
            _remove_owned_output(output_path, output_digest, created_parents)
        else:
            raise AgentGatewayError(
                f"Personal Skill package and projection were installed, but enablement failed: {exc}",
                status_code=409,
                cause_code="personal_skill_enablement_incomplete",
                failure_layer="application",
                failure_phase="post_install_enablement",
                operation_kind="write",
                tool="vrcforge_save_personal_skill_fusion",
                tool_routing_started=True,
                mutation_started=True,
                committed=True,
                commit_state="partial",
                details={"personalPackageId": personal_package_id, "outputPath": str(output_path)},
            ) from exc
        if isinstance(exc, AgentGatewayError):
            raise
        raise AgentGatewayError(f"Personal Skill fusion could not be saved: {exc}", status_code=409) from exc

    versions = [*history, personal_version]
    return {
        "ok": True,
        "schema": "vrcforge.personal_skill_fusion.v1",
        "personalSkillId": skill_id,
        "personalPackageId": personal_package_id,
        "derivedFrom": manifest["derivedFrom"],
        "official": False,
        "signatureStatus": "dev",
        "retainedPersonalVersions": versions,
        "rollback": {"tool": "vrcforge_rollback_personal_skill_version", "availableVersions": versions},
        "exported": exported.as_dict(),
        "outputPath": str(output_path),
        "installed": imported.get("imported"),
        "readback": {"scope": "personal_skill_package", "packageId": personal_package_id, "version": personal_version},
    }


def rollback_personal_skill_version(
    skills: Any,
    service: Any,
    controller: Any,
    projection: Any,
    params: dict[str, Any],
) -> dict[str, Any]:
    skill_id = normalize_skill_id(str(params.get("skillId") or ""))
    package_version = str(params.get("packageVersion") or "").strip()
    output_text = str(params.get("outputPath") or "").strip()
    if not skill_id or not package_version or not output_text:
        raise AgentGatewayError("skillId, packageVersion, and outputPath are required.", status_code=400)
    package_id = f"personal.{skill_id}"
    output_path = Path(output_text).expanduser().absolute()
    if output_path.suffix.lower() != ".vsk" or os.path.lexists(output_path):
        raise AgentGatewayError("outputPath must name a new .vsk file.", status_code=409)

    rows = service.list_installed(package_ids={package_id})
    current = next((row for row in rows if row.get("id") == package_id), None)
    if not current or current.get("official"):
        raise AgentGatewayError("The requested personal Skill package is not installed.", status_code=404)
    current_version = str(current.get("version") or "")
    history = _personal_history(service, package_id, current_version)
    if package_version not in history or package_version == current_version:
        raise AgentGatewayError("The requested rollback version is not an available verified historical personal version.", status_code=409)
    archived_root, preview = history[package_version]
    lineage = preview.manifest["derivedFrom"]
    installed_version = _next_personal_version(history)

    skill = skills.find_user_skill(skill_id)
    if not skill or skill.get("loadError") or str(skill.get("packageId") or "") != package_id:
        raise AgentGatewayError("The user projection does not belong to the requested personal Skill package.", status_code=409)
    skill_path = skills.validated_user_skill_source(skill)
    state = skills._load_projected_skill_state(skill_path)
    if not isinstance(state, dict) or state.get("packageId") != package_id or state.get("packageVersion") != current_version:
        raise AgentGatewayError("The user projection no longer matches the installed personal Skill version.", status_code=409)
    if state.get("projectionDigest") != projection._projection_digest(skill_path.parent):
        raise AgentGatewayError("The user projection has edits that must be preserved before rollback.", status_code=409)

    created_parents = _create_output_parent(output_path)
    output_digest: str | None = None
    package_installed = False
    try:
        rollback_manifest = dict(preview.manifest)
        rollback_manifest["version"] = installed_version
        with tempfile.TemporaryDirectory(prefix="vrcforge-personal-rollback-") as temp_name:
            source_root = Path(temp_name)
            payload, _excluded = service._collect_source_files(archived_root)
            for relative, data in payload.items():
                destination = source_root.joinpath(*PurePosixPath(relative).parts)
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(data)
            (source_root / "manifest.json").write_text(
                json.dumps(rollback_manifest, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            exported = service.export_dev(source_root, output_path, overwrite=False)
        output_digest = hashlib.sha256(output_path.read_bytes()).hexdigest()
        imported = controller.import_package({
            "packagePath": str(output_path),
            "source": "personal-skill-version-rollback",
            "devMode": True,
        })
        package_installed = True
    except Exception as exc:
        if not package_installed:
            _remove_owned_output(output_path, output_digest, created_parents)
        if isinstance(exc, AgentGatewayError):
            raise
        raise AgentGatewayError(f"Personal Skill rollback could not be completed: {exc}", status_code=409) from exc

    readback = service.load_registry().get("skills", {}).get(package_id, {})
    projected = skills.find_user_skill(skill_id)
    projected_state = skills._load_projected_skill_state(skills.validated_user_skill_source(projected)) if projected else None
    if str(readback.get("version") or "") != installed_version or not isinstance(projected_state, dict) or projected_state.get("packageVersion") != installed_version:
        raise AgentGatewayError(
            "Rollback package import completed but the projected Skill readback did not match.",
            status_code=409,
            details={"outputPath": str(output_path), "packageVersion": readback.get("version")},
        )
    return {
        "ok": True,
        "schema": "vrcforge.personal_skill_rollback.v1",
        "personalSkillId": skill_id,
        "personalPackageId": package_id,
        "fromVersion": current_version,
        "restoredVersion": package_version,
        "installedVersion": installed_version,
        "derivedFrom": lineage,
        "outputPath": str(output_path),
        "exported": exported.as_dict(),
        "installed": imported.get("imported"),
        "readback": {"scope": "personal_skill_package", "packageId": package_id, "version": installed_version, "restoredFromVersion": package_version, "projectedSkill": projected_state},
    }
