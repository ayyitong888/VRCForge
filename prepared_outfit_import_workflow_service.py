from __future__ import annotations

import copy
import os
import stat
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from backend.approval.import_scope import require_single_package
from backend.unity.import_receipts import matched_completion, require_matching_observation
from backend.tools.contracts import AgentGatewayError
from backend.diagnostics.tool_receipt import diagnostic_receipt
from backend.diagnostics.dispatch_timing import included_cost, job_wait, tool_interval
from backend.unity.import_readback import (
    PackageReadback, finish_source_read, import_meta_guid, package_assets, start_source_read,
)
from prepared_unity_execution import (
    PREPARED_UNITY_EXECUTION_ARGUMENT_KEY,
    build_prepared_execution_plan,
    install_prepared_calls,
    prepared_call,
    prepared_evidence,
)
from backend.unity.package_inventory import (
    direct_unitypackage_preview, embedded_package_roots, is_import_destination, prepared_import_summary,
)
from outfit_package_inspector import TEXTURE_EXTENSIONS
from outfit_import_planner import loose_outfit_inventory, select_loose_avatar_texture_assets
from prepared_loose_outfit_import import loose_outfit_file_receipt
from tool_failure_guidance import failure_guidance, instruction


PreparedImportCall = tuple[str, dict[str, Any]]
COMPLETED_IMPORT_READBACK_FAILED = "unitypackage_completed_readback_failed"


def loose_outfit_refresh_arguments(
    project_path: str, loose_plan: dict[str, Any], avatar_texture_paths: Any,
) -> dict[str, Any]:
    arguments = {
        "projectPath": project_path, "resolvePackages": False,
        "packageResolveTimeoutSeconds": 120,
    }
    if avatar_texture_paths is not None:
        files = {item["relativePath"]: item["target"]["targetRelativePath"] for item in loose_plan["files"]}
        arguments["avatarTextureAssets"] = select_loose_avatar_texture_assets(avatar_texture_paths, files, files)
    return arguments


def _read_back_loose_outfit_files(project: Path, copied: list[str]) -> dict[str, Any]:
    persisted: list[str] = []
    not_imported: list[dict[str, str]] = []
    for path in copied:
        try:
            if stat.S_ISREG((project / path).stat().st_mode):
                persisted.append(path)
                continue
            reason = "Destination is no longer a regular file."
        except FileNotFoundError:
            reason = "File is missing after AssetDatabase refresh."
        except OSError as exc:
            reason = f"Could not verify the file after AssetDatabase refresh: {exc}"
        not_imported.append({"assetPath": path, "reason": reason})
    return loose_outfit_file_receipt(persisted, not_imported)


# The approval owner binds this only around its synchronous handler. It is not
# an argument/provider capability and cannot be installed by a tool caller.
_IMPORT_JOURNAL: ContextVar[Callable[[dict[str, Any]], None] | None] = ContextVar(
    "vrcforge_import_operation_journal", default=None
)


@contextmanager
def bind_import_operation_journal(writer: Callable[[dict[str, Any]], None] | None):
    token = _IMPORT_JOURNAL.set(writer)
    try:
        yield
    finally:
        _IMPORT_JOURNAL.reset(token)


def _journal_import_progress(**progress: Any) -> None:
    writer = _IMPORT_JOURNAL.get()
    if writer is not None:
        writer(copy.deepcopy(progress))


def _core_failure_diagnostics(exc: BaseException) -> dict[str, Any]:
    source = getattr(exc, "external_error", None)
    if not isinstance(source, dict):
        return {}
    # The failed call's state is local to that call. An earlier import in the
    # same approved sequence may already have committed.
    details = source.get("details") or {}
    diagnostics = {
        **details,
        "sourceError": {key: source[key] for key in (
            "tool", "errorCode", "failureLayer", "failurePhase",
            "toolRoutingStarted", "mutationStarted", "status", "committed",
        ) if key in source},
    }
    return {
        "errorCode": source["errorCode"],
        "failurePhase": source["failurePhase"],
        "diagnostics": diagnostics,
    }


