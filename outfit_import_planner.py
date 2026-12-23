from __future__ import annotations

import json
import os
import re
import zipfile
from collections.abc import Collection, Mapping
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from outfit_material_dependencies import installed_material_guids, prefab_material_references
from backend.unity.package_inventory import (
    UNITY_IMPORT_CODE_PAYLOAD_SUFFIXES, embedded_package_roots, import_diagnostics,
    import_target_facts, is_import_destination,
)
from outfit_package_inspector import ArchiveInspectionIndex, inspect_outfit_package, is_single_fbx_folder
from backend.common.paths import authorized_path
from prepared_loose_outfit_import import loose_outfit_files, loose_outfit_target_folder


IMPORT_PLAN_SCHEMA = "vrcforge.outfit_import_plan.v1"
DEFAULT_TARGET_ROOT = "Assets/VRCForge/ImportedOutfits"
IMPORTABLE_COMPANION_EXTENSIONS = {".unitypackage", ".zip"}
SUPPORT_PACKAGE_PATTERNS = [
    r"material(?:s)?",
    r"mat(?:erial)?[_ -]?pack",
    r"matetial[_ -]?pack",
    r"texture(?:s)?",
    r"\btex(?:ture)?[_ -]?pack\b",
    r"tex[_ -]?mat",
    r"\bcommon[_ -]?material\b",
    r"\bfirst[_ -]?import\b",
    r"\bshader(?:s)?\b",
    r"lil[_ -]?toon",
    r"poiyomi",
    r"arktoon",
    r"\buts2?\b",
    r"unlitwf",
    r"wf[_ -]?shader",
    r"\b\u5171\u901a\u30de\u30c6\u30ea\u30a2\u30eb\b",
]
NON_IMPORT_SUPPORT_PATTERNS = [r"\bpsd\b", r"\bphotoshop\b"]

# Built-in defaults. These are a *heuristic* name-matching seed for common public
# avatar bases, not an allow-list: any VRChat-standard avatar still imports. The
# active table is resolved through avatar_compatibility_aliases(), which merges
# these defaults with an optional user/community override file so new avatar bases
# can be added without editing code. See AVATAR_ALIAS_OVERRIDE_ENV below.
BUILTIN_AVATAR_COMPATIBILITY_ALIASES: dict[str, list[str]] = {
    "milltina": ["milltina", "miltina", "\u30df\u30eb\u30c6\u30a3\u30ca"],
    "manuka": ["manuka", "\u30de\u30cc\u30ab"],
    "sapphy": ["sapphy", "\u30b5\u30d5\u30a3\u30fc", "\u590f\u83f2"],
    "shinano": ["shinano", "\u3057\u306a\u306e"],
    "kikyo": ["kikyo", "\u6843"],
    "moe": ["moe", "\u840c"],
    "selestia": ["selestia"],
    "airi": ["airi"],
    "lime": ["lime"],
    "chiffon": ["chiffon"],
    "chocolat": ["chocolat", "\u30b7\u30e7\u30b3\u30e9"],
    "sio": ["sio"],
    "rurune": ["rurune"],
    "mizuki": ["mizuki"],
    "las yusha": ["lasyusha", "las yusha"],
    "karin": ["karin"],
    "mamehinata": ["mamehinata"],
}

# Optional override file: a JSON object mapping a canonical avatar key to a list of
# name aliases, either flat ({"myavatar": ["my avatar", "..."]}) or wrapped
# ({"avatars": {...}}). User/community entries are merged on top of the builtin
# defaults, so the table is data-driven and extensible without a code change.
AVATAR_ALIAS_OVERRIDE_ENV = "VRCFORGE_AVATAR_ALIAS_PATH"

# Backward-compatible name for any external importer; the live logic uses the
# merged result from avatar_compatibility_aliases().
AVATAR_COMPATIBILITY_ALIASES: dict[str, list[str]] = BUILTIN_AVATAR_COMPATIBILITY_ALIASES

_AVATAR_ALIAS_CACHE: dict[str, list[str]] | None = None
_AVATAR_ALIAS_CACHE_KEY: tuple[str, float] | None = None


def _coerce_alias_overrides(raw: Any) -> dict[str, list[str]]:
    """Normalize an override document into {canonical: [aliases]}; ignore junk."""
    if isinstance(raw, dict) and isinstance(raw.get("avatars"), dict):
        raw = raw["avatars"]
    if not isinstance(raw, dict):
        return {}
    overrides: dict[str, list[str]] = {}
    for key, value in raw.items():
        canonical = str(key or "").strip().casefold()
        if not canonical:
            continue
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, (list, tuple)):
            continue
        aliases = [str(item).strip() for item in value if str(item or "").strip()]
        # Always let the canonical key itself match as an alias.
        if canonical not in [a.casefold() for a in aliases]:
            aliases.append(canonical)
        if aliases:
            overrides[canonical] = aliases
    return overrides


