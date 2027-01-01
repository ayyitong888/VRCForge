"""Derive bounded asset rollback footprints from approved, sealed imports."""
from pathlib import Path, PurePosixPath
from contextlib import ExitStack
import gzip
import tarfile
import tempfile
import zipfile

from execution_target import is_lexical_path_within, same_lexical_path
from backend.approval.import_scope import require_single_package
from prepared_archive_imports import _entry_manifest
from backend.unity.package_inventory import embedded_package_roots, is_import_destination
from outfit_package_inspector import MAX_UNITYPACKAGE_SCAN_INPUT_BYTES, _BoundedArchiveReader
from prepared_file_imports import capture_file_identity, verify_directory
from prepared_unity_execution import build_prepared_execution_plan, prepared_evidence
from outfit_import_planner import UNITY_IMPORT_CODE_PAYLOAD_SUFFIXES
from prepared_outfit_import_workflow_service import loose_outfit_refresh_arguments


def prepare_import_asset_checkpoint(project_root: Path, arguments: dict, *, verify_project, prepare=None) -> dict:
    """Inspect every imported destination; never accept a caller footprint."""
    def reject(message):
        return {"ok": False, "blocking": True, "code": "checkpoint_scope_unresolved",
                "error": message, "mutationStarted": False, "saved": False}

    try:
        evidence = prepared_evidence(arguments)
        calls = build_prepared_execution_plan(arguments)
        require_single_package(calls)
        project = verify_project(evidence["projectIdentity"])
        if not same_lexical_path(project, project_root):
            raise ValueError("The sealed import targets another project.")
        plan = evidence.get("plan") or {}
        if evidence.get("kind") != plan.get("kind"):
            raise ValueError("The sealed import kind differs from its plan.")
        destinations = set()
        directories = set()
        code_bearing_paths = []
        package_roots = set()
        imports_embedded_package = False

        def canonical(name):
            if not is_import_destination(name, package_roots):
                raise ValueError(f"Import rollback destination is outside approved asset roots: {name!r}")
            target = project_root / name
            if not is_lexical_path_within(target, project_root) or target.resolve() != target:
                raise ValueError(f"Import rollback destination escapes project: {name!r}")
            return target

        def include(name, *, folder=False):
            target = canonical(name)
            if folder:
                if target.exists() and not target.is_dir():
                    raise ValueError("An import folder conflicts with an existing file.")
                if not target.exists():
                    directories.add(name)
            else:
                if target.exists() and not target.is_file():
                    raise ValueError("An imported file conflicts with an existing directory.")
                destinations.add(name)
            if name not in package_roots:
                destinations.add(name + ".meta" if not name.endswith(".meta") else name)
            parent = PurePosixPath(name).parent
            while len(parent.parts) > 1:
                parent_name = parent.as_posix()
                parent_path = canonical(parent_name)
                if not parent_path.exists():
                    directories.add(parent_name)
                    if parent_name not in package_roots:
                        destinations.add(parent_name + ".meta")
                elif not parent_path.is_dir():
                    raise ValueError("An import parent conflicts with an existing file.")
                parent = parent.parent

        refresh = ("vrc_refresh_asset_database", {
            "projectPath": evidence["projectIdentity"]["projectPath"],
            "resolvePackages": False, "packageResolveTimeoutSeconds": 120,
        })
        if evidence["kind"] == "loose_prefab_copy":
            loose = evidence["loosePlan"]
            loose_refresh = loose_outfit_refresh_arguments(
                refresh[1]["projectPath"], loose, arguments.get("avatarTexturePaths"),
            )
            if calls != [(refresh[0], loose_refresh)]:
                raise ValueError("The loose import's sealed Core calls changed.")
            for name in loose_refresh.get("avatarTextureAssets", []):
                if canonical(name + ".meta").exists():
                    raise ValueError("An approved new avatar texture's destination metadata already exists.")
            if not same_lexical_path(verify_directory(loose["project"], label="Unity project"), project_root):
                raise ValueError("The loose import project changed.")
            verify_directory(loose["assets"], label="Unity Assets")
            for item in loose["files"]:
                target = item["target"]
                target_relative_path = target["targetRelativePath"]
                if PurePosixPath(target_relative_path).suffix.casefold() in UNITY_IMPORT_CODE_PAYLOAD_SUFFIXES:
                    code_bearing_paths.append(target_relative_path)
                for identity in target.get("parentIdentities", []):
                    verify_directory(identity, label="Import parent")
                for name in [target_relative_path, *target.get("absentParentRelativePaths", [])]:
                    candidate = canonical(name)
                    if candidate.exists():
                        raise ValueError("An approved absent import destination appeared.")
                include(target_relative_path)
        elif evidence["kind"] in {"unitypackage_import", "unitypackage_import_sequence"}:
            queue = evidence["queue"]
            if not queue or len(calls) != len(queue) + 1 or calls[-1] != refresh:
                raise ValueError("The sealed package queue is incomplete.")
            for index, item in enumerate(queue):
                identity = item["identity"]
                package = Path(identity["path"])
                tool, request = calls[index]
                if (tool != "vrc_import_unitypackage" or request.get("unityPackagePath") != str(package)
                        or request.get("projectPath") != refresh[1]["projectPath"]):
                    raise ValueError("A sealed package call differs from its approved source.")
                package_roots = embedded_package_roots(item.get("expectedAssetPaths") or [])
                imports_embedded_package |= bool(package_roots)
                if item.get("packageSource"):
                    folders = set(item["folderAssetPaths"])
                    for name in item["expectedAssetPaths"]:
                        if PurePosixPath(name).suffix.casefold() in UNITY_IMPORT_CODE_PAYLOAD_SUFFIXES:
                            code_bearing_paths.append(name)
                        include(name, folder=name in folders)
                    continue
                seen = set()
                with ExitStack() as resources:
                    materialization_index = item.get("materializationIndex")
                    if materialization_index is None:
                        capture_file_identity(package, label="Import package")
                        incoming = resources.enter_context(package.open("rb"))
                    else:
                        facts_list = evidence.get("materializations")
                        if (type(materialization_index) is not int or not isinstance(facts_list, list)
                                or not 0 <= materialization_index < len(facts_list)):
                            raise ValueError("The nested package materialization index is invalid.")
                        facts = facts_list[materialization_index]
                        if facts.get("schema") != "vrcforge.prepared-zip-materialization.v1":
                            raise ValueError("The nested package materialization facts are invalid.")
                        selected = facts.get("selected")
                        if not isinstance(selected, list) or len(selected) != 1:
                            raise ValueError("The nested package must bind exactly one ZIP member.")
                        selected = selected[0]
                        parent = verify_directory(facts["tempParent"], label="Materialization temp parent")
                        target_name = selected["targetName"]
                        if Path(target_name).name != target_name or target_name in {"", ".", ".."}:
                            raise ValueError("The nested package target name is invalid.")
                        if package != parent / target_name or package.exists() or package.is_symlink():
                            raise ValueError("The nested package target differs from its selected ZIP member.")
                        source = Path(facts["sourceIdentity"]["path"])
                        capture_file_identity(source, label="Archive source")
                        handle = resources.enter_context(source.open("rb"))
                        container = resources.enter_context(zipfile.ZipFile(handle))
                        # The producer seals only the selected member(s). Rebuild that
                        # same bounded manifest at checkpoint time; comparing against
                        # every companion file in the outer ZIP rejects valid
                        # selected-only imports before the member hash is checked.
                        manifest = _entry_manifest(
                            container,
                            selected_paths={str(selected["path"])},
                            max_uncompressed_bytes=None,
                            hash_contents=False,
                        )
                        member = next(row for row in manifest if row["path"] == selected["path"])
                        incoming = resources.enter_context(container.open(member["zipPath"]))
                    spool = resources.enter_context(tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024))
                    if incoming.read(2) == b"\x1f\x8b":
                        incoming.seek(0)
                        decoded = resources.enter_context(gzip.GzipFile(fileobj=incoming))
                    else:
                        incoming.seek(0)
                        decoded = incoming
                    bounded = _BoundedArchiveReader(decoded, MAX_UNITYPACKAGE_SCAN_INPUT_BYTES)
                    while chunk := bounded.read(1024 * 1024):
                        spool.write(chunk)
                    spool.seek(0)
                    archive = resources.enter_context(tarfile.open(fileobj=spool, mode="r:"))
                    members = archive.getmembers()
                    if len(members) > 200000:
                        raise ValueError("The package exceeds the bounded footprint scan.")
                    if len({member.name.casefold() for member in members}) != len(members):
                        raise ValueError("The package contains duplicate archive members.")
                    for member in members:
                        if not member.isfile() or not member.name.endswith("/pathname"):
                            continue
                        with archive.extractfile(member) as source:
                            name = source.read(32769).decode("utf8").strip()
                        canonical(name)
                        if name.casefold() in seen:
                            raise ValueError("The package contains duplicate asset paths.")
                        seen.add(name.casefold())
                        # Importing code can run arbitrary asset callbacks; a
                        # pathname list cannot prove their write footprint. Keep
                        # scanning the sealed archive for identity/path checks,
                        # then use the established full-project snapshot below.
                        if PurePosixPath(name).suffix.casefold() in UNITY_IMPORT_CODE_PAYLOAD_SUFFIXES:
                            code_bearing_paths.append(name)
                        prefix = member.name.rsplit("/", 1)[0]
                        if name in package_roots:
                            folder = True
                        else:
                            meta = archive.getmember(prefix + "/asset.meta")
                            with archive.extractfile(meta) as source:
                                folder = b"folderAsset: yes" in source.read(32768)
                        if not folder:
                            payload = archive.getmember(prefix + "/asset")
                            if not payload.isfile():
                                raise ValueError("A package file has no regular payload.")
                        include(name, folder=folder)
                if not seen:
                    raise ValueError("The package has no complete asset footprint.")
        else:
            raise ValueError("This import kind has no proven asset footprint.")
        if not destinations:
            raise ValueError("The import has no bounded file footprint.")
        large_import = len(destinations) > 4096
        if imports_embedded_package:
            expected_scope = "full_project" if large_import else "embedded_package_additions"
            if (plan.get("riskFacts", {}).get("checkpointScope") != expected_scope
                    or any(not path.startswith("Packages/") for path in destinations)):
                raise ValueError("Embedded package additions need a separate exact-scope import plan.")
            for name in destinations:
                target = project_root / name
                if target.resolve() != target or target.exists():
                    raise ValueError(f"Embedded package import would overwrite a file or traverse a link: {name}")
        def inspect(files):
            evidence = prepare(project_root, checkpoint_files=files) if prepare else {"ok": True}
            if evidence.get("ok") is True:
                return {**evidence, "assetIdentityReadbackRequired": True}
            return evidence

        if large_import:
            inspected = inspect(None)
            if inspected.get("ok") is not True:
                return inspected
            return {**inspected, "ok": True, "checkpointScope": "full_project",
                    "estimatedCheckpointFileCount": len(destinations),
                    "archiveScopeReason": "large_import_full_project"}
        if imports_embedded_package:
            inspected = inspect(sorted(destinations))
            if inspected.get("ok") is not True:
                return inspected
            return {**inspected, "ok": True, "archiveScopeReason": "embedded_package_additions", "assetFootprint": {
                "schema": "vrcforge.asset_checkpoint_footprint.v1", "embeddedPackageRoots": sorted(embedded_package_roots(destinations)),
                "archiveFiles": [], "archiveAbsentFiles": sorted(destinations), "archiveAbsentDirectories": sorted(directories),
            }}
        risk_facts = plan.get("riskFacts") if isinstance(plan, dict) else None
        if code_bearing_paths:
            sealed_code_scope = (
                isinstance(risk_facts, dict)
                and risk_facts.get("codeBearingPackage") is True
                and risk_facts.get("fullProjectCheckpointRequired") is True
                and risk_facts.get("checkpointScope") == "full_project"
                and risk_facts.get("recommendedRiskLevel") == "high"
                and risk_facts.get("mediumEligible") is False
                and isinstance(risk_facts.get("reasonCodes"), list)
                and "code_bearing_package_requires_full_project_checkpoint" in risk_facts["reasonCodes"]
            )
            if not sealed_code_scope:
                raise ValueError(
                    "The sealed import plan predates code-bearing full-project scope classification; re-plan and approve it again."
                )
            inspected = inspect(None)
            if inspected.get("ok") is not True:
                return inspected
            return {
                **inspected,
                "ok": True,
                "checkpointScope": "full_project",
                "codeBearingPaths": sorted(set(code_bearing_paths)),
                "archiveScopeReason": "code_bearing_package_full_project",
            }
        existing, absent = [], []
        for name in sorted(destinations):
            target = canonical(name)
            if target.is_file():
                existing.append(name)
            elif not target.exists():
                absent.append(name)
            else:
                raise ValueError("The import footprint contains a non-file destination.")
        inspected = inspect(sorted(destinations))
        if inspected.get("ok") is not True:
            return inspected
        return {**inspected, "ok": True, "assetFootprint": {
            "schema": "vrcforge.asset_checkpoint_footprint.v1",
            "archiveFiles": existing, "archiveAbsentFiles": absent,
            "archiveAbsentDirectories": sorted(directories),
        }, "archiveScopeReason": "sealed_import_complete_asset_footprint"}
    except (KeyError, TypeError, ValueError, RuntimeError, OSError, tarfile.TarError, zipfile.BadZipFile, EOFError, StopIteration) as exc:
        return reject(str(exc))
