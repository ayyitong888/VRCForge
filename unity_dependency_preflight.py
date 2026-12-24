from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable


# Avatar readiness requires both official SDK packages. The Avatar package
# normally declares Base as a VPM dependency, but both identities are required
# here so partial or stale project metadata cannot produce a false green.
VRCHAT_SDK_PACKAGE_IDS = ["com.vrchat.avatars", "com.vrchat.base"]
NEWTONSOFT_PACKAGE_IDS = ["com.unity.nuget.newtonsoft-json"]


def validation_project_type(project_path: str | Path) -> str:
    """Classify the configured project's VRChat SDK modules from manifests and packages."""
    root = Path(project_path)
    if not root.is_dir():
        return "unknown"
    found_manifest = False
    dependencies: set[str] = set()
    for relative in ("Packages/vpm-manifest.json", "Packages/manifest.json", "Packages/packages-lock.json"):
        try:
            manifest = json.loads((root / relative).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if not isinstance(manifest, dict):
            continue
        found_manifest = True
        for key in ("dependencies", "locked"):
            values = manifest.get(key)
            if isinstance(values, dict):
                dependencies.update(str(package_id) for package_id in values)
    packages = root / "Packages"
    for package in ("com.vrchat.worlds", "com.vrchat.avatars"):
        if (packages / package).is_dir():
            dependencies.add(package)
    has_world = "com.vrchat.worlds" in dependencies
    has_avatar = "com.vrchat.avatars" in dependencies
    if has_world and has_avatar:
        return "avatar_world"
    if has_world:
        return "world"
    if has_avatar:
        return "avatar"
    return "unity" if found_manifest else "unknown"


def _detect_required_packages(
    project_path: Path,
    package_ids: list[str],
    detect_package: Callable[[Path, list[str]], dict[str, Any]],
) -> tuple[bool | None, dict[str, Any]]:
    """Detect every required package while preserving one representative result."""

    infos = [detect_package(project_path, [package_id]) for package_id in package_ids]
    installed = (
        True if infos and all(info.get("installed") is True for info in infos)
        else False if any(info.get("installed") is False for info in infos)
        else None
    )
    matching = [info for info in infos if info.get("installed") is installed]
    representative = dict(next(
        (info for info in matching if info.get("resolution") != "pending"), matching[0] if matching else {},
    ))
    read_errors = []
    for info in infos:
        for error in info.get("readErrors") or []:
            if error not in read_errors:
                read_errors.append(error)
    if read_errors:
        representative["readErrors"] = read_errors
    conflicts = [
        {"packageId": info["packageId"], "installedVersion": info["version"], "lockedVersion": info["lockedVersion"]}
        for info in infos if info.get("resolution") == "version_mismatch"
    ]
    if conflicts:
        representative["versionConflicts"] = conflicts
    if installed is False:
        representative["missingPackageIds"] = [
            name for name, info in zip(package_ids, infos) if info.get("installed") is False
        ]
    return installed, representative


def build_unity_dependency_preflight_report(
    project_path: Path,
    *,
    detect_package: Callable[[Path, list[str]], dict[str, Any]],
) -> dict[str, Any]:
    """Report supported project package prerequisites before Core connection."""

    checks: dict[str, dict[str, Any]] = {}
    specs = (
        ("base", "VRChat Base", ["com.vrchat.base"]),
        ("vrchatSdk", "VRChat Avatar SDK", VRCHAT_SDK_PACKAGE_IDS),
        ("worlds", "VRChat Worlds SDK", ["com.vrchat.worlds", "com.vrchat.base"]),
        ("newtonsoft", "Newtonsoft JSON", NEWTONSOFT_PACKAGE_IDS),
    )
    for key, title, package_ids in specs:
        installed, info = _detect_required_packages(project_path, list(package_ids), detect_package)
        package_status = "installed" if installed else "missing" if installed is False else "unknown"
        if info.get("resolution") == "pending":
            package_status = "pending"
        elif (key == "newtonsoft" and package_status == "missing"
              and checks["vrchatSdk"]["status"] in {"installed", "pending"}
              and not (project_path / "Packages" / "packages-lock.json").is_file()):
            # SDK manifests may not be on disk before Unity resolves the graph.
            installed = None
            package_status = "pending"
        check = {
            "status": package_status,
            "title": title,
            "packageIds": list(package_ids),
            "installed": installed,
            "packageId": str(info.get("packageId") or ""),
            "version": str(info.get("version") or ""),
            "source": str(info.get("source") or ""),
        }
        if info.get("declaredBy"):
            check["declaredBy"] = info["declaredBy"]
        if info.get("readErrors"):
            check["readErrors"] = info["readErrors"]
        if package_status == "pending":
            check["message"] = f"Unity has not confirmed resolution of {title} in this project."
        elif info.get("versionConflicts") and installed:
            check["status"] = "unknown"
            check["versionConflicts"] = info["versionConflicts"]
            check["message"] = f"{title} is present but its version differs from the VPM lock."
        elif package_status == "unknown":
            check["message"] = info.get("warning") or "Project metadata does not establish the package state."
        elif package_status == "missing":
            check["missingPackageIds"] = info["missingPackageIds"]
            check["message"] = f"Missing {title} package in the selected project: {', '.join(info['missingPackageIds'])}."
        else:
            suffix = f" {check['version']}" if check["version"] else ""
            check["message"] = f"{title} is detected{suffix}."
        checks[key] = check

    # Worlds ships these integrations inside its package, without standalone package IDs.
    worlds = checks["worlds"]
    for key, title, relative in (
        ("udonSharp", "UdonSharp", "UdonSharp/Runtime/UdonSharp.Runtime.asmdef"),
        ("clientSim", "ClientSim", "ClientSim/Runtime/VRC.ClientSim.asmdef"),
    ):
        locations = [project_path / "Packages" / "com.vrchat.worlds"]
        locations.extend((project_path / "Library/PackageCache").glob("com.vrchat.worlds@*"))
        state = worlds["status"]
        if state == "installed":
            state = "installed" if any((path / "Integrations" / relative).is_file() for path in locations) else "missing"
        checks[key] = {"title": title, "status": state,
                       "installed": None if state in ("pending", "unknown") else state == "installed"}

    def keys(state):
        return ["vrchat_sdk" if key == "vrchatSdk" else key
                for key, value in checks.items() if value["status"] == state]

    pending, unknown = keys("pending"), keys("unknown")
    status = "unknown" if unknown else "pending" if pending else "ok"
    return {
        "ready": True if status == "ok" else None,
        "status": status,
        "blockerCode": "",
        "message": "Unity Core includes JSON. Avatar and World SDKs are optional.",
        "missing": [],
        "optionalMissing": keys("missing"),
        "unknown": unknown,
        "pending": pending,
        "checks": checks,
    }