def load_avatar_alias_overrides(path: str | os.PathLike[str] | None = None) -> dict[str, list[str]]:
    """Read the optional override file. Never raises: malformed/missing -> {}."""
    candidate = str(path or os.environ.get(AVATAR_ALIAS_OVERRIDE_ENV, "") or "").strip()
    if not candidate:
        return {}
    file_path = Path(candidate)
    if not file_path.is_file():
        return {}
    try:
        raw = json.loads(file_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return _coerce_alias_overrides(raw)


def avatar_compatibility_aliases() -> dict[str, list[str]]:
    """Builtin defaults merged with the optional override file (cached by path+mtime)."""
    global _AVATAR_ALIAS_CACHE, _AVATAR_ALIAS_CACHE_KEY
    candidate = str(os.environ.get(AVATAR_ALIAS_OVERRIDE_ENV, "") or "").strip()
    mtime = 0.0
    if candidate:
        try:
            mtime = Path(candidate).stat().st_mtime
        except OSError:
            mtime = 0.0
    cache_key = (candidate, mtime)
    if _AVATAR_ALIAS_CACHE is not None and _AVATAR_ALIAS_CACHE_KEY == cache_key:
        return _AVATAR_ALIAS_CACHE
    merged: dict[str, list[str]] = {key: list(value) for key, value in BUILTIN_AVATAR_COMPATIBILITY_ALIASES.items()}
    for canonical, aliases in load_avatar_alias_overrides(candidate).items():
        existing = merged.get(canonical, [])
        merged[canonical] = list(dict.fromkeys([*existing, *aliases]))
    _AVATAR_ALIAS_CACHE = merged
    _AVATAR_ALIAS_CACHE_KEY = cache_key
    return merged


DEPENDENCY_RULES: list[dict[str, Any]] = [
    {
        "id": "liltoon",
        "label": "lilToon",
        "kind": "shader",
        "packageIds": ["jp.lilxyzw.liltoon"],
        "assetFolders": ["Assets/lilToon", "Assets/_lilToon"],
        "hintPatterns": [r"\blil\s*toon\b", r"\bliltoon\b", r"lilToon"],
        "bundledPatterns": [r"(^|/)Assets/(?:_)?lilToon(?:/|$)", r"(^|/)Packages/jp\.lilxyzw\.liltoon(?:/|$)"],
        "stage": "before_import",
    },
    {
        "id": "poiyomi",
        "label": "Poiyomi",
        "kind": "shader",
        "packageIds": [],
        "assetFolders": ["Assets/_PoiyomiShaders", "Assets/Poiyomi", "Assets/_Poiyomi Toon Shader"],
        "hintPatterns": [r"\bpoiyomi\b", r"\bpoiyomi\s*toon\b", r"(^|/)poi[_ -]?"],
        "bundledPatterns": [r"(^|/)Assets/(?:_)?Poiyomi", r"(^|/)Assets/_PoiyomiShaders(?:/|$)"],
        "stage": "before_import",
    },
    {
        "id": "modular_avatar",
        "label": "Modular Avatar",
        "kind": "addon",
        "packageIds": ["nadena.dev.modular-avatar"],
        "assetFolders": ["Packages/nadena.dev.modular-avatar", "Assets/ModularAvatar", "Assets/Modular Avatar"],
        "hintPatterns": [r"\bmodular\s*avatar\b", r"\bmodularavatar\b", r"\bnadena\.dev\.modular-avatar\b"],
        "bundledPatterns": [r"(^|/)Packages/nadena\.dev\.modular-avatar(?:/|$)", r"(^|/)Assets/Modular ?Avatar(?:/|$)"],
        "stage": "before_import",
    },
    {
        "id": "vrcfury",
        "label": "VRCFury",
        "kind": "addon",
        "packageIds": ["com.vrcfury.vrcfury"],
        "assetFolders": ["Packages/com.vrcfury.vrcfury", "Assets/VRCFury"],
        "hintPatterns": [r"\bvrcfury\b", r"\bcom\.vrcfury\.vrcfury\b"],
        "bundledPatterns": [r"(^|/)Packages/com\.vrcfury\.vrcfury(?:/|$)", r"(^|/)Assets/VRCFury(?:/|$)"],
        "stage": "before_import",
    },
]


AVATAR_TEXTURE_EXTENSIONS = {".png", ".jpg", ".jpeg"}


def select_loose_avatar_texture_assets(
    requested_paths: Any,
    source_entries: Mapping[str, str],
    metadata_paths: Collection[str],
) -> list[str]:
    """Resolve explicitly selected avatar textures within an inspected or sealed source."""
    if requested_paths is None:
        return []
    if not isinstance(requested_paths, list) or not 1 <= len(requested_paths) <= 5000:
        raise ValueError("avatarTexturePaths must contain 1..5000 exact loose texture paths.")
    sidecars = {path.casefold() for path in metadata_paths}
    seen: set[str] = set()
    destinations: list[str] = []
    for path in requested_paths:
        if (
            not isinstance(path, str)
            or path != path.strip()
            or any(c in path for c in ("\\", ":", "\x00"))
            or any(part in {"", ".", ".."} for part in path.split("/"))
            or PurePosixPath(path).suffix.casefold() not in AVATAR_TEXTURE_EXTENSIONS
            or path not in source_entries
        ):
            raise ValueError("avatarTexturePaths must use exact source-relative PNG/JPG/JPEG paths listed in the loose import.")
        key = path.casefold()
        if key in seen:
            raise ValueError("avatarTexturePaths must not contain duplicate paths.")
        if f"{key}.meta" in sidecars:
            raise ValueError(f"avatarTexturePaths entry already has source import settings: {path}. Omit it from avatarTexturePaths to preserve its .meta.")
        seen.add(key)
        destinations.append(source_entries[path])
    return destinations


def build_outfit_import_plan(
    package_path: str | Path,
    project_path: str | Path | None = None,
    target_folder: str | None = None,
    selected_unitypackage: str | None = None,
    dependency_mode: str = "auto",
    selected_prefab: str | None = None,
    base_avatar_name: str | None = None,
    max_entries: int = 5000,
    avatar_texture_paths: list[str] | None = None,
    *, archive_index: ArchiveInspectionIndex | None = None,
    read_roots: tuple[str, ...] = (), bound_project: str = "",
) -> dict[str, Any]:
    candidate = Path(package_path).expanduser()
    single_texture = candidate.suffix.casefold() in AVATAR_TEXTURE_EXTENSIONS and not candidate.is_dir()
    if single_texture:
        if not read_roots:
            raise PermissionError(
                "External MCP has no single-file source grant. Import an unpacked folder or UnityPackage, "
                "or use the built-in Agent with read access to the image."
            )
        package_path = authorized_path(candidate, read_roots)
        if not bound_project or (project_path and Path(project_path).resolve() != Path(bound_project).resolve()):
            raise PermissionError("A standalone texture can only be imported into the current Unity project.")
        project_path = bound_project
    dependency_mode = str(dependency_mode or "auto").strip().casefold()
    if dependency_mode not in {"auto", "selected_only"}:
        raise ValueError("dependency_mode must be 'auto' or 'selected_only'.")
    inspection = archive_index.completed(Path(package_path).expanduser().resolve()) if archive_index else None
    if inspection and any(
        (package.get("pathnamesEvidenceComplete") and "packageSource" not in package)
        or (package.get("missingAssetPayloadCount") and "missingPayloadEntries" not in package)
        for package in inspection.get("unityPackages", [])
    ):
        inspection = None
    if inspection is None:
        inspection = (
            inspect_outfit_package(package_path, max_entries=max_entries, archive_index=archive_index)
            if archive_index else inspect_outfit_package(package_path, max_entries=max_entries)
        )
    if not inspection.get("ok"):
        return {
            "ok": False,
            "schema": IMPORT_PLAN_SCHEMA,
            "preview": True,
            "error": inspection.get("error") or "Package inspection failed.",
            **import_diagnostics(inspection, {"readyToApply": False}),
            "inspection": inspection,
            "privacy": privacy_policy(),
        }

    source = inspection.get("source") if isinstance(inspection.get("source"), dict) else {}
    source_path = Path(str(source.get("path") or package_path)).expanduser().resolve()
    project_root = Path(project_path).expanduser().resolve() if project_path else None
    requested_target = target_folder or default_target_folder(source_path)
    target_root = normalize_asset_folder(requested_target)
    warnings = list(inspection.get("warnings") or [])
    explicit_selected_package = bool((selected_unitypackage or "").strip())
    explicit_selected_prefab = bool((selected_prefab or "").strip())
    source_type = str(source.get("type") or "")
    dependency_mode_packages = [
        entry for entry in inspection.get("unityPackages") or [] if isinstance(entry, dict)
    ]
    if dependency_mode == "selected_only" and source_type in {"folder", "zip"} and not explicit_selected_package:
        selected_package = dependency_mode_packages[0] if len(dependency_mode_packages) == 1 else None
        resolved_single_package = len(dependency_mode_packages) == 1
    else:
        selected_package = select_entry(inspection.get("unityPackages"), selected_unitypackage)
        resolved_single_package = False
    selected_prefab_entry = select_entry(inspection.get("prefabCandidates"), selected_prefab)
    selected_loose_entry = selected_prefab_entry or select_entry(inspection.get("assemblyDefinitions"), None)
    summary = inspection.get("summary") or {}
    models = inspection.get("models") or []
    # A standalone generated FBX needs no prefab selection. Multiple models
    # retain manual selection; the writer still seals the complete folder.
    single_fbx_folder = (
        not explicit_selected_prefab and not explicit_selected_package
        and is_single_fbx_folder(source_type, models,
            model_count=summary.get("modelCount"), truncated=bool(summary.get("truncated")))
    )
    selected_package_for_queue = explicit_selected_package or resolved_single_package
    selected_package_path = (
        resolve_selected_unitypackage_path(source_path, source_type, str(selected_package.get("path") or ""))
        if selected_package
        else None
    )
    effective_base_avatar_name = (base_avatar_name or "").strip() or infer_avatar_name_from_project(project_root)
    package_cache: dict[tuple[str, str], dict[str, Any]] = {}
    package_order_preflight = build_package_order_preflight(
        inspection=inspection,
        source_path=source_path,
        selected_package=selected_package,
        selected_package_path=selected_package_path,
        project_root=project_root,
        base_avatar_name=effective_base_avatar_name,
        explicit_selected_package=selected_package_for_queue,
        dependency_mode=dependency_mode,
        selected_prefab_path=str((selected_prefab_entry or {}).get("path") or "") if explicit_selected_prefab else "",
        package_cache=package_cache,
    )
    target_paths = [item["path"] for item in package_order_preflight["importQueue"] if item["role"] == "target"]
    if selected_package and len(target_paths) == 1:
        # A container's first inspected package may be support rather than the target in the final queue.
        selected_package = select_entry(dependency_mode_packages, target_paths[0]) or selected_package
        package_order_preflight["selectedUnityPackage"] = target_paths[0]
    else:
        package_order_preflight["selectedUnityPackage"] = ""
    compatibility_preflight = build_avatar_compatibility_preflight(
        inspection=inspection,
        source_path=source_path,
        selected_package=selected_package,
        base_avatar_name=effective_base_avatar_name,
    )
    dependency_preflight = build_dependency_preflight(
        inspection,
        project_root,
        source_path,
        package_order_preflight=package_order_preflight,
        compatibility_preflight=compatibility_preflight,
        selected_prefab_path=(
            str((selected_prefab_entry or {}).get("path") or "")
            if explicit_selected_prefab
            else ""
        ),
    )
    warnings.extend(dependency_preflight.get("warnings") or [])

    selection_error = ""
    if explicit_selected_package and not selected_package:
        selection_error = f"The requested selectedUnityPackage was not found: {selected_unitypackage}."
    elif dependency_mode == "selected_only" and source_type in {"folder", "zip"} and not selected_package:
        selection_error = "selected_only requires exactly one resolvable UnityPackage or an explicit selectedUnityPackage."
    elif selected_package and len(target_paths) != 1:
        selection_error = f"The import queue contains {len(target_paths)} target packages. A write requires exactly one."
    if selection_error:
        plan = build_manual_review_plan(
            source_path=source_path,
            project_root=project_root,
            target_root=target_root,
            inspection=inspection,
            warnings=warnings,
            dependency_preflight=dependency_preflight,
            reason=selection_error,
        )
        plan["source"]["packageChoices"] = [entry["path"] for entry in dependency_mode_packages]
        # A container census can succeed while the write is waiting for a choice.
        plan["ok"] = bool(dependency_mode_packages) and not explicit_selected_package
    elif selected_package:
        plan = build_unitypackage_plan(
            source_path=source_path,
            source_type=source_type,
            selected_package=selected_package,
            project_root=project_root,
            target_root=target_root,
            base_avatar_name=effective_base_avatar_name,
            inspection=inspection,
            warnings=warnings,
            dependency_preflight=dependency_preflight,
            selected_prefab_path=str((selected_prefab_entry or {}).get("path") or ""),
            package_cache=package_cache,
        )
    elif selected_loose_entry or (
        (source_type == "folder" or single_texture) and not explicit_selected_package and not explicit_selected_prefab
    ):
        try:
            target_root = loose_outfit_target_folder(requested_target).as_posix()
        except ValueError as exc:
            return {
                "ok": False, "schema": IMPORT_PLAN_SCHEMA, "preview": True,
                "error": str(exc), "inspection": inspection, "privacy": privacy_policy(),
                "plan": {"kind": "loose_prefab_copy", "readyToApply": False,
                         "targetFolder": requested_target, "expectedAssetPaths": [],
                         "writeTarget": "", "warnings": [str(exc)]},
            }
        plan = build_loose_prefab_plan(
            source_path=source_path,
            selected_prefab=selected_loose_entry or {},
            single_texture=single_texture,
            selected_model=str(models[0]["path"]) if single_fbx_folder and not selected_loose_entry else "",
            project_root=project_root,
            target_root=target_root,
            base_avatar_name=effective_base_avatar_name,
            inspection=inspection,
            warnings=warnings,
            dependency_preflight=dependency_preflight,
        )
    else:
        plan = build_manual_review_plan(
            source_path=source_path,
            project_root=project_root,
            target_root=target_root,
            inspection=inspection,
            warnings=warnings,
            dependency_preflight=dependency_preflight,
        )

    if avatar_texture_paths is not None:
        if plan["kind"] != "loose_prefab_copy":
            raise ValueError("avatarTexturePaths is only supported for loose imports.")
        source_entries = {
            path[len(target_root) + 1:]: path for path in plan["expectedAssetPaths"]
        }
        metadata_paths = set()
        for path in (() if single_texture else source_entries):
            sidecar = source_path / f"{path}.meta"
            if sidecar.exists() or sidecar.is_symlink():
                metadata_paths.add(f"{path}.meta")
        plan["avatarTextureAssets"] = select_loose_avatar_texture_assets(
            avatar_texture_paths, source_entries, metadata_paths,
        )
        refresh = next(item for item in plan["steps"] if item["id"] == "refresh")
        refresh["description"] = (
            "Refresh copied assets, enable streaming for selected avatar textures with mipmaps, "
            "and read back their import settings before material assignment."
        )

    return {
        "ok": bool(plan.get("ok")),
        **(import_diagnostics(inspection, {"readyToApply": plan["readyToApply"]}, plan=plan)
           if warnings or plan.get("warnings") or not plan["readyToApply"] else {}),
        "schema": IMPORT_PLAN_SCHEMA,
        "preview": True,
        "plannedAt": utc_now(),
        "inspection": inspection,
        "dependencyPreflight": dependency_preflight,
        "plan": plan,
        "warnings": plan.get("warnings") or warnings,
        "privacy": {**privacy_policy(), "readsPrefabMaterialReferences": True},
    }


def build_unitypackage_plan(
    source_path: Path,
    source_type: str,
    selected_package: dict[str, Any],
    project_root: Path | None,
    target_root: str,
    base_avatar_name: str | None,
    inspection: dict[str, Any],
    warnings: list[str],
    dependency_preflight: dict[str, Any],
    selected_prefab_path: str = "",
    package_cache: dict[tuple[str, str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    package_entry_path = str(selected_package.get("path") or "").replace("\\", "/").strip("/")
    actual_package_path = resolve_selected_unitypackage_path(source_path, source_type, package_entry_path)
    package_order = dependency_preflight.get("packageOrder") if isinstance(dependency_preflight.get("packageOrder"), dict) else {}
    import_queue = package_order.get("importQueue") if isinstance(package_order.get("importQueue"), list) else []
    queue_can_apply = bool(import_queue) and not bool(package_order.get("requiresManualExtract"))
    needs_extract = actual_package_path is None and not queue_can_apply
    inspection_complete = not bool(inspection.get("summary", {}).get("truncated"))
    selected_package_size = _nonnegative_int(selected_package.get("size"))
    nested_queue_size, nested_size_verified = _nested_unitypackage_queue_size(
        import_queue,
        inspection=inspection,
        source_path=source_path,
    )
    nested_queue_present = any(
        isinstance(item, dict) and str(item.get("sourceType") or "").casefold() == "zip"
        for item in import_queue
    )
    nested_size_ready = not nested_queue_present or nested_size_verified
    import_queue = [dict(item) for item in import_queue if isinstance(item, dict)]
    expected_assets_complete = inspection_complete and bool(import_queue)
    expected_assets: list[str] = []
    unsupported_targets = []
    for item in import_queue:
        package = (package_cache or {}).get(_package_cache_key(item, source_path))
        if package is None:
            package = _inspection_for_import_queue_item(item, inspection, source_path)
        paths = expected_asset_paths_from_package(package) if package else []
        approved_paths = set(paths)
        if package:
            unsupported_targets.extend({"packagePath": package["path"], "pathname": row["path"]}
                                       for row in package_pathname_evidence(package) if row.get("path") not in approved_paths)
        complete = bool(
            package
            and package.get("pathnamesEvidenceComplete") is True
            and int(package.get("unsafePathnameCount") or 0) == 0
            and paths
            and all(row.get("path") in approved_paths for row in package_pathname_evidence(package))
            and all(path in approved_paths for path in package.get("folderPathnamesEvidence", []))
        )
        item["expectedAssetPaths"] = paths
        item["expectedAssetPathsComplete"] = complete
        if package and package.get("packageSource"):
            item["packageSource"] = package["packageSource"]
            item["folderAssetPaths"] = package.get("folderPathnamesEvidence", [])
        item["unsafePathnameCount"] = int(package.get("unsafePathnameCount") or 0) if package else 0
        if package and package.get("scanLimit"):
            item["scanLimit"] = package["scanLimit"]
        container = item.get("containerPath")
        item["owner"] = {"sourceName": Path(container).name if container else (
            source_path.name if item.get("sourceType") == "folder" else item["path"]),
                         "packagePath": item["path"]}
        expected_assets_complete = expected_assets_complete and complete
        expected_assets.extend(paths)
    expected_assets = sorted(dict.fromkeys(expected_assets), key=str.casefold)
    ready = (
        not needs_extract
        and inspection_complete
        and expected_assets_complete
        and bool(expected_assets)
        and nested_size_ready
        and bool(dependency_preflight.get("readyForImport"))
    )
    plan_warnings = list(warnings)
    if not inspection_complete:
        plan_warnings.append("Package inspection evidence was truncated; obtain a complete inspection before apply.")
    if nested_queue_present and not nested_size_verified:
        plan_warnings.append(
            "Nested UnityPackage sizes could not be verified from the ZIP central directory; inspect the source before applying."
        )
    if not expected_assets_complete:
        plan_warnings.append(
            "Import blocked: every queued UnityPackage needs a complete, safe, non-empty exact import path inventory (Assets/ or embedded package); inspect the selected and support packages, including nested packages, before approval."
        )
    elif not expected_assets:
        plan_warnings.append(
            "The selected UnityPackage has no verifiable import paths; import is blocked because created files could not be confirmed."
        )
    if selected_prefab_path and selected_prefab_path not in expected_assets:
        plan_warnings.append("The container prefab is not a proven destination of the UnityPackage; find the imported prefab after refresh.")
        selected_prefab_path = ""
    plan_kind = (
        "unitypackage_container_manual_extract"
        if needs_extract
        else "unitypackage_import_sequence"
        if len(import_queue) > 1 or source_type == "zip"
        else "unitypackage_import"
    )
    risk_facts = build_unitypackage_import_risk_facts(
        inspection,
        project_root=project_root,
        expected_asset_paths=expected_assets,
        plan_kind=plan_kind,
        import_queue_count=len(import_queue),
    )
    if embedded_package_roots(expected_assets):
        if not all(path.startswith("Packages/") for path in expected_assets):
            ready = False
            unsupported_targets.extend({"pathname": path} for path in expected_assets if not path.startswith("Packages/"))
            plan_warnings.append("Import embedded package additions separately from Assets writes.")
        if risk_facts["existingTargetPathCount"]:
            ready = False
            plan_warnings.append(f"Embedded package import would overwrite these files or metadata: {risk_facts['existingTargetPaths']}")
    return {
        "id": f"outfit_import_{stable_slug(source_path.stem)}_{timestamp_compact()}",
        "kind": plan_kind,
        "ok": True,
        "readyToApply": ready,
        "requiresApproval": True,
        "requiresCheckpoint": True,
        "validationAfterApply": True,
        "rollbackProofRequired": True,
        "projectPath": str(project_root) if project_root else "",
        "targetFolder": target_root,
        "baseAvatarName": (base_avatar_name or "").strip(),
        "source": {
            "type": source_type,
            "path": str(source_path),
            "selectedUnityPackage": package_entry_path,
            "selectedUnityPackageSizeBytes": selected_package_size,
            "nestedUnityPackageImportSizeBytes": nested_queue_size if nested_size_verified else None,
            "actualPackagePath": str(actual_package_path) if actual_package_path else "",
            "importQueue": import_queue,
        },
        "selectedPrefab": selected_prefab_path or first_prefab_path(inspection),
        "expectedAssetPaths": expected_assets,
        "unsupportedImportTargets": unsupported_targets,
        "expectedAssetPathCount": len(expected_assets),
        "expectedAssetPathsComplete": expected_assets_complete,
        "riskFacts": risk_facts,
        "dependencyPreflight": dependency_preflight,
        "writeTarget": "vrcforge_import_outfit_package" if ready else "",
        "steps": [
            step("inspect", "read", "vrcforge_inspect_outfit_package", "Inspect package structure without reading paid asset payload bytes."),
            step("dependency_preflight", "read", "vrcforge_plan_outfit_import", "Check shader/addon dependency hints before importing the outfit package."),
            step(
                "dependency_repair",
                "manual",
                "",
                "Install missing shader/addon dependencies before importing this package.",
                enabled=not bool(dependency_preflight.get("readyForImport")),
            ),
            step("plan", "preview", "vrcforge_plan_outfit_import", "Show import plan, affected package entries, and safety requirements."),
            step("approval", "approval", "vrcforge_request_apply", "User approves the import request in VRCForge Desktop."),
            step("checkpoint", "checkpoint", "vrc_prepare_checkpoint", "Inspect saved state and create a disk rollback checkpoint without saving; explicitly save intended unsaved changes before import."),
            step("import", "write", "vrc_import_unitypackage", "Import the UnityPackage queue through Unity AssetDatabase in dependency order.", enabled=ready),
            step("scan", "read", "vrcforge_find_assets", "Find imported prefab candidates after Unity refresh.", enabled=ready),
            step("setup", "write", "vrcforge_add_outfit", "Continue Setup Outfit and wardrobe binding as a separate supervised plan.", enabled=False),
            step("validation", "read", "vrcforge_run_validation_report", "Run validation after apply when validators are available.", enabled=ready),
            step("rollback", "write", "vrcforge_restore_checkpoint", "Rollback must remove imported assets if the user restores the checkpoint.", enabled=ready),
        ],
        "warnings": plan_warnings,
    }


def _nonnegative_int(value: Any) -> int | None:
    try:
        converted = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return converted if converted >= 0 else None


def _nested_unitypackage_queue_size(
    import_queue: list[Any],
    *,
    inspection: dict[str, Any],
    source_path: Path,
) -> tuple[int | None, bool]:
    """Read only central-directory sizes for every queued nested package."""
    zip_items = [
        item
        for item in import_queue
        if isinstance(item, dict) and str(item.get("sourceType") or "").casefold() == "zip"
    ]
    if not zip_items:
        return None, True
    inspected_sizes = {
        str(item.get("path") or "").replace("\\", "/").strip("/"): _nonnegative_int(item.get("size"))
        for item in inspection.get("unityPackages") or []
        if isinstance(item, dict)
    }
    total = 0
    for item in zip_items:
        entry_path = str(item.get("path") or "").replace("\\", "/").strip("/")
        container_value = str(item.get("containerPath") or "").strip()
        container_path = Path(container_value).expanduser() if container_value else source_path
        try:
            same_source = container_path.resolve() == source_path.resolve()
        except OSError:
            return None, False
        if same_source:
            size = inspected_sizes.get(entry_path)
        else:
            try:
                with zipfile.ZipFile(container_path) as archive:
                    matches = [
                        info
                        for info in archive.infolist()
                        if not info.is_dir()
                        and info.filename.replace("\\", "/").strip("/") == entry_path
                    ]
                size = _nonnegative_int(matches[0].file_size) if len(matches) == 1 else None
            except (OSError, zipfile.BadZipFile, KeyError):
                size = None
        if size is None:
            return None, False
        total += size
    return total, True


def build_unitypackage_import_risk_facts(
    inspection: dict[str, Any],
    *,
    project_root: Path | None,
    expected_asset_paths: list[str],
    plan_kind: str,
    import_queue_count: int,
) -> dict[str, Any]:
    """Classify only effects that the prepared Unity import will trigger automatically."""

    packages = [
        package
        for package in inspection.get("unityPackages") or []
        if isinstance(package, dict)
    ]
    pathname_items = [
        item
        for package in packages
        for item in package_pathname_evidence(package)
        if isinstance(item, dict)
    ]
    pathnames = [
        str(item.get("path") or "").replace("\\", "/").strip("/")
        for item in pathname_items
        if str(item.get("path") or "").strip()
    ]
    evidence_complete = bool(packages) and all(
        package.get("pathnamesEvidenceComplete") is True for package in packages
    )
    summary = inspection.get("summary") if isinstance(inspection.get("summary"), dict) else {}
    unsafe_pathname_count = int(summary.get("unsafePathnameCount") or 0)
    code_payload_paths = [
        path
        for path in pathnames
        if Path(path).suffix.casefold() in UNITY_IMPORT_CODE_PAYLOAD_SUFFIXES
    ]
    project_settings_paths = [
        path for path in pathnames if path.casefold().startswith("projectsettings/")
    ]
    packages_paths = [
        path for path in pathnames if path.casefold().startswith("packages/")
    ]
    unsupported_paths = [
        path
        for path in pathnames
        if not path.casefold().startswith("assets/")
        and path not in project_settings_paths
        and path not in packages_paths
    ]

    embedded_only = bool(embedded_package_roots(expected_asset_paths)) and all(
        path.startswith("Packages/") for path in expected_asset_paths)
    targets = import_target_facts(project_root, expected_asset_paths, embedded_only=embedded_only)

    reason_codes: list[str] = []
    if not evidence_complete:
        reason_codes.append("pathname_evidence_incomplete")
    if unsafe_pathname_count:
        reason_codes.append("unsafe_pathname")
    if project_settings_paths:
        reason_codes.append("project_settings_write")
    if packages_paths:
        reason_codes.append("packages_write")
    if unsupported_paths:
        reason_codes.append("unsupported_project_path")
    if targets["existingTargetPathCount"]:
        reason_codes.append("existing_asset_overwrite")
    code_bearing_package = bool(code_payload_paths)
    if code_bearing_package:
        # A pathname list cannot prove the write footprint of import callbacks
        # or compilation side effects. The checkpoint dispatcher must select
        # the established full-project snapshot path for this package.
        reason_codes.append("embedded_package_additions" if embedded_only else "code_bearing_package_requires_full_project_checkpoint")
    if not targets["targetAbsenceChecked"]:
        reason_codes.append("target_absence_unverified")
    if plan_kind != "unitypackage_import" or import_queue_count != 1:
        reason_codes.append("multi_or_materialized_import")

    medium_eligible = not reason_codes
    return {
        "schema": "vrcforge.outfit_import_risk_facts.v1",
        "pathnameEvidenceComplete": evidence_complete,
        "pathnameCount": len(pathnames),
        "unsafePathnameCount": unsafe_pathname_count,
        "codePayloadCount": len(code_payload_paths),
        "codePayloadPaths": code_payload_paths[:32],
        "codeBearingPackage": code_bearing_package,
        "fullProjectCheckpointRequired": code_bearing_package and not embedded_only,
        "checkpointScope": "embedded_package_additions" if embedded_only else "full_project" if code_bearing_package else "exact_assets",
        "automaticCodeExecutionPlanned": False,
        "projectSettingsPathCount": len(project_settings_paths),
        "packagesPathCount": len(packages_paths),
        "unsupportedProjectPathCount": len(unsupported_paths),
        **targets,
        "deleteRequested": False,
        "importQueueCount": import_queue_count,
        "mediumEligible": medium_eligible,
        "recommendedRiskLevel": "medium" if medium_eligible else "high",
        "reasonCodes": reason_codes,
    }


def build_loose_prefab_plan(
    source_path: Path,
    selected_prefab: dict[str, Any],
    selected_model: str,
    project_root: Path | None,
    target_root: str,
    base_avatar_name: str | None,
    inspection: dict[str, Any],
    warnings: list[str],
    dependency_preflight: dict[str, Any],
    single_texture: bool = False,
) -> dict[str, Any]:
    expected_assets_complete = not bool(inspection.get("summary", {}).get("truncated"))
    if single_texture:
        source_paths = [source_path.name]
    elif source_path.is_dir():
        source_paths = [relative for _path, relative in loose_outfit_files(source_path)]
    else:
        source_paths = []
    ready = (
        bool(source_paths)
        and expected_assets_complete
        and bool(dependency_preflight.get("readyForImport"))
    )
    plan_warnings = list(warnings)
    if not expected_assets_complete:
        plan_warnings.append(
            "Package inspection evidence was truncated; increase max_entries and inspect the complete package before apply."
        )
    if not source_paths and not source_path.is_dir():
        plan_warnings.append("Single loose asset inputs need a folder context before VRCForge can safely copy related textures/materials.")
    elif not source_paths:
        plan_warnings.append("The loose outfit folder has no files to import.")
    return {
        "id": f"outfit_import_{stable_slug(source_path.stem)}_{timestamp_compact()}",
        "kind": "loose_prefab_copy",
        "ok": True,
        "readyToApply": ready,
        "requiresApproval": True,
        "requiresCheckpoint": True,
        "validationAfterApply": True,
        "rollbackProofRequired": True,
        "projectPath": str(project_root) if project_root else "",
        "targetFolder": target_root,
        "baseAvatarName": (base_avatar_name or "").strip(),
        "source": {
            "type": "file" if single_texture or not source_path.is_dir() else "folder",
            "path": str(source_path),
            "selectedPrefab": str(selected_prefab.get("path") or ""),
        },
        "selectedPrefab": str(selected_prefab.get("path") or ""),
        **({"expectedRenderableModelPath": f"{target_root}/{selected_model}"} if selected_model else {}),
        **loose_outfit_inventory(target_root, source_paths, complete=expected_assets_complete),
        "dependencyPreflight": dependency_preflight,
        "writeTarget": "vrcforge_import_outfit_package" if ready else "",
        "steps": [
            step("inspect", "read", "vrcforge_inspect_outfit_package", "Inspect loose outfit files without returning file contents."),
            step("dependency_preflight", "read", "vrcforge_plan_outfit_import", "Check shader/addon dependency hints before copying loose outfit assets."),
            step(
                "dependency_repair",
                "manual",
                "",
                "Install missing shader/addon dependencies before copying this outfit.",
                enabled=not bool(dependency_preflight.get("readyForImport")),
            ),
            step("plan", "preview", "vrcforge_plan_outfit_import", "Show the copy plan and safety requirements."),
            step("approval", "approval", "vrcforge_request_apply", "User approves the copy/import request in VRCForge Desktop."),
            step("checkpoint", "checkpoint", "vrc_prepare_checkpoint", "Inspect saved state and create a disk rollback checkpoint without saving; explicitly save intended unsaved changes before import."),
            step("copy", "write", "vrcforge_import_outfit_package", f"Copy loose outfit files into {target_root}.", enabled=ready),
            step("refresh", "write", "vrc_refresh_asset_database", "Refresh Unity AssetDatabase after copied assets.", enabled=ready),
            step("setup", "write", "vrcforge_add_outfit", "Continue Setup Outfit and wardrobe binding as a separate supervised plan.", enabled=False),
            step("validation", "read", "vrcforge_run_validation_report", "Run validation after apply when validators are available.", enabled=ready),
            step("rollback", "write", "vrcforge_restore_checkpoint", "Rollback must remove copied loose assets if the user restores the checkpoint.", enabled=ready),
        ],
        "warnings": plan_warnings,
    }


def loose_outfit_inventory(
    target_root: str, paths: list[str], *, complete: bool, target_absence_checked: bool = False,
) -> dict[str, Any]:
    code_payload_paths = [
        path for path in paths
        if Path(path).suffix.casefold() in UNITY_IMPORT_CODE_PAYLOAD_SUFFIXES
    ]
    inventory: dict[str, Any] = {
        "expectedAssetPaths": [f"{target_root}/{path}" for path in paths],
        "expectedAssetPathCount": len(paths),
        "expectedAssetPathsComplete": complete,
    }
    if code_payload_paths:
        # A loose copy is followed by AssetDatabase.Refresh.  Code-related
        # files can compile and run editor callbacks during that refresh, so
        # the approved checkpoint must cover the whole Unity project.
        inventory["riskFacts"] = {
            "schema": "vrcforge.outfit_import_risk_facts.v1",
            "pathnameEvidenceComplete": complete,
            "pathnameCount": len(paths),
            "unsafePathnameCount": 0,
            "codePayloadCount": len(code_payload_paths),
            "codePayloadPaths": code_payload_paths,
            "codeBearingPackage": True,
            "fullProjectCheckpointRequired": True,
            "checkpointScope": "full_project",
            "automaticCodeExecutionPlanned": False,
            "projectSettingsPathCount": 0,
            "packagesPathCount": 0,
            "unsupportedProjectPathCount": 0,
            "targetAbsenceChecked": target_absence_checked,
            "existingTargetPathCount": 0,
            "existingTargetPaths": [],
            "deleteRequested": False,
            "importQueueCount": 0,
            "mediumEligible": False,
            "recommendedRiskLevel": "high",
            "reasonCodes": ["code_bearing_package_requires_full_project_checkpoint"],
        }
    return inventory


def build_manual_review_plan(
    source_path: Path,
    project_root: Path | None,
    target_root: str,
    inspection: dict[str, Any],
    warnings: list[str],
    dependency_preflight: dict[str, Any],
    reason: str = "No importable UnityPackage or prefab candidate was found.",
) -> dict[str, Any]:
    plan_warnings = list(warnings)
    plan_warnings.append(reason)
    return {
        "id": f"outfit_import_{stable_slug(source_path.stem)}_{timestamp_compact()}",
        "kind": "manual_review",
        "ok": False,
        "readyToApply": False,
        "requiresApproval": True,
        "requiresCheckpoint": True,
        "validationAfterApply": True,
        "rollbackProofRequired": True,
        "projectPath": str(project_root) if project_root else "",
        "targetFolder": target_root,
        "source": {"path": str(source_path), "type": (inspection.get("source") or {}).get("type", "")},
        "selectedPrefab": "",
        "expectedAssetPaths": [],
        "dependencyPreflight": dependency_preflight,
        "writeTarget": "",
        "steps": [
            step("inspect", "read", "vrcforge_inspect_outfit_package", "Inspect package structure."),
            step("manual", "manual", "", "User must choose a valid UnityPackage or prefab folder before import.", enabled=False),
        ],
        "warnings": plan_warnings,
        "error": reason,
    }


def build_dependency_preflight(
    inspection: dict[str, Any],
    project_root: Path | None,
    source_path: Path,
    package_order_preflight: dict[str, Any] | None = None,
    compatibility_preflight: dict[str, Any] | None = None,
    selected_prefab_path: str = "",
) -> dict[str, Any]:
    package_paths = dependency_scan_paths(inspection)
    source_tokens = [source_path.name, str((inspection.get("source") or {}).get("name") or "")]
    manifest_dependencies = read_project_manifest_dependencies(project_root)
    entries: list[dict[str, Any]] = []
    warnings: list[str] = []
    selected_shader_rule_ids = {
        str(rule["id"])
        for rule in DEPENDENCY_RULES
        if str(rule.get("kind") or "") == "shader"
        and matching_evidence(
            [selected_prefab_path],
            [str(item) for item in rule.get("hintPatterns") or []],
        )
    }

    for rule in DEPENDENCY_RULES:
        label = str(rule["label"])
        package_ids = [str(item) for item in rule.get("packageIds") or []]
        bundled_evidence = matching_evidence(package_paths, [str(item) for item in rule.get("bundledPatterns") or []])
        hint_evidence = matching_evidence([*package_paths, *source_tokens], [str(item) for item in rule.get("hintPatterns") or []])
        project_evidence = project_dependency_evidence(project_root, manifest_dependencies, rule)

        detected = bool(bundled_evidence or hint_evidence or project_evidence)
        selected_shader_variant = False
        if not detected:
            status = "not_detected"
            message = f"{label} was not detected from package pathnames."
            blocking = False
        elif bundled_evidence:
            status = "bundled"
            message = f"{label} appears to be bundled in the package."
            blocking = False
        elif project_evidence:
            status = "installed"
            message = f"{label} appears to be installed in the Unity project."
            blocking = False
        else:
            status = "missing"
            selected_shader_variant = (
                str(rule.get("kind") or "") == "shader"
                and bool(selected_shader_rule_ids)
                and str(rule["id"]) not in selected_shader_rule_ids
            )
            if selected_shader_variant:
                message = (
                    f"{label} is referenced only by an unselected prefab variant; "
                    "the selected prefab does not require it."
                )
                blocking = False
                warnings.append(
                    f"{label} is not installed; assets for the unselected {label} prefab variant may render incorrectly."
                )
            else:
                message = f"{label} is referenced by package pathnames but was not detected in the Unity project."
                blocking = str(rule.get("stage") or "") == "before_import"
                warnings.append(f"Install {label} before importing this outfit package.")

        entries.append(
            {
                "id": str(rule["id"]),
                "label": label,
                "kind": str(rule.get("kind") or "dependency"),
                "status": status,
                "message": message,
                "blockingBeforeImport": blocking,
                "stage": str(rule.get("stage") or "before_import"),
                "packageIds": package_ids,
                "evidence": {
                    "packagePathnames": bundled_evidence[:10],
                    "hints": hint_evidence[:10],
                    "project": project_evidence[:10],
                },
            }
        )

    package_order_preflight = package_order_preflight or {}
    compatibility_preflight = compatibility_preflight or {}
    warnings.extend(str(item) for item in package_order_preflight.get("warnings") or [])
    warnings.extend(str(item) for item in compatibility_preflight.get("warnings") or [])
    blocking_entries = [entry for entry in entries if entry.get("blockingBeforeImport") and entry.get("status") == "missing"]
    blocking_issue_count = len(blocking_entries)
    if package_order_preflight.get("blockingBeforeImport"):
        blocking_issue_count += 1
    if compatibility_preflight.get("blockingBeforeImport"):
        blocking_issue_count += 1
    detected_entries = [entry for entry in entries if entry.get("status") != "not_detected"]
    return {
        "schema": "vrcforge.outfit_dependency_preflight.v1",
        "checkedAt": utc_now(),
        "projectManifestChecked": bool(project_root),
        "readsAssetBinaryContents": False,
        "readyForImport": blocking_issue_count == 0,
        "blockingMissingCount": len(blocking_entries),
        "blockingIssueCount": blocking_issue_count,
        "detectedCount": len(detected_entries),
        "entries": entries,
        "packageOrder": package_order_preflight,
        "compatibility": compatibility_preflight,
        "materialAppearance": package_order_preflight.get("materialAppearance"),
        "warnings": warnings,
        "recommendedOrder": [
            "inspect_package_pathnames",
            "verify_shader_and_addon_dependencies",
            "verify_base_avatar_compatibility",
            "import_required_material_or_texture_packages_first",
            "install_missing_dependencies_with_user_confirmation",
            "import_unitypackage_or_loose_prefab",
            "run_validation",
            "rollback_if_needed",
        ],
    }


def dependency_scan_paths(inspection: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    for package in inspection.get("unityPackages") or []:
        if isinstance(package, dict):
            path = str(package.get("path") or "").replace("\\", "/").strip("/")
            if path:
                paths.append(path)
            for item in package_pathname_evidence(package):
                if isinstance(item, dict):
                    nested = str(item.get("path") or "").replace("\\", "/").strip("/")
                    if nested:
                        paths.append(nested)
    for key in ("prefabCandidates", "textures", "materials", "models", "assemblyDefinitions"):
        for item in inspection.get(key) or []:
            if isinstance(item, dict):
                path = str(item.get("path") or "").replace("\\", "/").strip("/")
                if path:
                    paths.append(path)
    return sorted(dict.fromkeys(paths), key=str.lower)


def build_package_order_preflight(
    inspection: dict[str, Any],
    source_path: Path,
    selected_package: dict[str, Any] | None,
    selected_package_path: Path | None,
    project_root: Path | None = None,
    base_avatar_name: str | None = None,
    explicit_selected_package: bool = False,
    dependency_mode: str = "auto",
    selected_prefab_path: str = "",
    package_cache: dict[tuple[str, str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    source = inspection.get("source") if isinstance(inspection.get("source"), dict) else {}
    source_type = str(source.get("type") or "")
    selected_rel = str((selected_package or {}).get("path") or "").replace("\\", "/").strip("/")
    import_queue: list[dict[str, Any]] = []
    warnings: list[str] = []

    selected_only = dependency_mode == "selected_only"
    if source_type == "unitypackage":
        import_queue.append(import_queue_item(source_path.name, "direct", "target", "Selected UnityPackage.", actual_path=source_path, selected=True))
    elif source_type == "folder":
        for entry in inspection.get("unityPackages") or []:
            if not isinstance(entry, dict):
                continue
            rel_path = str(entry.get("path") or "").replace("\\", "/").strip("/")
            if not rel_path:
                continue
            selected = bool(explicit_selected_package and selected_rel and rel_path == selected_rel)
            role = classify_package_role(rel_path, selected=selected)
            actual_path = (source_path / rel_path).resolve()
            import_queue.append(import_queue_item(rel_path, "folder", role, package_role_reason(role), actual_path=actual_path, selected=selected))
        if explicit_selected_package and selected_rel:
            import_queue = [item for item in import_queue if item.get("selected") or (item.get("role") == "support" and not selected_only)]
    elif source_type == "zip":
        for entry in inspection.get("unityPackages") or []:
            if not isinstance(entry, dict):
                continue
            rel_path = str(entry.get("path") or "").replace("\\", "/").strip("/")
            if not rel_path:
                continue
            selected = bool(explicit_selected_package and selected_rel and rel_path == selected_rel)
            role = classify_package_role(rel_path, selected=selected)
            import_queue.append(
                import_queue_item(
                    rel_path,
                    "zip",
                    role,
                    package_role_reason(role),
                    container_path=source_path,
                    selected=selected,
                )
            )
        if explicit_selected_package and selected_rel:
            import_queue = [item for item in import_queue if item.get("selected") or (item.get("role") == "support" and not selected_only)]
    elif selected_package_path is not None:
        import_queue.append(import_queue_item(selected_package_path.name, "direct", "target", "Selected UnityPackage.", actual_path=selected_package_path, selected=True))

    ordered, avatar_skipped = filter_queue_for_base_avatar(order_import_queue(import_queue), base_avatar_name)
    ordered, dependency_skipped = filter_installed_dependency_packages(ordered, project_root)
    ordered, appearance = resolve_material_appearance(
        ordered, inspection, source_path, project_root, selected_prefab_path,
        search_siblings=not selected_only and source_type in {"unitypackage", "zip"},
        package_cache=package_cache if package_cache is not None else {},
    )
    for index, item in enumerate(ordered, start=1):
        item["order"] = index
    support_count = sum(1 for item in ordered if item.get("role") == "support")
    if support_count:
        warnings.append(f"Import {support_count} material/texture/shader support package(s) before the outfit package.")
    if source_type == "zip" and ordered:
        warnings.append("VRCForge will extract nested UnityPackage files to a local temp folder after approval, then import them in order.")
    if avatar_skipped:
        warnings.append(f"Skipped {len(avatar_skipped)} package(s) that appear to target a different avatar.")
    if dependency_skipped:
        labels = sorted({str(item.get("dependencyLabel") or "dependency") for item in dependency_skipped}, key=str.lower)
        warnings.append(f"Skipped {len(dependency_skipped)} already-installed dependency package(s): {', '.join(labels)}.")
    return {
        "schema": "vrcforge.outfit_package_order_preflight.v1",
        "sourceType": source_type,
        "selectedUnityPackage": selected_rel,
        "dependencyMode": dependency_mode,
        "importQueue": ordered,
        "skippedPackages": avatar_skipped,
        "skippedInstalledSupportPackages": dependency_skipped,
        "skippedInstalledSupportCount": len(dependency_skipped),
        "importCount": len(ordered),
        "supportPackageCount": support_count,
        "requiresManualExtract": source_type == "zip" and not ordered,
        "blockingBeforeImport": source_type == "zip" and not ordered,
        "materialAppearance": appearance,
        "warnings": warnings,
    }


def resolve_material_appearance(
    queue: list[dict[str, Any]], inspection: dict[str, Any], source: Path,
    project: Path | None, selected_prefab_path: str, *, search_siblings: bool,
    package_cache: dict[tuple[str, str], dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """An automatically discovered sibling needs a material GUID edge into the selected outfit."""
    references: set[str] = set()
    bundled_by_source: list[tuple[dict[str, Any], dict[str, str]]] = []
    scanned_count = prefab_count = 0
    manifest_complete = True
    for item in queue:
        package = _inspection_for_import_queue_item(item, inspection, source)
        if package:
            package_cache[_package_cache_key(item, source)] = package
        manifest_complete = manifest_complete and bool(package and package.get("pathnamesEvidenceComplete"))
        rows = package_pathname_evidence(package or {})
        bundled_by_source.append((item, {row["assetGuid"]: row["path"] for row in rows if row.get("assetGuid")}))
        prefabs = [row for row in rows if row.get("category") == "prefab"
                   and (not selected_prefab_path or row.get("path") in {selected_prefab_path, selected_prefab_path.split("!/", 1)[-1]})]
        prefab_count += len(prefabs)
        found, scanned = prefab_material_references(item, source, {row["archiveGroup"] for row in prefabs if row.get("archiveGroup")})
        references.update(found)
        scanned_count += scanned

    material_sources = []
    bundled: set[str] = set()
    for item, materials in bundled_by_source:
        matched = materials.keys() & references
        if matched:
            bundled.update(matched)
            material_sources.append(material_source_proof("bundled", item, source, materials, matched))
    installed_paths = installed_material_guids(project, references - bundled)
    installed = set(installed_paths)
    if installed:
        material_sources.append({"kind": "installed", "materialCount": len(installed),
                                 "materialExamples": [{"guid": guid, "assetPath": installed_paths[guid]} for guid in sorted(installed)[:3]]})
    remaining = references - bundled - installed
    support, queued, search_status = (find_material_companions(source, remaining, package_cache)
                                      if search_siblings and remaining else ([], set(), "not_needed" if not remaining else "selection_only"))
    for item in support:
        materials = {row["assetGuid"]: row["path"] for row in package_pathname_evidence(package_cache[_package_cache_key(item, source)])
                     if row.get("assetGuid")}
        material_sources.append(material_source_proof("companion", item, source, materials, set(item["suppliedMaterialGuids"])))
    unresolved = references - bundled - installed - queued
    if not manifest_complete or scanned_count < prefab_count:
        appearance_status = "partial"
    elif prefab_count == 0:
        appearance_status = "not_applicable"
    elif unresolved:
        appearance_status = "unresolved" if project is not None else "project_unchecked"
    elif queued:
        appearance_status = "supplied_by_queue"
    else:
        appearance_status = "resolved"
    return order_import_queue([*queue, *support]), {
        "status": appearance_status,
        "scope": "native material GUID references in scanned UnityPackage prefab YAML; installed .mat files under Assets",
        "prefabCount": prefab_count,
        "scannedPrefabCount": scanned_count,
        "bundledMaterialCount": len(bundled),
        "installedMaterialCount": len(installed),
        "queuedMaterialCount": len(queued),
        "unresolvedMaterialCount": len(unresolved),
        "unresolvedMaterialGuids": sorted(unresolved),
        "projectChecked": project is not None,
        "companionSearchStatus": search_status,
        "selectedPrefabPath": selected_prefab_path or None,
        "materialSources": material_sources,
    }


def material_source_proof(kind: str, item: dict[str, Any], source: Path,
                          assets: dict[str, str], guids: set[str]) -> dict[str, Any]:
    return {"kind": kind, "sourceName": Path(item.get("containerPath") or item.get("actualPackagePath") or source).name,
            "packagePath": item["path"], "materialCount": len(guids),
            "materialExamples": [{"guid": guid, "assetPath": assets[guid]} for guid in sorted(guids)[:3]]}


def _package_cache_key(item: dict[str, Any], source: Path) -> tuple[str, str]:
    return str(item.get("actualPackagePath") or item.get("containerPath") or source), item["path"]


def find_material_companions(
    source: Path, wanted: set[str], package_cache: dict[tuple[str, str], dict[str, Any]],
) -> tuple[list[dict[str, Any]], set[str], str]:
    """Use names only to prioritize work, then require an actual material GUID match."""
    try:
        candidates = sorted((item for item in source.parent.iterdir()
            if item != source and not item.is_symlink() and item.suffix.lower() in IMPORTABLE_COMPANION_EXTENSIONS and item.is_file()),
            key=lambda item: (classify_package_role(item.name) != "support", item.name.casefold()))
    except OSError:
        return [], set(), "partial"
    kept: list[dict[str, Any]] = []
    matched: set[str] = set()
    complete = len(candidates) <= 20
    for candidate in candidates[:20]:
        inspected = inspect_outfit_package(candidate)
        summary = inspected.get("summary") or {}
        complete = complete and inspected.get("ok") is True and not (
            summary.get("truncated") or summary.get("nestedPathnamesTruncated"))
        for package in inspected.get("unityPackages") or []:
            if package.get("pathnamesEvidenceComplete") is not True or package.get("unsafePathnameCount"):
                complete = False
                continue
            supplied = {row["assetGuid"] for row in package_pathname_evidence(package) if row.get("assetGuid")} & (wanted - matched)
            if not supplied:
                continue
            is_zip = candidate.suffix.lower() == ".zip"
            item = import_queue_item(package["path"], "zip" if is_zip else "direct", "support",
                                     "Provides verified material GUIDs used by the outfit prefab.",
                                     container_path=candidate if is_zip else None, actual_path=None if is_zip else candidate)
            item["suppliedMaterialGuids"] = sorted(supplied)
            package_cache[_package_cache_key(item, source)] = package
            kept.append(item)
            matched.update(supplied)
            if matched == wanted:
                return kept, matched, "matched_all"
    return kept, matched, "exhausted" if complete else "partial"


def import_queue_item(
    path: str,
    source_type: str,
    role: str,
    reason: str,
    actual_path: Path | None = None,
    container_path: Path | None = None,
    selected: bool = False,
) -> dict[str, Any]:
    item = {
        "path": str(path).replace("\\", "/").strip("/"),
        "sourceType": source_type,
        "role": role,
        "reason": reason,
        "selected": selected,
    }
    if actual_path is not None:
        item["actualPackagePath"] = str(actual_path)
    if container_path is not None:
        item["containerPath"] = str(container_path)
    return item


def classify_package_role(path: str, selected: bool = False) -> str:
    normalized = path.replace("\\", "/")
    if selected:
        return "target"
    if any(re.search(pattern, normalized, flags=re.IGNORECASE) for pattern in SUPPORT_PACKAGE_PATTERNS) and not any(
        re.search(pattern, normalized, flags=re.IGNORECASE) for pattern in NON_IMPORT_SUPPORT_PATTERNS
    ):
        return "support"
    return "target"


def package_role_reason(role: str) -> str:
    if role == "support":
        return "Material, texture, shader, or common support package should be imported before the outfit package."
    if role == "target":
        return "Avatar/outfit package is imported after support packages."
    return "Package order was inferred from file names."


def order_import_queue(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    unique: dict[str, dict[str, Any]] = {}
    for item in items:
        key = "|".join(
            [
                str(item.get("sourceType") or ""),
                str(item.get("containerPath") or item.get("actualPackagePath") or ""),
                str(item.get("path") or ""),
            ]
        ).casefold()
        if key and key not in unique:
            unique[key] = dict(item)
    return sorted(
        unique.values(),
        key=lambda item: (
            0 if item.get("role") == "support" else 1,
            0 if item.get("selected") else 1,
            str(item.get("path") or "").casefold(),
        ),
    )


def filter_queue_for_base_avatar(items: list[dict[str, Any]], base_avatar_name: str | None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    base = canonical_avatar_name(base_avatar_name or "")
    if not base:
        return items, []
    kept: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for item in items:
        if item.get("role") == "support" or item.get("selected"):
            kept.append(item)
            continue
        detected = detect_avatar_aliases([str(item.get("path") or ""), str(item.get("actualPackagePath") or ""), str(item.get("containerPath") or "")])
        if detected and base not in detected:
            skipped_item = dict(item)
            skipped_item["detectedAvatarNames"] = sorted(detected)
            skipped.append(skipped_item)
            continue
        kept.append(item)
    return kept, skipped


def filter_installed_dependency_packages(items: list[dict[str, Any]], project_root: Path | None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if project_root is None:
        return items, []
    manifest_dependencies = read_project_manifest_dependencies(project_root)
    kept: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for item in items:
        installed_rule = installed_dependency_rule_for_queue_item(item, project_root, manifest_dependencies)
        if not installed_rule:
            kept.append(item)
            continue
        skipped_item = dict(item)
        skipped_item["skipReason"] = "already_installed_dependency"
        skipped_item["dependencyId"] = str(installed_rule.get("id") or "")
        skipped_item["dependencyLabel"] = str(installed_rule.get("label") or "dependency")
        skipped_item["message"] = f"Skipped because {skipped_item['dependencyLabel']} is already installed in the Unity project."
        skipped.append(skipped_item)
    return kept, skipped


def installed_dependency_rule_for_queue_item(
    item: dict[str, Any],
    project_root: Path | None,
    manifest_dependencies: dict[str, Any],
) -> dict[str, Any] | None:
    if item.get("role") != "support":
        return None
    values = [
        str(item.get("path") or ""),
        str(item.get("actualPackagePath") or ""),
        str(item.get("containerPath") or ""),
    ]
    for rule in DEPENDENCY_RULES:
        dependency_package_hint = matching_evidence(values, [str(pattern) for pattern in rule.get("hintPatterns") or []])
        dependency_package_hint.extend(matching_evidence(values, [re.escape(str(package_id)) for package_id in rule.get("packageIds") or []]))
        if not dependency_package_hint:
            continue
        if project_dependency_evidence(project_root, manifest_dependencies, rule):
            return rule
    return None


def build_avatar_compatibility_preflight(
    inspection: dict[str, Any],
    source_path: Path,
    selected_package: dict[str, Any] | None,
    base_avatar_name: str | None,
) -> dict[str, Any]:
    evidence_values = [source_path.name, str((inspection.get("source") or {}).get("name") or "")]
    if selected_package:
        evidence_values.append(str(selected_package.get("path") or ""))
    evidence_values.extend(dependency_scan_paths(inspection))
    detected = detect_avatar_aliases(evidence_values)
    base_canonical = canonical_avatar_name(base_avatar_name or "")
    warnings: list[str] = []
    blocking = False

    if detected and base_canonical and base_canonical in detected:
        status = "matched"
        message = f"Package appears compatible with {base_avatar_name}."
    elif detected and base_canonical and base_canonical not in detected:
        status = "mismatch"
        message = f"Package appears to target {', '.join(sorted(detected))}, not {base_avatar_name}."
        blocking = True
        warnings.append(message)
    elif detected and not base_canonical:
        status = "needs_confirmation"
        message = f"Package target model appears to be {', '.join(sorted(detected))}; select the matching avatar before import."
        warnings.append(message)
    else:
        status = "unknown"
        message = "Package target avatar could not be inferred from pathnames."
        warnings.append("Confirm this package supports the selected avatar before running Setup Outfit.")

    return {
        "schema": "vrcforge.outfit_avatar_compatibility.v1",
        "status": status,
        "baseAvatarName": (base_avatar_name or "").strip(),
        "detectedAvatarNames": sorted(detected),
        "blockingBeforeImport": blocking,
        "message": message,
        "evidence": avatar_alias_evidence(evidence_values, detected),
        "warnings": warnings,
    }


def canonical_avatar_name(value: str) -> str:
    normalized = normalize_avatar_token(value)
    for canonical, aliases in avatar_compatibility_aliases().items():
        if any(normalize_avatar_token(alias) and normalize_avatar_token(alias) in normalized for alias in aliases):
            return canonical
    return normalized


def detect_avatar_aliases(values: list[str]) -> set[str]:
    detected: set[str] = set()
    for canonical, aliases in avatar_compatibility_aliases().items():
        for value in values:
            if avatar_alias_matches(value, aliases):
                detected.add(canonical)
                break
    return detected


def avatar_alias_evidence(values: list[str], detected: set[str]) -> dict[str, list[str]]:
    evidence: dict[str, list[str]] = {}
    aliases_table = avatar_compatibility_aliases()
    for canonical in detected:
        aliases = aliases_table.get(canonical, [])
        matches = [value for value in values if avatar_alias_matches(value, aliases)]
        evidence[canonical] = sorted(dict.fromkeys(matches), key=str.lower)[:10]
    return evidence


def avatar_alias_matches(value: str, aliases: list[str]) -> bool:
    raw = (value or "").casefold()
    normalized = normalize_avatar_token(raw)
    if not raw and not normalized:
        return False
    for alias in aliases:
        alias_value = (alias or "").casefold()
        alias_normalized = normalize_avatar_token(alias_value)
        if not alias_normalized:
            continue
        if re.fullmatch(r"[a-z0-9]+", alias_normalized):
            if re.search(rf"(?<![a-z0-9]){re.escape(alias_normalized)}(?![a-z0-9])", raw):
                return True
            continue
        if alias_normalized in normalized:
            return True
    return False


def normalize_avatar_token(value: str) -> str:
    return re.sub(r"[\s_\-().\[\]{}]+", "", (value or "").casefold())


POST_IMPORT_VALIDATION_SCHEMA = "vrcforge.outfit_post_import_validation.v1"
# Unity renders a material magenta/pink when its shader reference is missing or the
# shader failed to compile (it falls back to Hidden/InternalErrorShader). These are
# the post-import signals that the outfit's shader/material support was not imported
# before the prefab.
ERROR_SHADER_TOKENS = ("hidden/internalerrorshader", "internalerror", "internal-error")


def _material_lookup(material: dict[str, Any], *names: str) -> str:
    for name in names:
        if name in material:
            text = str(material.get(name) or "").strip()
            if text:
                return text
    return ""


def material_shader_is_magenta(shader_name: str) -> bool:
    """True when a shader name indicates a missing/error (magenta) material."""
    name = (shader_name or "").strip().casefold()
    if not name:
        return True
    return any(token in name for token in ERROR_SHADER_TOKENS)


def detect_magenta_materials(inventory: Any) -> list[dict[str, Any]]:
    """Flag materials whose shader is missing or the Unity internal error shader."""
    materials = inventory.get("materials") if isinstance(inventory, dict) else None
    if not isinstance(materials, list):
        materials = []
    flagged: list[dict[str, Any]] = []
    for material in materials:
        if not isinstance(material, dict):
            continue
        shader_name = _material_lookup(material, "shader_name", "shaderName")
        if not material_shader_is_magenta(shader_name):
            continue
        flagged.append(
            {
                "materialId": _material_lookup(material, "material_id", "materialId"),
                "materialName": _material_lookup(material, "material_name", "materialName"),
                "rendererPath": _material_lookup(material, "renderer_path", "rendererPath", "item_path"),
                "meshName": _material_lookup(material, "mesh_name", "meshName"),
                "slotIndex": material.get("slot_index", material.get("slotIndex", 0)),
                "shaderName": shader_name,
                "reason": "missing_shader_reference" if not shader_name else "internal_error_shader",
            }
        )
    return flagged


def build_post_import_outfit_validation(
    inventory: Any,
    base_avatar_name: str | None = None,
) -> dict[str, Any]:
    """Post-import check: did the outfit land with broken (magenta) shaders?

    This is the validation that was missing before — the planner only warned
    *before* import. After import, a magenta material almost always means the
    shader/material support package was not imported before the outfit prefab.
    """
    magenta = detect_magenta_materials(inventory)
    affected_renderers = sorted({item["rendererPath"] for item in magenta if item.get("rendererPath")})
    status = "ok" if not magenta else "magenta_detected"
    if magenta:
        message = (
            f"{len(magenta)} material(s) imported with a missing or error shader "
            "(they render magenta/pink in Unity)."
        )
        remediation = [
            "Import the shader package (lilToon / Poiyomi / etc.) the outfit needs first.",
            "Import the outfit's material/texture support package BEFORE the clothing prefab.",
            "Re-import the outfit prefab so its materials rebind to the now-present shader.",
            "Re-run this validation; magenta count should drop to zero.",
        ]
    else:
        message = "No magenta/missing-shader materials were detected after import."
        remediation = []
    return {
        "schema": POST_IMPORT_VALIDATION_SCHEMA,
        "status": status,
        "baseAvatarName": (base_avatar_name or "").strip(),
        "magentaCount": len(magenta),
        "magentaMaterials": magenta[:50],
        "affectedRenderers": affected_renderers[:50],
        # Advisory by default at the planner layer; the dashboard validation layer
        # raises it to a blocking Error finding so a broken outfit cannot pass quietly.
        "blocking": bool(magenta),
        "message": message,
        "remediation": remediation,
    }


def infer_avatar_name_from_project(project_root: Path | None) -> str:
    if project_root is None:
        return ""
    aliases = detect_avatar_aliases([project_root.name])
    return next(iter(aliases)) if len(aliases) == 1 else ""


def read_project_manifest_dependencies(project_root: Path | None) -> dict[str, Any]:
    if project_root is None:
        return {}
    manifest_path = project_root / "Packages" / "manifest.json"
    try:
        import json

        payload = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except Exception:
        return {}
    dependencies = payload.get("dependencies") if isinstance(payload, dict) else {}
    return dependencies if isinstance(dependencies, dict) else {}


def matching_evidence(values: list[str], patterns: list[str]) -> list[str]:
    evidence: list[str] = []
    for value in values:
        normalized = value.replace("\\", "/")
        for pattern in patterns:
            if re.search(pattern, normalized, flags=re.IGNORECASE):
                evidence.append(value)
                break
    return sorted(dict.fromkeys(evidence), key=str.lower)


def project_dependency_evidence(project_root: Path | None, manifest_dependencies: dict[str, Any], rule: dict[str, Any]) -> list[str]:
    evidence: list[str] = []
    lowered_manifest = {str(key).casefold(): value for key, value in manifest_dependencies.items()}
    for package_id in rule.get("packageIds") or []:
        value = lowered_manifest.get(str(package_id).casefold())
        if value is not None:
            evidence.append(f"Packages/manifest.json:{package_id}={value}")
    if project_root is not None:
        for package_id in rule.get("packageIds") or []:
            package_folder = project_root / "Packages" / str(package_id)
            if package_folder.exists():
                evidence.append(f"Packages/{package_id}")
        for folder in rule.get("assetFolders") or []:
            candidate = project_root / str(folder).replace("/", "\\")
            if candidate.exists():
                evidence.append(str(folder).replace("\\", "/"))
    return sorted(dict.fromkeys(evidence), key=str.lower)


def select_entry(entries: Any, selected_path: str | None) -> dict[str, Any] | None:
    candidates = [entry for entry in entries or [] if isinstance(entry, dict)]
    if not candidates:
        return None
    selected = (selected_path or "").replace("\\", "/").strip("/")
    if selected:
        for entry in candidates:
            if str(entry.get("path") or "").replace("\\", "/").strip("/") == selected:
                return entry
        return None
    return candidates[0]


def resolve_selected_unitypackage_path(source_path: Path, source_type: str, selected_package: str) -> Path | None:
    if source_type == "unitypackage":
        return source_path if source_path.is_file() else None
    if source_type == "folder":
        candidate = (source_path / selected_package).resolve()
        try:
            candidate.relative_to(source_path)
        except ValueError:
            return None
        return candidate if candidate.is_file() and candidate.suffix.lower() == ".unitypackage" else None
    return None


def _inspection_for_import_queue_item(
    item: dict[str, Any], inspection: dict[str, Any], source_path: Path
) -> dict[str, Any] | None:
    entry_path = str(item.get("path") or "").replace("\\", "/").strip("/")
    source_type = str(item.get("sourceType") or "").strip().casefold()
    container_value = str(item.get("containerPath") or "").strip()
    container_path = Path(container_value).expanduser() if container_value else source_path

    def matching_package(candidate: dict[str, Any]) -> dict[str, Any] | None:
        packages = candidate.get("unityPackages")
        if not isinstance(packages, list):
            return None
        for package in packages:
            if not isinstance(package, dict):
                continue
            package_path = str(package.get("path") or "").replace("\\", "/").strip("/")
            if package_path.casefold() == entry_path.casefold():
                return package
        return None

    try:
        same_container = container_path.resolve() == source_path.resolve()
    except OSError:
        same_container = False
    if same_container:
        package = matching_package(inspection)
        if package is not None:
            return package

    actual_path = str(item.get("actualPackagePath") or "").strip()
    if actual_path:
        candidate_path = Path(actual_path).expanduser()
        if candidate_path.is_file():
            candidate = inspect_outfit_package(candidate_path)
            package = matching_package(candidate)
            if package is not None:
                return package
            packages = candidate.get("unityPackages")
            if isinstance(packages, list) and len(packages) == 1 and isinstance(packages[0], dict):
                return packages[0]

    if source_type == "folder":
        candidate_path = source_path / entry_path
        if candidate_path.is_file():
            candidate = inspect_outfit_package(candidate_path)
            packages = candidate.get("unityPackages")
            if isinstance(packages, list) and len(packages) == 1 and isinstance(packages[0], dict):
                return packages[0]
    elif source_type == "zip" and container_path.is_file():
        candidate = inspect_outfit_package(container_path)
        package = matching_package(candidate)
        if package is not None:
            return package
    return None


def expected_asset_paths_from_package(package: dict[str, Any] | None) -> list[str]:
    if not isinstance(package, dict):
        return []
    files = [item["path"] for item in package_pathname_evidence(package)
             if isinstance(item, dict) and isinstance(item.get("path"), str)]
    roots = embedded_package_roots(files)
    inventory = files + list(package.get("folderPathnamesEvidence") or [])
    paths = [path for path in inventory if is_import_destination(path, roots)]
    return sorted(dict.fromkeys(paths), key=str.casefold)


def expected_asset_paths_from_inspection(inspection: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    for package in inspection.get("unityPackages") or []:
        if isinstance(package, dict):
            paths.extend(expected_asset_paths_from_package(package))
    # A container's loose FBX/prefab entries are not destinations of the
    # selected UnityPackage. Unknown package pathnames stay unknown until
    # approval-bound inspection; they cannot fall back to another asset kind.
    if paths or inspection.get("unityPackages"):
        return sorted(dict.fromkeys(paths), key=str.lower)
    return loose_asset_paths_from_inspection(inspection)


def package_pathname_evidence(package: dict[str, Any]) -> list[Any]:
    """Return complete pathname evidence, with a legacy receipt fallback."""
    evidence = package.get("pathnamesEvidence")
    if isinstance(evidence, list):
        return evidence
    legacy = package.get("pathnames")
    return legacy if isinstance(legacy, list) else []


def loose_asset_paths_from_inspection(inspection: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    for key in ("prefabCandidates", "textures", "materials", "models", "assemblyDefinitions"):
        for item in inspection.get(key) or []:
            if isinstance(item, dict):
                path = str(item.get("path") or "").replace("\\", "/").strip("/")
                if path:
                    paths.append(path)
    return sorted(dict.fromkeys(paths), key=str.lower)


def first_prefab_path(inspection: dict[str, Any]) -> str:
    if not inspection.get("unityPackages"):
        for item in inspection.get("prefabCandidates") or []:
            if isinstance(item, dict):
                return str(item.get("path") or "")
    for path in expected_asset_paths_from_inspection(inspection):
        if path.lower().endswith(".prefab"):
            return path
    return ""


def step(step_id: str, category: str, tool: str, description: str, enabled: bool = True) -> dict[str, Any]:
    return {
        "id": step_id,
        "category": category,
        "tool": tool,
        "description": description,
        "enabled": enabled,
    }


def default_target_folder(source_path: Path) -> str:
    return f"{DEFAULT_TARGET_ROOT}/{stable_slug(source_path.stem) or 'outfit'}"


def normalize_asset_folder(value: str) -> str:
    normalized = (value or "").replace("\\", "/").strip().strip("/")
    if not normalized:
        normalized = DEFAULT_TARGET_ROOT
    if not normalized.startswith("Assets/"):
        normalized = f"{DEFAULT_TARGET_ROOT}/{stable_slug(normalized)}"
    return normalized.rstrip("/")


def stable_slug(value: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", value or "").strip("-._")
    return slug[:80] or "outfit"


def timestamp_compact() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def privacy_policy() -> dict[str, Any]:
    return {
        "localOnly": True,
        "readsAssetBinaryContentsDuringPlan": False,
        "uploadsPaidAssets": False,
        "modelContextReceivesStructuralSummaryOnly": True,
        "writeRequiresApprovalCheckpointValidationRollback": True,
    }
