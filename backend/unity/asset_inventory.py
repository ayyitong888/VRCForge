"""Read saved project assets as a batch. Object IDs are local to one file."""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path
import re
from typing import Any

import yaml
from PIL import Image

from backend.common.paths import authorized_path

UNITY_HEADER = re.compile(r"^--- !u!([0-9]+) &(-?[0-9]+)(?: stripped)?[ \t]*\r?$", re.MULTILINE)
_BASE_LOADER = getattr(yaml, "CBaseLoader", yaml.BaseLoader)


def _ref(value: Any) -> str:
    if isinstance(value, dict) and not value.get("guid"):
        return str(value.get("fileID", ""))
    return ""


def _fields(body: dict, *keys: str) -> dict:
    return {k: body[k] for k in keys if k in body}


def _prefab(objects: dict[str, tuple[str, dict]]) -> dict:
    names = {key: body.get("m_Name") for key, (kind, body) in objects.items() if kind == "GameObject"}
    transforms = {key: (_ref(body.get("m_GameObject")), _ref(body.get("m_Father")))
                  for key, (kind, body) in objects.items() if kind in {"Transform", "RectTransform"}}
    by_owner = {owner: key for key, (owner, _) in transforms.items() if owner}
    paths: dict[str, str] = {}
    descendants: dict[str, int] = defaultdict(int)
    for key in transforms:
        cursor, ancestors, parts = key, set(), []
        while cursor in transforms and cursor not in ancestors:
            ancestors.add(cursor)
            owner, cursor = transforms[cursor]
            if not names.get(owner):
                break
            parts.append(names[owner])
            if cursor == "0":
                paths[key] = "/".join(reversed(parts))
                for parent in ancestors - {key}:
                    descendants[parent] += 1
                break

    def owner_path(data: dict) -> str | None:
        return paths.get(by_owner.get(_ref(data.get("m_GameObject")), ""))

    components, bones, colliders, nested = [], [], [], []
    for key, (kind, data) in objects.items():
        if kind == "PrefabInstance":
            nested.append({"fileID": key, "source": data.get("m_SourcePrefab")})
        if "m_GameObject" not in data:
            continue
        row = {"fileID": key, "type": kind, "path": owner_path(data),
               **_fields(data, "m_GameObject", "m_Script", "m_EditorClassIdentifier",
                         "animator", "layerType", "pathMode", "parameters")}
        components.append(row)
        if kind != "MonoBehaviour":
            continue
        if {"pull", "spring", "colliders"} <= data.keys() and isinstance(data["colliders"], list):
            root = _ref(data.get("rootTransform"))
            if root == "0":
                root = by_owner.get(_ref(data.get("m_GameObject")), "")
            refs = []
            for collider in data["colliders"]:
                target = objects.get(_ref(collider))
                refs.append({**collider, "path": owner_path(target[1])} if target else collider)
            bones.append({**row, "rootTransform": data.get("rootTransform"), "rootPath": paths.get(root),
                          "descendantCount": descendants[root] if root in paths else None, "colliders": refs})
        if {"shapeType", "radius"} <= data.keys():
            colliders.append({**row, **_fields(data, "shapeType", "radius", "height", "position", "rootTransform")})
    referenced = {_ref(collider) for bone in bones for collider in bone["colliders"]}
    # Contact senders and receivers also expose shapeType/radius. Only include
    # shapes with a PhysBone relationship or PhysBone-specific shape fields.
    colliders = [c for c in colliders if c["fileID"] in referenced
                 or {"insideBounds", "bonesAsSpheres"} & objects[c["fileID"]][1].keys()]
    return {"hierarchy": [{"fileID": key, "name": name, "path": paths.get(by_owner.get(key, ""))}
                          for key, name in names.items()],
            "components": components, "nestedPrefabs": nested,
            "physBoneCandidates": bones, "colliderCandidates": colliders,
            "physBoneCandidateCount": len(bones), "colliderCandidateCount": len(colliders),
            "colliderSlots": sum(len(bone["colliders"]) for bone in bones),
            "unresolvedTransforms": sorted(transforms.keys() - paths.keys())}