def verify_unitypackage_asset_content(
    package_path: str | Path | PackageReadback,
    project_path: str | Path,
    expected_asset_paths: list[str],
    capture_regular_file: Callable[[Path, str], tuple[dict[str, Any], str]],
    capture_directory: Callable[[Path, str], dict[str, Any]] | None = None,
    *,
    completed_guids: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Recovery requires exact bytes. A completed live import also binds Core and disk GUIDs."""
    expected = {str(path).replace("\\", "/").strip() for path in expected_asset_paths}
    if not expected:
        return {"verified": True, "checked": 0, "assets": [], "packageBytesMatch": True, "rewrittenOnImport": []}
    roots = embedded_package_roots(expected)
    if isinstance(package_path, PackageReadback):
        source_assets = package_path.current_assets()
    else:
        with tool_interval("importSourceRead"), Path(package_path).open("rb") as source:
            source_assets = package_assets(source, expected)

    with tool_interval("importDiskReadback"):
        return _verify_import_targets(project_path, expected, roots, source_assets, completed_guids,
                                      capture_regular_file, capture_directory)


def _verify_import_targets(project_path, expected, roots, source_assets, completed_guids,
                           capture_regular_file, capture_directory):
    missing = sorted(expected - source_assets.keys())
    if missing:
        raise RuntimeError(f"UnityPackage content readback is incomplete for: {missing}")
    project_root = Path(project_path).expanduser().resolve()
    checked: list[dict[str, Any]] = []
    rewritten: list[str] = []
    for asset_path, record in source_assets.items():
        package_sha256 = record.get("assetSha256")
        if package_sha256 is None and not record.get("folderAsset") and asset_path not in roots:
            raise RuntimeError(f"UnityPackage asset payload is missing for file {asset_path}.")
        if not is_import_destination(asset_path, roots):
            raise RuntimeError(f"UnityPackage content readback target escaped approved asset roots: {asset_path}")
        target = project_root / asset_path
        if target.resolve() != target:
            raise RuntimeError(f"UnityPackage content readback target crossed a filesystem link: {asset_path}")
        if completed_guids is not None:
            # Shared folders retain their project GUID. Their Core and disk identities must agree.
            if package_sha256 is not None or asset_path in roots:
                source_guid = record.get("guid", record["group"] if asset_path in roots else "")
                if not source_guid or source_guid != completed_guids.get(asset_path):
                    raise RuntimeError(f"Imported asset GUID differs from the package: {asset_path}")
            metadata = Path(f"{target}.meta")
            if asset_path not in roots or os.path.lexists(metadata):
                if metadata.resolve() != metadata or not metadata.is_file():
                    raise RuntimeError(f"Imported asset metadata is missing or linked: {asset_path}")
                with metadata.open("rb") as handle:
                    guid = import_meta_guid(handle.read(32768))
                if guid != completed_guids[asset_path]:
                    raise RuntimeError(f"Persisted asset GUID differs from Unity: {asset_path}")
        if package_sha256 is None:
            if capture_directory is None:
                raise RuntimeError(f"Folder readback helper is unavailable for {asset_path}.")
            capture_directory(target, label=f"Imported folder readback {asset_path}")
            checked.append({"assetPath": asset_path, "kind": "folder"})
            continue
        _, target_sha256 = capture_regular_file(target, label=f"Imported asset readback {asset_path}")
        if target_sha256 != package_sha256:
            if completed_guids is None:
                raise RuntimeError(
                    f"Imported asset content readback mismatch for {asset_path}: "
                    f"package={package_sha256}, target={target_sha256}"
                )
            rewritten.append(asset_path)
        checked.append({"assetPath": asset_path, "kind": "file", "packageSha256": package_sha256, "targetSha256": target_sha256})
    return {"verified": True, "checked": len(checked), "assets": checked, "packageBytesMatch": not rewritten,
            "rewrittenOnImport": rewritten}


def classify_prepared_outfit_import_risk(arguments: dict[str, Any]) -> str:
    """Upgrade only prepared imports with concrete high-risk effects."""

    try:
        evidence = prepared_evidence(arguments)
    except (TypeError, ValueError):
        return "high"
    if not isinstance(evidence, dict):
        return "high"
    plan = evidence.get("plan")
    if not isinstance(plan, dict) or str(evidence.get("kind") or "") != "unitypackage_import":
        return "high"
    facts = plan.get("riskFacts")
    if not isinstance(facts, dict) or facts.get("schema") != "vrcforge.outfit_import_risk_facts.v1":
        return "high"
    try:
        medium_contract = (
            facts.get("pathnameEvidenceComplete") is True
            and int(facts.get("unsafePathnameCount") or 0) == 0
            and int(facts.get("projectSettingsPathCount") or 0) == 0
            and int(facts.get("packagesPathCount") or 0) == 0
            and int(facts.get("unsupportedProjectPathCount") or 0) == 0
            and facts.get("targetAbsenceChecked") is True
            and int(facts.get("existingTargetPathCount") or 0) == 0
            and facts.get("deleteRequested") is False
            and int(facts.get("importQueueCount") or 0) == 1
            and facts.get("automaticCodeExecutionPlanned") is False
            and facts.get("mediumEligible") is True
            and facts.get("recommendedRiskLevel") == "medium"
            and facts.get("reasonCodes") == []
        )
    except (TypeError, ValueError):
        return "high"
    return "medium" if medium_contract else "high"


def prepared_outfit_import_manual_confirmation_reason(
    arguments: dict[str, Any],
    preview: Any,
) -> str:
    """Explain concrete high-risk import effects without treating read sources as writes."""

    plan = preview.get("plan") if isinstance(preview, dict) else None
    if not isinstance(plan, dict):
        try:
            evidence = prepared_evidence(arguments)
        except (TypeError, ValueError):
            evidence = None
        plan = evidence.get("plan") if isinstance(evidence, dict) else None
    facts = plan.get("riskFacts") if isinstance(plan, dict) else None
    if not isinstance(facts, dict):
        return "The UnityPackage import risk evidence is incomplete and requires user confirmation."

    reasons: list[str] = []
    existing_count = int(facts.get("existingTargetPathCount") or 0)
    if existing_count:
        reasons.append(f"affect {existing_count} existing Unity paths or metadata")
    unsafe_count = int(facts.get("unsafePathnameCount") or 0)
    if unsafe_count:
        reasons.append(f"contains {unsafe_count} unsafe package paths")
    project_settings_count = int(facts.get("projectSettingsPathCount") or 0)
    if project_settings_count:
        reasons.append(f"writes {project_settings_count} ProjectSettings paths")
    packages_count = int(facts.get("packagesPathCount") or 0)
    if packages_count:
        reasons.append(f"writes {packages_count} Packages paths")
    unsupported_count = int(facts.get("unsupportedProjectPathCount") or 0)
    if unsupported_count:
        reasons.append(f"writes {unsupported_count} unsupported project paths")
    if facts.get("deleteRequested") is True:
        reasons.append("requests deletion")
    if facts.get("automaticCodeExecutionPlanned") is True:
        reasons.append("plans automatic code execution")
    if not reasons:
        return ""
    return "This UnityPackage import would " + "; ".join(reasons) + "."


@dataclass(frozen=True, slots=True)
class PreparedOutfitImportPreparerPorts:
    plan_outfit_import: Callable[[dict[str, Any]], dict[str, Any]]
    plan_error_type: type[BaseException]
    map_plan_error: Callable[[BaseException], Exception]
    resolve_project_root: Callable[[dict[str, Any], dict[str, Any]], Path]
    capture_project_identity: Callable[[Path], dict[str, Any]]
    capture_regular_file: Callable[
        [Path, str], tuple[dict[str, Any], str]
    ]
    capture_directory: Callable[[Path, str], dict[str, Any]]
    prepare_loose_import: Callable[..., dict[str, Any]]
    prepare_zip_member: Callable[..., dict[str, Any]]
    normalize_archive_name: Callable[[str], str]
    digest: Callable[[Any], str]
    ensure_dict: Callable[[Any, str], dict[str, Any]]
    nonce_hex: Callable[[int], str]
    temp_parent: Path


class PreparedOutfitImportPreparer:
    """Seal one outfit-import plan without owning any live Unity capability."""

    def __init__(self, ports: PreparedOutfitImportPreparerPorts) -> None:
        self._ports = ports

    def _path_identity(self, path: Path, label: str) -> dict[str, Any]:
        from prepared_file_imports import capture_file_identity
        return {"path": capture_file_identity(path.expanduser(), label=label)["path"]}

    @staticmethod
    def _expected_asset_paths(plan_payload: dict[str, Any]) -> list[str]:
        paths: list[str] = []
        seen: set[str] = set()
        inventory = plan_payload.get("expectedAssetPaths") or []
        roots = embedded_package_roots(inventory)
        for raw_path in inventory:
            asset_path = str(raw_path or "").replace("\\", "/").strip()
            if not is_import_destination(asset_path, roots):
                raise RuntimeError("Prepared outfit expected asset path is invalid.")
            folded = asset_path.casefold()
            if folded in seen:
                raise RuntimeError(
                    "Prepared outfit expected asset paths contain a duplicate."
                )
            seen.add(folded)
            paths.append(asset_path)
        return paths

    def _temp_parent(self) -> Path:
        path = self._ports.temp_parent
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _unitypackage_queue(
        self, plan_payload: dict[str, Any]
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        source = self._ports.ensure_dict(
            plan_payload.get("source"), "outfit import source"
        )
        raw_queue = source.get("importQueue")
        if not isinstance(raw_queue, list) or not raw_queue:
            dependency = (
                plan_payload.get("dependencyPreflight")
                if isinstance(plan_payload.get("dependencyPreflight"), dict)
                else {}
            )
            package_order = (
                dependency.get("packageOrder")
                if isinstance(dependency.get("packageOrder"), dict)
                else {}
            )
            raw_queue = (
                package_order.get("importQueue")
                if isinstance(package_order.get("importQueue"), list)
                else []
            )
        if not raw_queue:
            raw_queue = [
                {
                    "path": source.get("actualPackagePath") or source.get("path"),
                    "role": "target",
                    "order": 1,
                    "expectedAssetPaths": plan_payload.get("expectedAssetPaths"),
                    "expectedAssetPathsComplete": plan_payload.get("expectedAssetPathsComplete") is True,
                }
            ]
        queue: list[dict[str, Any]] = []
        materializations: list[dict[str, Any]] = []
        temp_parent = self._temp_parent()
        for index, raw in enumerate(raw_queue, start=1):
            if not isinstance(raw, dict):
                raise RuntimeError("Prepared outfit import queue item is invalid.")
            source_type = str(raw.get("sourceType") or "").strip().lower()
            materialization_index: int | None = None
            folder_root_identity: dict[str, Any] | None = None
            if source_type == "zip":
                source = self._ports.ensure_dict(
                    plan_payload.get("source"), "outfit import source"
                )
                container_value = str(
                    raw.get("containerPath") or source.get("path") or ""
                ).strip()
                container_path = Path(
                    os.path.abspath(Path(container_value).expanduser())
                )
                entry_path = self._ports.normalize_archive_name(
                    str(raw.get("path") or "")
                )
                target_name = (
                    f"prepared-{self._ports.nonce_hex(16)}-{index:04d}.unitypackage"
                )
                try:
                    materialization = self._ports.prepare_zip_member(
                        source=container_path,
                        temp_parent=temp_parent,
                        selected_members=[
                            {"path": entry_path, "targetName": target_name}
                        ],
                        package_source=raw.get("packageSource"),
                    )
                except ValueError as exc:
                    raise RuntimeError(str(exc)) from exc
                selected = self._ports.ensure_dict(
                    materialization["selected"][0],
                    "prepared nested UnityPackage",
                )
                materialization_index = len(materializations)
                materializations.append(materialization)
                identity = {
                    "path": str(temp_parent / target_name),
                }
            else:
                raw_path = str(raw.get("actualPackagePath") or "").strip()
                if not raw_path and source_type == "folder":
                    source = self._ports.ensure_dict(
                        plan_payload.get("source"), "outfit import source"
                    )
                    source_root = Path(
                        os.path.abspath(
                            Path(str(source.get("path") or "")).expanduser()
                        )
                    )
                    try:
                        folder_root_identity = self._ports.capture_directory(
                            source_root, "Prepared outfit source folder"
                        )
                    except ValueError as exc:
                        raise RuntimeError(str(exc)) from exc
                    relative = PurePosixPath(
                        self._ports.normalize_archive_name(str(raw.get("path") or ""))
                    )
                    if relative.is_absolute() or any(
                        part in {"", ".", ".."} for part in relative.parts
                    ):
                        raise RuntimeError(
                            "Prepared outfit folder queue path is unsafe."
                        )
                    path = source_root.joinpath(*relative.parts)
                else:
                    raw_path = raw_path or str(raw.get("path") or "").strip()
                    path = Path(os.path.abspath(Path(raw_path).expanduser()))
                if path.suffix.lower() != ".unitypackage":
                    raise RuntimeError(
                        f"Prepared outfit import queue item is not a UnityPackage: {path}"
                    )
                identity = self._path_identity(
                    path, "Prepared outfit UnityPackage"
                )
            queue.append(
                {
                    "order": int(raw.get("order") or index),
                    "role": str(raw.get("role") or "target"),
                    "identity": identity,
                    "expectedAssetPaths": raw.get("expectedAssetPaths"),
                    "expectedAssetPathsComplete": raw.get("expectedAssetPathsComplete") is True,
                    "packageSource": raw.get("packageSource"),
                    "folderAssetPaths": raw.get("folderAssetPaths"),
                    "archiveTarBytes": raw.get("archiveTarBytes"),
                    "materializationIndex": materialization_index,
                    "folderRootIdentity": folder_root_identity,
                }
            )
        queue.sort(key=lambda item: item["order"])
        if len({item["order"] for item in queue}) != len(queue):
            raise RuntimeError(
                "Prepared outfit import queue has duplicate order values."
            )
        return queue, materializations

    def prepare(
        self, arguments: dict[str, Any], preview: Any
    ) -> tuple[dict[str, Any], Any]:
        if PREPARED_UNITY_EXECUTION_ARGUMENT_KEY in arguments:
            raise RuntimeError(
                "Caller may not provide the reserved prepared Unity execution key."
            )
        try:
            plan = self._ports.plan_outfit_import(arguments)
        except self._ports.plan_error_type as exc:
            raise self._ports.map_plan_error(exc) from exc
        plan_payload = self._ports.ensure_dict(
            plan.get("plan"), "outfit import plan"
        )
        if not plan_payload.get("readyToApply"):
            dependency = (
                plan_payload.get("dependencyPreflight")
                if isinstance(plan_payload.get("dependencyPreflight"), dict)
                else {}
            )
            blocking_messages = [
                str(entry.get("message") or "").strip()
                for entry in dependency.get("entries") or []
                if isinstance(entry, dict)
                and entry.get("blockingBeforeImport")
                and str(entry.get("status") or "") == "missing"
                and str(entry.get("message") or "").strip()
            ]
            plan_warnings = [
                str(item).strip()
                for item in plan_payload.get("warnings") or []
                if isinstance(item, str) and item.strip()
            ]
            details = list(dict.fromkeys([*blocking_messages, *plan_warnings]))
            source = plan_payload.get("source") if isinstance(plan_payload.get("source"), dict) else {}
            queued_packages = source.get("importQueue") if isinstance(source.get("importQueue"), list) else []
            inventory_incomplete = (
                plan_payload.get("expectedAssetPathsComplete") is False
                or any(
                    isinstance(item, dict) and item.get("expectedAssetPathsComplete") is False
                    for item in queued_packages
                )
            )
            corrections = []
            if inventory_incomplete:
                corrections.append(
                    "Re-export or replace the UnityPackage so every file GUID has its /asset payload "
                    "(folder entries must be marked folderAsset: yes), then rerun vrcforge_plan_outfit_import."
                )
            if blocking_messages:
                corrections.append(
                    "Resolve the listed blocking dependencies, then rerun vrcforge_plan_outfit_import."
                )
            if not corrections:
                corrections.append(
                    "Resolve the plan details above, then rerun vrcforge_plan_outfit_import."
                )
            detail = "; ".join(details) or "The plan did not provide ready-to-apply evidence."
            receipt = {key: plan[key] for key in ("facts", "decision", "fullOutputPath", "archiveError") if key in plan}
            if not receipt:
                receipt = diagnostic_receipt({"messages": details}, {"readyToApply": False})
            raise AgentGatewayError(
                f"Outfit import plan is not ready to apply. Details: {detail} Next: {' '.join(corrections)}",
                tool="vrcforge_import_outfit_package", operation_kind="write",
                failure_phase="request_preparer", failure_layer="write_request_preparation",
                mutation_started=False, committed=False, commit_state="not_started", details=receipt,
            )
        kind = str(plan_payload.get("kind") or "")
        project_root = self._ports.resolve_project_root(arguments, plan_payload)
        project_identity = self._ports.capture_project_identity(project_root)
        if kind == "loose_prefab_copy":
            source = self._ports.ensure_dict(
                plan_payload.get("source"), "outfit import source"
            )
            try:
                loose_plan = self._ports.prepare_loose_import(
                    source_root=Path(str(source.get("path") or "")),
                    single_file=source.get("type") == "file",
                    project_root=project_root,
                    target_folder=str(
                        plan_payload.get("targetFolder")
                        or "Assets/VRCForge/ImportedOutfits"
                    ),
                )
            except ValueError as exc:
                raise RuntimeError(str(exc)) from exc
            plan_payload = {**plan_payload, "targetFolder": loose_plan["targetFolder"]}
            plan_payload.pop("riskFacts", None)
            plan_payload.update(loose_outfit_inventory(
                loose_plan["targetFolder"], [item["relativePath"] for item in loose_plan["files"]], complete=True,
                target_absence_checked=True,
            ))
            refresh = loose_outfit_refresh_arguments(
                project_identity["projectPath"], loose_plan, arguments.get("avatarTexturePaths"),
            )
            if "avatarTextureAssets" in refresh:
                plan_payload = {**plan_payload, "avatarTextureAssets": refresh["avatarTextureAssets"]}
            calls: list[PreparedImportCall] = [("vrc_refresh_asset_database", refresh)]
            evidence = {
                "kind": kind,
                "plan": plan_payload,
                "projectIdentity": project_identity,
                "loosePlan": loose_plan,
            }
            return install_prepared_calls(arguments, calls, evidence), {
                "ok": True,
                "plan": plan_payload,
                "preparedFileCount": len(loose_plan["files"]),
                "importSummary": prepared_import_summary(plan_payload),
            }
        if kind not in {"unitypackage_import", "unitypackage_import_sequence"}:
            raise RuntimeError(
                f"Unsupported prepared outfit import branch: {kind or 'unknown'}"
            )
        if plan_payload.get("expectedAssetPathsComplete") is not True:
            raise RuntimeError(
                "Prepared UnityPackage import requires complete exact imported asset paths before approval; inspect the selected package for its asset paths."
            )
        expected_asset_paths = self._expected_asset_paths(plan_payload)
        if not expected_asset_paths:
            raise RuntimeError(
                "Prepared UnityPackage import requires at least one exact imported asset path so file creation can be verified."
            )
        queue, materializations = self._unitypackage_queue(plan_payload)
        target_indexes = [
            index for index, item in enumerate(queue) if item["role"] == "target"
        ]
        if len(target_indexes) != 1:
            raise RuntimeError(
                "Prepared outfit import queue must contain exactly one target package."
            )
        for item in queue:
            if item.get("expectedAssetPathsComplete") is not True:
                raise RuntimeError(
                    "Prepared UnityPackage import requires a complete exact asset inventory for every queued package before approval."
                )
            item["expectedAssetPaths"] = self._expected_asset_paths(
                {"expectedAssetPaths": item.get("expectedAssetPaths")}
            )
            if not item["expectedAssetPaths"]:
                raise RuntimeError(
                    "Prepared UnityPackage import requires at least one exact Assets path for every queued package so each import can be verified."
                )
        calls = [
            (
                "vrc_import_unitypackage",
                {
                    "projectPath": project_identity["projectPath"],
                    "unityPackagePath": item["identity"]["path"],
                    "expectedAssetPaths": item["expectedAssetPaths"],
                    "interactive": False,
                    **direct_unitypackage_preview(item),
                },
            )
            for index, item in enumerate(queue)
        ]
        calls.append(
            (
                "vrc_refresh_asset_database",
                {
                    "projectPath": project_identity["projectPath"],
                    "resolvePackages": False,
                    "packageResolveTimeoutSeconds": 120,
                },
            )
        )
        evidence = {
            "kind": kind,
            "plan": plan_payload,
            "projectIdentity": project_identity,
            "queue": queue,
            "materializations": materializations,
            "expectedAssetPaths": expected_asset_paths,
            "targetIndex": target_indexes[0],
        }
        return install_prepared_calls(arguments, calls, evidence), {
            "ok": True,
            "plan": plan_payload,
            "preparedQueueCount": len(queue),
            "importSummary": prepared_import_summary(plan_payload, queue),
        }


@dataclass(frozen=True, slots=True)
class PreparedOutfitImportApprovedWritePorts:
    digest: Callable[[Any], str]
    verify_project_identity: Callable[[dict[str, Any]], Path]
    require_evidence: Callable[[Any, Any, str], None]
    execute_loose_import: Callable[[dict[str, Any]], dict[str, Any]]
    execute_zip_member: Callable[[dict[str, Any]], dict[str, Any]]
    cleanup_zip_member: Callable[[dict[str, Any]], str]
    verify_regular_file: Callable[[dict[str, Any], str, str], Path]
    verify_directory: Callable[[dict[str, Any], str], Path]
    load_settings: Callable[[dict[str, Any]], Any]
    start_import: Callable[[Any, dict[str, Any]], dict[str, Any]]
    poll_import: Callable[[Any, str], dict[str, Any]]
    refresh_assets: Callable[[Any, dict[str, Any], Callable | None], dict[str, Any]]
    monotonic: Callable[[], float]
    sleep: Callable[[float], None]
    timeout_seconds: Callable[[], float]
    poll_seconds: Callable[[], float]
    log: Callable[[str, str, str, dict[str, Any]], None]
    map_error: Callable[[Exception], Exception]
    handled_errors: tuple[type[BaseException], ...]
    verify_imported_asset_content: Callable[[str | Path | PackageReadback, str | Path, dict[str, str]], dict[str, Any]] | None = None
    read_model_renderers: Callable[[Any, str, int], dict[str, Any]] | None = None
    supports_avatar_texture_refresh: Callable[[Any], bool] | None = None


class PreparedOutfitImportApprovedWriteService:
    """Execute only approval-sealed import, poll, refresh and owned cleanup steps."""

    def __init__(self, ports: PreparedOutfitImportApprovedWritePorts) -> None:
        self._ports = ports

    def _verify_loose_model(self, settings: Any, path: str) -> dict[str, Any]:
        read_renderers = self._ports.read_model_renderers
        if read_renderers is None:
            raise RuntimeError("Unity model readback is unavailable.")
        offset = 0
        while True:
            model = read_renderers(settings, path, offset)
            listing = model.get("rendererMaterialListing")
            if model.get("ok") is False or model.get("assetPath") != path or not isinstance(listing, dict):
                return {"verified": False, "assetPath": path, "code": "fbx_model_readback_unavailable",
                        "error": model.get("error") or "Unity did not return renderer readback for the imported FBX."}
            renderers = listing.get("renderers")
            if (not isinstance(renderers, list) or listing.get("offset") != offset
                    or any(not isinstance(renderer, dict) for renderer in renderers)):
                raise RuntimeError("Unity returned an invalid FBX renderer page.")
            for renderer in renderers:
                mesh = renderer.get("mesh")
                if (isinstance(mesh, dict) and mesh.get("assetPath") == path
                        and mesh.get("localFileId") not in (None, "", "0", 0)):
                    return {"verified": True, "assetPath": path, "rendererPath": renderer.get("relativePath"),
                            "meshLocalFileId": mesh["localFileId"]}
            if listing.get("truncated") is False:
                return {"verified": False, "assetPath": path, "code": "fbx_model_has_no_renderable_mesh",
                        "error": "The FBX was copied, but Unity did not import a Mesh used by any renderer."}
            next_offset = listing.get("nextOffset")
            if type(next_offset) is not int or not offset < next_offset <= 4096:
                raise RuntimeError("Unity returned an invalid FBX renderer continuation.")
            offset = next_offset

    @staticmethod
    def _asset_receipts(
        payload: dict[str, Any], expected_asset_paths: list[str]
    ) -> list[dict[str, str]]:
        raw_receipts = payload.get("expectedAssets")
        if not isinstance(raw_receipts, list) or len(raw_receipts) != len(
            expected_asset_paths
        ):
            raise RuntimeError(
                "Unity Core expected-asset receipt count did not match approval."
            )
        receipts: list[dict[str, str]] = []
        for expected_path, raw_receipt in zip(
            expected_asset_paths, raw_receipts, strict=True
        ):
            if not isinstance(raw_receipt, dict):
                raise RuntimeError("Unity Core expected-asset receipt is invalid.")
            asset_path = str(raw_receipt.get("assetPath") or "").replace(
                "\\", "/"
            )
            guid = str(raw_receipt.get("guid") or "").strip().lower()
            asset_type = str(raw_receipt.get("assetType") or "").strip()
            if (
                asset_path != expected_path
                or len(guid) != 32
                or any(character not in "0123456789abcdef" for character in guid)
                or not asset_type
            ):
                raise RuntimeError(
                    "Unity Core expected-asset readback did not match approval."
                )
            receipts.append(
                {"assetPath": asset_path, "guid": guid, "assetType": asset_type}
            )
        return receipts

    @staticmethod
    def _job_receipt(
        payload: dict[str, Any],
        project_identity: dict[str, Any],
        identity: dict[str, Any],
        expected_asset_paths: list[str],
    ) -> str:
        job_id = str(payload.get("jobId") or "").strip().lower()
        if len(job_id) != 32 or any(
            character not in "0123456789abcdef" for character in job_id
        ):
            raise RuntimeError("Unity Core import job receipt is invalid.")
        terminal_receipt = payload.get("pending") is False or str(
            payload.get("status") or ""
        ).strip().casefold() in {"completed", "done"}
        if terminal_receipt:
            receipt_committed = payload.get("committed")
            receipt_commit_state = str(payload.get("commitState") or "").strip().casefold()
            if receipt_committed is not None and receipt_committed is not True:
                raise RuntimeError("Unity Core import receipt has conflicting commit facts.")
            if receipt_commit_state and receipt_commit_state not in {"complete", "committed"}:
                raise RuntimeError("Unity Core import receipt has conflicting commit facts.")
            if receipt_committed is True and receipt_commit_state not in {"complete", "committed"}:
                raise RuntimeError("Unity Core import receipt has incomplete commit facts.")
        if (
            str(payload.get("projectPath") or "").replace("\\", "/")
            != str(project_identity["projectPath"]).replace("\\", "/")
            or str(payload.get("unityPackagePath") or "").replace("\\", "/")
            != str(identity["path"]).replace("\\", "/")
        ):
            raise RuntimeError(
                "Unity Core import receipt project/path did not match the prepared call."
            )
        raw_paths = payload.get("expectedAssetPaths")
        if not isinstance(raw_paths, list) or [
            str(path).replace("\\", "/") for path in raw_paths
        ] != expected_asset_paths:
            raise RuntimeError(
                "Unity Core import receipt asset paths did not match approval."
            )
        return job_id

    @staticmethod
    def _unity_job_state(payload: dict[str, Any]) -> dict[str, Any]:
        return {
            key: payload.get(key)
            for key in (
                "jobId",
                "status",
                "mutationStarted",
                "startedForThisJob",
                "restoredAfterDomainReload",
                "expectedAssetCount",
                "importCompletedObserved",
                "importCompletedObservedUtc",
                "importCompletionEvidence",
                "readbackFailurePath",
                "readbackFailureCode",
                "readbackFailureReason",
                "facts",
                "decision",
                "fullOutputPath",
                "archiveError",
                "readbackAttemptedUtc",
                "selectedItemsEvidence",
            )
            if payload.get(key) is not None
        }

    @staticmethod
    def _verify_medium_import_targets_remain_absent(
        project_root: Path,
        plan_payload: dict[str, Any],
        expected_asset_paths: list[str],
    ) -> None:
        facts = plan_payload.get("riskFacts")
        if not isinstance(facts, dict) or facts.get("mediumEligible") is not True:
            return
        for asset_path in expected_asset_paths:
            target = project_root.joinpath(*asset_path.split("/"))
            if os.path.lexists(target) or os.path.lexists(f"{target}.meta"):
                raise RuntimeError(
                    f"Prepared medium-risk import target now exists: {asset_path}"
                )

    def _wait_for_job(
        self, settings: Any, initial_payload: dict[str, Any]
    ) -> dict[str, Any]:
        job_id = str(initial_payload.get("jobId") or "").strip().lower()
        if len(job_id) != 32 or any(
            character not in "0123456789abcdef" for character in job_id
        ):
            raise RuntimeError("Unity Core import job id is invalid.")
        poll_settings = copy.copy(settings)
        try:
            poll_settings.unity_mcp_timeout_seconds = min(
                int(getattr(settings, "unity_mcp_timeout_seconds", 30) or 30), 8
            )
        except Exception:  # noqa: BLE001 - minimal settings fakes are supported.
            pass
        deadline = self._ports.monotonic() + self._ports.timeout_seconds()
        next_read = {"tool": "vrcforge_get_unitypackage_import_status",
                     "arguments": {"projectPath": initial_payload["projectPath"], "jobId": job_id}}
        payload = initial_payload
        last_poll_error = None
        while payload.get("pending") is True and self._ports.monotonic() < deadline:
            self._ports.sleep(
                min(
                    self._ports.poll_seconds(),
                    max(0.0, deadline - self._ports.monotonic()),
                )
            )
            if self._ports.monotonic() >= deadline:
                break
            try:
                with included_cost("importReadback"):
                    observed = self._ports.poll_import(poll_settings, job_id)
                require_matching_observation(initial_payload, observed)
                if observed.get("unityJobState") is not None:
                    require_matching_observation(initial_payload, observed["unityJobState"])
                payload = observed
            except self._ports.handled_errors as exc:
                cause = getattr(exc, "cause_code", "")
                # A blocking AssetDatabase import can delay a read-only poll.
                # Keep reading the original job within the existing wait budget.
                if cause == "unity_core_timeout" or (
                    cause in {"unity_core_starting", "unity_core_unavailable", "unity_core_connection_failed"}
                    and getattr(exc, "retryable", False)
                ):
                    last_poll_error = exc
                    continue
                last_poll_error = exc
                break
            last_poll_error = None
        if payload.get("pending") is True or payload.get("status") == "unavailable":
            unavailable = payload.get("status") == "unavailable"
            failed = last_poll_error is not None and self._ports.monotonic() < deadline
            status = "unavailable" if unavailable else "transport_error" if failed else "timeout"
            reason = payload.get("reason") if unavailable else str(last_poll_error or "polling timeout")
            error = f"Import job {job_id} was already submitted. Its outcome remains unknown: {reason}"
            return {
                "ok": False, "failureLayer": "unity_core_job_polling", "pending": not unavailable,
                "status": status, "jobId": job_id,
                "mutationStarted": payload.get("mutationStarted", initial_payload.get("mutationStarted")),
                "committed": payload.get("committed"), "commitState": "unknown",
                "checkpointRecoveryRequired": True, "safeToRetry": False, "requestMayHaveCommitted": True,
                "unityJobState": self._unity_job_state(initial_payload if unavailable else payload),
                "nextAction": next_read, "next": {"action": "call_tool", **next_read},
                "what": "The submitted import's status could not be observed.", "why": error, "error": error,
                **({"errorCode": reason} if unavailable else {}),
                **({"errorCode": getattr(last_poll_error, "cause_code", "") or "unity_core_job_polling_transport_error",
                    "retryable": bool(getattr(last_poll_error, "retryable", False))} if failed else {}),
                **(_core_failure_diagnostics(last_poll_error) if last_poll_error is not None else {}),
            }
        if payload.get("pending") is False and payload.get("status") in {"completed", "error"}:
            _journal_import_progress(jobTerminal=payload)
        if payload.get("pending") is not False:
            return {**payload, "ok": False, "commitState": "unknown", "checkpointRecoveryRequired": True,
                    "nextAction": next_read, "safeToRetry": False, "requestMayHaveCommitted": True,
                    "error": payload.get("error") or "No terminal import receipt was observed."}
        if payload.get("reason") == COMPLETED_IMPORT_READBACK_FAILED:
            return {
                **payload,
                "errorCode": payload["reason"],
                "what": (payload.get("decision") or {}).get("summary") or
                        payload.get("readbackFailureReason") or "Unity completed the package import callback, but asset verification failed.",
                "why": payload.get("readbackFailureReason") or COMPLETED_IMPORT_READBACK_FAILED,
                "nextAction": next_read,
                "next": {"action": "call_tool", **next_read},
                "safeToRetry": False,
            }
        return payload


    def execute(self, arguments: dict[str, Any]) -> dict[str, Any]:
        with ExitStack() as scope:
            result = self._execute(arguments, scope)
        if result.get("ok") is False:
            if result.get("temporaryCleanupRequired"):
                route = "Inspect the reported temporary cleanup failure and release the temporary source once its consumer has finished."
            elif result.get("commitState") == "not_started":
                route = "Correct the reported preflight issue and prepare a new import plan for the same source and project."
            else:
                route = "Inspect the import receipt and the affected project paths before deciding on recovery. Do not resubmit the import."
            result.update(failure_guidance([result], what="The import did not complete cleanly.",
                why=result["error"], default_next=instruction(route)))
        return result

    def _execute(self, arguments: dict[str, Any], scope: ExitStack) -> dict[str, Any]:
        imports: list[dict[str, Any]] = []
        write_started = False
        import_readback_pending = False
        failure_layer = "prepared_evidence_validation"
        loose_copied: dict[str, Any] | None = None
        materialization_receipts: list[dict[str, Any]] = []

        def cleanup_materializations() -> str:
            errors: list[str] = []
            for receipt in reversed(materialization_receipts):
                error = self._ports.cleanup_zip_member(receipt)
                if error:
                    errors.append(error)
            materialization_receipts.clear()
            return "; ".join(errors)

        try:
            evidence = prepared_evidence(arguments)
            if not isinstance(evidence, dict):
                raise RuntimeError("Prepared outfit import evidence is invalid.")
            kind = str(evidence.get("kind") or "")
            if kind not in {
                "unitypackage_import",
                "unitypackage_import_sequence",
                "loose_prefab_copy",
            }:
                raise RuntimeError("Prepared outfit import branch is invalid.")
            plan_payload = evidence.get("plan")
            if not isinstance(plan_payload, dict):
                raise RuntimeError("Prepared outfit import plan evidence is invalid.")
            project_identity = evidence.get("projectIdentity")
            if kind == "loose_prefab_copy":
                if not isinstance(project_identity, dict):
                    raise RuntimeError(
                        "Prepared loose outfit project identity is invalid."
                    )
                failure_layer = "project_identity_verification"
                project_root = self._ports.verify_project_identity(project_identity)
                loose_plan = evidence.get("loosePlan")
                if not isinstance(loose_plan, dict):
                    raise RuntimeError("Prepared loose outfit plan is missing.")
                failure_layer = "approved_call_validation"
                refresh_tool, refresh_arguments = prepared_call(arguments, 0)
                expected_refresh = loose_outfit_refresh_arguments(
                    project_identity["projectPath"], loose_plan, arguments.get("avatarTexturePaths"),
                )
                if refresh_tool != "vrc_refresh_asset_database":
                    raise RuntimeError("Prepared loose outfit refresh call is invalid.")
                self._ports.require_evidence(expected_refresh, refresh_arguments, "refresh arguments")
                settings = self._ports.load_settings(arguments)
                avatar_textures = expected_refresh.get("avatarTextureAssets", [])
                if avatar_textures:
                    failure_layer = "unity_avatar_texture_preflight"
                    supports_refresh = self._ports.supports_avatar_texture_refresh
                    if supports_refresh is None or not supports_refresh(settings):
                        raise RuntimeError("Install and load a Unity Core that supports avatar texture import readback.")
                    for path in avatar_textures:
                        metadata = project_root / (path + ".meta")
                        if metadata.exists() or metadata.is_symlink():
                            raise RuntimeError(f"Avatar texture destination metadata already exists: {path}.meta")
                failure_layer = "loose_asset_copy"
                loose_copied = self._ports.execute_loose_import(loose_plan)
                if loose_copied.get("ok") is False:
                    return {**loose_copied, "failureLayer": failure_layer, "kind": kind}
                write_started = True
                failure_layer = "project_identity_verification"
                self._ports.verify_project_identity(project_identity)
                settings.unity_mcp_timeout_seconds = max(
                    int(settings.unity_mcp_timeout_seconds or 30), 150
                )
                failure_layer = "unity_asset_database_refresh"
                try:
                    refresh = self._ports.refresh_assets(settings, refresh_arguments, None)
                finally:
                    loose_copied.update(_read_back_loose_outfit_files(project_root, loose_copied["copiedFiles"]))
                if loose_copied["notImportedFiles"]:
                    return {
                        **loose_copied,
                        "ok": False, "status": "partial", "failureLayer": "loose_asset_readback",
                        "commitState": "partial", "readbackVerified": False,
                        "checkpointRecoveryRequired": True, "kind": kind, "assetDatabaseRefresh": refresh,
                        "error": "Some loose outfit files could not be read back under Assets/.",
                    }
                if refresh.get("ok") is not True:
                    return {
                        **loose_copied,
                        "ok": False,
                        "failureLayer": "unity_asset_database_refresh",
                        "mutationStarted": True,
                        "committed": True,
                        "commitState": "partial",
                        "checkpointRecoveryRequired": True,
                        "kind": kind,
                        "assetDatabaseRefresh": refresh,
                        "nextAction": refresh.get("nextAction"),
                        "error": refresh.get("error")
                        or "Asset refresh failed after loose outfit import.",
                    }
                texture_readback = []
                if avatar_textures:
                    failure_layer = "unity_avatar_texture_readback"
                    after = refresh.get("after")
                    texture_readback = after.get("avatarTextureReadback") if isinstance(after, dict) else None
                    if (
                        not isinstance(texture_readback, list)
                        or len(texture_readback) != len(avatar_textures)
                        or any(
                            not isinstance(row, dict)
                            or not isinstance(row.get("assetPath"), str)
                            or not isinstance(row.get("mipmapEnabled"), bool)
                            or not isinstance(row.get("streamingMipmaps"), bool)
                            or type(row.get("mipmapCount")) is not int
                            or row["mipmapCount"] < 1
                            or ((row["mipmapEnabled"] or row["mipmapCount"] > 1) and not row["streamingMipmaps"])
                            for row in texture_readback
                        )
                        or {row["assetPath"] for row in texture_readback} != set(avatar_textures)
                    ):
                        raise RuntimeError("Unity did not verify mipmap streaming for the exact newly imported avatar textures.")
                write_started = False
                model_path = plan_payload.get("expectedRenderableModelPath")
                model_readback = None
                if model_path:
                    failure_layer = "unity_model_readback"
                    if model_path not in loose_copied.get("copiedFiles", []):
                        raise RuntimeError("The planned FBX was absent from the approved copy receipt.")
                    model_readback = self._verify_loose_model(settings, model_path)
                    if not model_readback["verified"]:
                        return {
                            **loose_copied,
                            "ok": False,
                            "failureLayer": failure_layer,
                            "commitState": "partial",
                            "checkpointRecoveryRequired": True,
                            "kind": kind,
                            "assetDatabaseRefresh": refresh,
                            "modelReadback": model_readback,
                            "errorCode": model_readback["code"],
                            "error": model_readback["error"],
                        }
                prefab_assets = [
                    str(path)
                    for path in loose_copied.get("copiedFiles") or []
                    if str(path).lower().endswith(".prefab")
                ]
                return {
                    "ok": True,
                    "kind": kind,
                    **loose_copied,
                    "importedPrefabCandidates": prefab_assets,
                    "assetDatabaseRefresh": refresh,
                    **({"avatarTextureReadback": texture_readback} if avatar_textures else {}),
                    **({"modelReadback": model_readback} if model_readback is not None else {}),
                }
            queue = evidence.get("queue")
            if (
                not isinstance(project_identity, dict)
                or not isinstance(queue, list)
                or not queue
            ):
                raise RuntimeError("Prepared outfit import evidence is incomplete.")
            calls = build_prepared_execution_plan(arguments)
            require_single_package(calls)
            if len(queue) != 1 or len(calls) != 2:
                raise ValueError("The approved package queue does not match its import and refresh.")
            failure_layer = "project_identity_verification"
            project_root = self._ports.verify_project_identity(project_identity)
            self._verify_medium_import_targets_remain_absent(
                project_root,
                plan_payload,
                list(evidence.get("expectedAssetPaths") or []),
            )
            materializations = evidence.get("materializations") or []
            if not isinstance(materializations, list):
                raise RuntimeError(
                    "Prepared outfit materialization evidence is invalid."
                )
            for facts in materializations:
                if not isinstance(facts, dict):
                    raise RuntimeError(
                        "Prepared outfit materialization item is invalid."
                    )
                failure_layer = "temporary_materialization"
                materialization_receipts.append(
                    self._ports.execute_zip_member(facts)
                )
                # Durable ownership must precede the first remote consumer.
                _journal_import_progress(materializations=materialization_receipts)
            settings = self._ports.load_settings(arguments)
            settings.unity_mcp_timeout_seconds = max(
                int(settings.unity_mcp_timeout_seconds or 30), 300
            )
            source_read = None
            for index, item in enumerate(queue):
                failure_layer = "project_identity_verification"
                self._ports.verify_project_identity(project_identity)
                identity = item.get("identity") if isinstance(item, dict) else None
                if not isinstance(identity, dict):
                    raise RuntimeError(
                        "Prepared outfit import queue identity is invalid."
                    )
                materialization_index = (
                    item.get("materializationIndex") if isinstance(item, dict) else None
                )
                try:
                    failure_layer = "prepared_source_verification"
                    if materialization_index is not None:
                        receipt = materialization_receipts[
                            int(materialization_index)
                        ]
                        owned = receipt.get("ownedFiles") if isinstance(receipt, dict) else None
                        if not isinstance(owned, list) or len(owned) != 1:
                            raise RuntimeError(
                                "Prepared nested UnityPackage receipt is invalid."
                            )
                        receipt_identity = owned[0]
                        if not isinstance(receipt_identity, dict):
                            raise RuntimeError(
                                "Prepared nested UnityPackage receipt is invalid."
                            )
                        if str(receipt_identity.get("path") or "") != str(identity.get("path") or ""):
                            raise RuntimeError("The materialized package path differs from the approved queue.")
                    else:
                        folder_identity = (
                            item.get("folderRootIdentity")
                            if isinstance(item, dict)
                            else None
                        )
                        if folder_identity is not None:
                            self._ports.verify_directory(
                                folder_identity,
                                "Prepared outfit source folder",
                            )
                except ValueError as exc:
                    raise RuntimeError(str(exc)) from exc
                tool_name, tool_arguments = calls[index]
                expected_asset_paths = item.get("expectedAssetPaths")
                if not isinstance(expected_asset_paths, list):
                    raise RuntimeError(
                        "Prepared outfit expected asset evidence is invalid."
                    )
                expected = {
                    "projectPath": project_identity["projectPath"],
                    "unityPackagePath": identity["path"],
                    "expectedAssetPaths": expected_asset_paths,
                    "interactive": False,
                    **direct_unitypackage_preview(item),
                }
                if tool_name != "vrc_import_unitypackage":
                    raise RuntimeError(
                        "Prepared outfit import Core call is invalid."
                    )
                failure_layer = "approved_call_validation"
                self._ports.require_evidence(
                    expected, {key: tool_arguments.get(key) for key in expected}, "Core arguments"
                )
                write_started = True
                failure_layer = "unity_core_transport"
                _journal_import_progress(activeImportIndex=index, importDispatched=True)
                with tool_interval("importSubmit"):
                    payload = self._ports.start_import(settings, tool_arguments)
                _journal_import_progress(jobReceipt=payload)
                import_readback_pending = (
                    payload.get("mutationStarted") is True
                    or payload.get("pending") is True
                )
                if payload.get("ok") is not True:
                    # Dispatch failure is not proof that the remote consumer
                    # stopped, and recovery still needs the exact source.
                    untouched = (payload.get("mutationStarted") is False and payload.get("committed") is False
                                 and payload.get("commitState") == "not_started")
                    error_code = payload.get("errorCode") or payload.get("code")
                    archive_preparation_failed = untouched and error_code == "unitypackage_archive_preparation_failed"
                    cleanup_error = cleanup_materializations() if untouched and not imports else ""
                    return {
                        "ok": False,
                        "failureLayer": "unitypackage_archive_preparation" if archive_preparation_failed else "unity_core_transport",
                        "mutationStarted": True if imports else (
                            payload.get("mutationStarted")
                            if isinstance(payload.get("mutationStarted"), bool)
                            else None
                        ),
                        "committed": bool(imports) or not untouched,
                        "commitState": "partial" if imports else ("not_started" if untouched else "unknown"),
                        "checkpointRecoveryRequired": bool(imports) or not untouched,
                        "kind": kind,
                        "unityImports": imports,
                        "unityJobState": payload.get("unityJobState")
                        or self._unity_job_state(payload),
                        "jobId": payload.get("jobId"),
                        "status": payload.get("status"),
                        "errorCode": error_code,
                        **{key: payload[key] for key in ("what", "why", "next", "rootCause", "diagnostics",
                                                         "facts", "decision", "fullOutputPath", "archiveError") if key in payload},
                        "nextAction": payload.get("nextAction"),
                        "requestMayHaveCommitted": payload.get(
                            "requestMayHaveCommitted"
                        ),
                        "safeToRetry": payload.get("safeToRetry"),
                        "temporaryCleanupError": cleanup_error or None,
                        "error": payload.get("error")
                        or "UnityPackage import failed after Core invocation.",
                    }
                failure_layer = "unity_core_receipt_validation"
                job_id = self._job_receipt(
                    payload, project_identity, identity, expected_asset_paths
                )
                if payload.get("pending") is True:
                    failure_layer = "unity_core_job_polling"
                    digest = (receipt_identity.get("sha256") if materialization_index is not None
                              else expected.get("expectedSha256"))
                    if digest and self._ports.verify_imported_asset_content is not None:
                        source_read = start_source_read(scope, identity["path"], expected_asset_paths, digest)
                    with job_wait("unityImport", job_id):
                        payload = self._wait_for_job(settings, payload)
                if (
                    payload.get("ok") is not True
                    or str(payload.get("status") or "") != "completed"
                ):
                    return {
                        "ok": False,
                        "failureLayer": str(
                            payload.get("failureLayer") or "unity_core_job_polling"
                        ),
                        "mutationStarted": payload.get("mutationStarted"),
                        "committed": payload.get("committed"),
                        "commitState": "unknown",
                        "checkpointRecoveryRequired": True,
                        "kind": kind,
                        "unityImports": imports,
                        "unityJobState": payload.get("unityJobState")
                        or self._unity_job_state(payload),
                        "jobId": payload.get("jobId"),
                        "status": payload.get("status"),
                        "errorCode": payload.get("errorCode"),
                        **{key: payload[key] for key in ("what", "why", "next", "failurePhase", "diagnostics",
                                                         "facts", "decision", "fullOutputPath", "archiveError") if key in payload},
                        "nextAction": payload.get("nextAction"),
                        "requestMayHaveCommitted": payload.get(
                            "requestMayHaveCommitted"
                        ),
                        "safeToRetry": payload.get("safeToRetry"),
                        "temporaryCleanupError": None,
                        "error": payload.get("error")
                        or payload.get("reason")
                        or "UnityPackage import did not complete.",
                    }
                failure_layer = "unity_core_receipt_validation"
                if str(payload.get("jobId") or "").strip().lower() != job_id:
                    raise RuntimeError(
                        "Unity Core import terminal job identity drifted."
                    )
                self._job_receipt(
                    payload, project_identity, identity, expected_asset_paths
                )
                asset_receipts = self._asset_receipts(
                    payload, expected_asset_paths
                )
                imports.append(
                    {
                        "ok": True,
                        "order": item["order"],
                        "role": item["role"],
                        "path": identity["path"],
                        "expectedAssets": asset_receipts,
                        "unityImport": payload,
                    }
                )
                import_readback_pending = False
                write_started = False
            failure_layer = "project_identity_verification"
            self._ports.verify_project_identity(project_identity)
            refresh_tool, refresh_arguments = calls[len(queue)]
            expected_refresh = {
                "projectPath": project_identity["projectPath"],
                "resolvePackages": False,
                "packageResolveTimeoutSeconds": 120,
            }
            if refresh_tool != "vrc_refresh_asset_database":
                raise RuntimeError(
                    "Prepared outfit import refresh call is invalid."
                )
            failure_layer = "approved_call_validation"
            self._ports.require_evidence(
                expected_refresh, refresh_arguments, "refresh arguments"
            )
            write_started = True
            nested_receipts_complete = bool(imports) and all(
                isinstance(item.get("unityImport"), dict)
                and item["unityImport"].get("committed") is True
                and str(item["unityImport"].get("commitState") or "").strip().casefold()
                in {"complete", "committed"}
                for item in imports
            )
            failure_layer = "unity_asset_database_refresh"
            _journal_import_progress(refreshRequested=True)
            with tool_interval("importRefresh"):
                refresh = self._ports.refresh_assets(settings, refresh_arguments, _journal_import_progress)
            if refresh.get("completionKnown") is True:
                _journal_import_progress(refreshTerminal={key: refresh.get(key) for key in (
                    "job_id", "tool", "projectPath", "ok", "status", "readbackState", "completionKnown",
                    "verificationWarning", "error",
                )})
            if refresh.get("ok") is not True:
                return {
                    "ok": False,
                    "failureLayer": "unity_asset_database_refresh",
                    "mutationStarted": True,
                    "committed": True,
                    "commitState": "partial",
                    "checkpointRecoveryRequired": True,
                    "kind": kind,
                        "completedImportJobIds": [item["unityImport"]["jobId"] for item in imports],
                    "unityImports": imports,
                    "assetDatabaseRefresh": refresh,
                    "temporaryCleanupError": None,
                    "nextAction": refresh.get("nextAction"),
                    "error": refresh.get("error")
                    or "Asset refresh failed after UnityPackage import.",
                }
            write_started = False
            failure_layer = "project_identity_verification"
            self._ports.verify_project_identity(project_identity)
            content_readback = None
            if nested_receipts_complete and self._ports.verify_imported_asset_content is not None:
                failure_layer = "unitypackage_content_readback"
                assets = []
                rewritten = []
                for item in imports:
                    job = item["unityImport"]
                    guids = {row["assetPath"]: row["guid"] for row in item["expectedAssets"]}
                    source = finish_source_read(source_read) if source_read else item["path"]
                    readback = self._ports.verify_imported_asset_content(source, str(project_root), guids)
                    if not isinstance(readback, dict) or readback.get("verified") is not True:
                        raise RuntimeError(f"UnityPackage content readback failed for job {job['jobId']}.")
                    if readback["rewrittenOnImport"] and not matched_completion(job):
                        raise RuntimeError(f"Imported bytes differ without a matching Unity completion event for job {job['jobId']}.")
                    assets.extend(readback["assets"])
                    rewritten.extend(readback["rewrittenOnImport"])
                content_readback = {"verified": True, "checked": len(assets), "assets": assets,
                                    "packageBytesMatch": not rewritten, "rewrittenOnImport": rewritten}
            if not nested_receipts_complete:
                return {
                    "ok": False,
                    "failureLayer": "unity_core_receipt_validation",
                    "mutationStarted": True,
                    "committed": True,
                    "commitState": "unknown",
                    "checkpointRecoveryRequired": True,
                    "kind": kind,
                    "unityImports": imports,
                    "assetDatabaseRefresh": refresh,
                    "contentReadback": content_readback,
                    "temporaryCleanupError": None,
                    "error": "Unity Core import completion facts were missing or contradictory.",
                }
            failure_layer = "temporary_cleanup"
            # The journal owner releases the source after committing recovery
            # state. A later checkpoint/approval failure can still need it.
            cleanup_error = cleanup_materializations() if _IMPORT_JOURNAL.get() is None else ""
            if cleanup_error:
                return {
                    "ok": False,
                    "failureLayer": "temporary_cleanup",
                    "mutationStarted": True,
                    "committed": True,
                    "commitState": "complete",
                    "checkpointRecoveryRequired": False,
                    "temporaryCleanupRequired": True,
                    "kind": kind,
                    "unityImports": imports,
                    "assetDatabaseRefresh": refresh,
                    "error": cleanup_error,
                }
            imported_assets = evidence.get("expectedAssetPaths") or []
            prefab_assets = [path for path in imported_assets if str(path).lower().endswith(".prefab")]
            material_assets = [path for path in imported_assets if str(path).lower().endswith(".mat")]
            texture_assets = [path for path in imported_assets if Path(path).suffix.lower() in TEXTURE_EXTENSIONS]
            return {
                "ok": True,
                # Every entry in ``imports`` has passed _job_receipt and the
                # content callback records byte differences separately from identity.
                # Keep the refresh transaction's own unknown commit facts
                # nested below; they must not erase the completed import receipt.
                "mutationStarted": True,
                "committed": True,
                "commitState": "complete",
                "commitStateKnown": True,
                "readbackVerified": True,
                "kind": kind,
                "unityImports": imports,
                "assetDatabaseRefresh": refresh,
                "importedPrefabCandidates": prefab_assets,
                "importedPrefabCount": len(prefab_assets),
                "importedMaterialCount": len(material_assets),
                "importedTextureCount": len(texture_assets),
                "importedMaterialAssets": material_assets,
                **({"contentReadback": content_readback} if content_readback is not None else {}),
            }
        except self._ports.handled_errors as exc:
            core_failure = _core_failure_diagnostics(exc)
            if next_action := core_failure.get("diagnostics", {}).get("nextAction"):
                core_failure["nextAction"] = next_action
            failed_call = core_failure.get("diagnostics", {}).get("sourceError", {})
            refresh_not_routed = (
                failure_layer == "unity_asset_database_refresh"
                and bool(imports)
                and failed_call.get("toolRoutingStarted") is False
                and failed_call.get("mutationStarted") is False
            )
            commit_uncertain = not refresh_not_routed and (
                import_readback_pending or (write_started and loose_copied is None)
            )
            cleanup_error = (
                "" if write_started or imports else cleanup_materializations()
            )
            self._ports.log(
                "error",
                "outfit",
                "Prepared outfit import failed.",
                {"error": str(exc)},
            )
            if write_started or imports or loose_copied is not None:
                lost_dispatch = failure_layer == "unity_core_transport" and not imports
                return {
                    "ok": False,
                    "failureLayer": failure_layer,
                    "mutationStarted": None if lost_dispatch else True,
                    "committed": None if lost_dispatch else True,
                    "commitState": "unknown" if commit_uncertain else "partial",
                    **({"safeToRetry": False, "requestMayHaveCommitted": True} if commit_uncertain else {}),
                    "checkpointRecoveryRequired": True,
                    "kind": str(locals().get("kind") or ""),
                    **({**loose_outfit_file_receipt(loose_copied["copiedFiles"], loose_copied["notImportedFiles"]),
                        "status": "partial"} if loose_copied is not None else {}),
                    **({"completedImportJobIds": [item["unityImport"]["jobId"] for item in imports]} if imports else {}),
                    **({"remainingRefresh": {"projectPath": project_identity["projectPath"],
                                             "importCount": len(queue),
                                             "materializationCount": len(materialization_receipts)}}
                       if refresh_not_routed and nested_receipts_complete else {}),
                    "unityImports": imports,
                    "temporaryCleanupError": cleanup_error or None,
                    "error": str(exc),
                    **core_failure,
                }
            return {
                "ok": False,
                "failureLayer": failure_layer,
                "mutationStarted": False,
                "committed": False,
                "commitState": "not_started",
                "checkpointRecoveryRequired": False,
                "temporaryCleanupRequired": bool(cleanup_error),
                "temporaryCleanupError": cleanup_error or None,
                "kind": str(locals().get("kind") or ""),
                **core_failure,
                "error": (
                    f"{exc}; temporary cleanup failed: {cleanup_error}"
                    if cleanup_error
                    else str(exc)
                ),
            }