def _summarize(path: Path) -> dict:
    text = path.read_text(encoding="utf-8-sig")
    headers = UNITY_HEADER.findall(text)
    if not headers:
        raise ValueError("No Unity text object headers; binary assets are unsupported.")
    documents = yaml.load_all(UNITY_HEADER.sub("---", text), Loader=_BASE_LOADER)
    objects: dict[str, tuple[str, dict]] = {}
    menus, controllers, states, clips = [], [], [], []
    for (_, key), document in zip(headers, documents, strict=True):
        if key in objects or not isinstance(document, dict) or len(document) != 1:
            raise ValueError(f"Duplicate or malformed Unity object {key}.")
        kind, data = next(iter(document.items()))
        if not isinstance(data, dict):
            raise ValueError(f"Invalid Unity object body {key}.")
        objects[key] = kind, data
        row = {"fileID": key, "name": data.get("m_Name")}
        if kind == "MonoBehaviour" and isinstance(data.get("controls"), list):
            menus.append({**row, "controls": [_fields(c, "name", "type", "parameter", "subParameters",
                                                      "value", "subMenu") for c in data["controls"] if isinstance(c, dict)]})
        elif kind == "AnimatorController":
            controllers.append({**row, "parameters": data.get("m_AnimatorParameters", []),
                                "layers": [_fields(layer, "m_Name", "m_StateMachine")
                                           for layer in data.get("m_AnimatorLayers", []) if isinstance(layer, dict)]})
        elif kind == "AnimatorState":
            states.append({**row, "motion": data.get("m_Motion")})
        elif kind == "AnimationClip":
            bindings = [dict(curveType=prop, **_fields(curve, "path", "attribute", "classID", "script"))
                        for prop, curves in data.items() if prop.endswith("Curves") and isinstance(curves, list)
                        for curve in curves if isinstance(curve, dict) and "path" in curve]
            clips.append({**row, "bindings": bindings})
    result = {"objectCount": len(objects), "menus": menus, "controllers": controllers,
              "states": states, "clips": clips}
    if path.suffix.lower() in {".prefab", ".unity"}:
        result.update(_prefab(objects))
    return result


def _inspect(root: Path, name: str) -> dict:
    path = authorized_path(name, [root])
    with_meta = path.with_name(path.name + ".meta")
    metadata = {}
    if with_meta.is_file():
        with authorized_path(with_meta, [root]).open(encoding="utf-8-sig") as stream:
            metadata = yaml.load(stream, Loader=_BASE_LOADER)
        if not isinstance(metadata, dict):
            raise ValueError("Invalid Unity metadata.")
    guid = metadata.get("guid")
    if guid is not None and not isinstance(guid, str):
        raise ValueError("Invalid asset GUID in Unity metadata.")
    if path.suffix.lower() in {".prefab", ".unity", ".asset", ".controller", ".anim"}:
        return {"guid": guid, **_summarize(path)}
    with Image.open(path) as image:
        width, height = image.size
    importer = metadata.get("TextureImporter")
    return {"guid": guid, "width": width, "height": height, "sourceBytes": path.stat().st_size,
            "importer": _fields(importer, "textureType", "maxTextureSize", "textureFormat", "textureCompression",
                                "compressionQuality", "crunchedCompression", "mipmaps", "streamingMipmaps",
                                "sRGBTexture", "platformSettings") if isinstance(importer, dict) else None}


def inspect_saved_assets(root: Path, names: list[str]) -> dict:
    if not isinstance(names, list) or not 1 <= len(names) <= 256:
        raise ValueError("Supply from 1 to 256 assetPaths.")
    assets, by_guid = [], defaultdict(list)
    for name in names:
        parts = name.replace("\\", "/").split("/")
        if parts[0] not in ("Assets", "Packages") or ".." in parts or ":" in name:
            raise ValueError("assetPaths must remain inside the selected project under Assets or Packages.")
        try:
            result = _inspect(root, name)
            if result.get("guid"):
                by_guid[result["guid"]].append(name)
            assets.append({"ok": True, "assetPath": name, **result})
        except (OSError, ValueError, yaml.YAMLError, Image.DecompressionBombError) as exc:
            assets.append({"ok": False, "assetPath": name, "error": str(exc)})
    failed = sum(not row["ok"] for row in assets)
    return {"ok": failed == 0, "source": "saved_project_files", "mutationStarted": False,
            "unityLoadVerified": False, "assets": assets, "failedCount": failed, "pathsByGuid": dict(by_guid),
            "unchecked": ["Unsaved editor state, nested prefab expansion and runtime type identity",
                          "PhysBone and collider candidates use serialized field shapes; descendant counts include all resolved child transforms",
                          "GUIDs outside the requested files and imported animation or texture state"]}
