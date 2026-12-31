"""Read saved Unity YAML only. No editor launch, imports, or project-local cache."""
from __future__ import annotations

import json
import os
from pathlib import Path

import yaml

from backend.common.file_change_time import file_change_time_ns
from backend.common.paths import authorized_path, path_is_reparse_or_link
from backend.unity.asset_inventory import UNITY_HEADER, _prefab, _ref
from backend.unity.import_readback import import_meta_guid
from .index import encode, save


_YAML_ASSETS = {".prefab", ".unity", ".asset", ".controller", ".overridecontroller", ".anim", ".mat"}
_UDON_BACKING = "_udonSharpBackingUdonBehaviour"


def _symbols(body):
    # Unity serializes UdonSharpBehaviour's backing link before the derived
    # component fields. Do not interpret the binary public-variable payload.
    if _UDON_BACKING in body:
        keys = iter(body)
        for name in keys:
            if name == _UDON_BACKING:
                yield from keys
                break
    if "serializedUdonProgramAsset" in body and "sourceCsScript" in body:
        entries = (body.get("serializationData") or {}).get("SerializationNodes") or []
        for entry, field in zip(entries, entries[1:]):
            if (entry.get("Name") == "$v" and "UdonSharp.Compiler.FieldDefinition," in entry.get("Data", "")
                    and field.get("Name") == "<Name>k__BackingField" and field.get("Data")):
                yield field["Data"]


def _references(value, prefix="", visited=None):
    if visited is None:
        visited = set()
    if not isinstance(value, (list, dict)) or id(value) in visited:
        return
    visited.add(id(value))
    if isinstance(value, dict) and value.get("fileID") not in (None, "0"):
        yield prefix, value
    else:
        for name, child in (value.items() if isinstance(value, dict) else enumerate(value)):
            yield from _references(child, f"{prefix}.{name}" if prefix else str(name), visited)


def _prefab_root_name(objects, component):
    # A variant can serialize only its source link and overrides. Do not borrow
    # a sibling's name or treat a nested instance's name as its complete path.
    _, owner = objects.get(_ref(component.get("m_GameObject")), (None, {}))
    source = owner.get("m_CorrespondingSourceObject") or {}
    _, instance = objects.get(_ref(owner.get("m_PrefabInstance")), (None, {}))
    changes = instance.get("m_Modification") or {}
    if not source.get("guid") or not source.get("fileID") or _ref(changes.get("m_TransformParent")) != "0":
        return None
    names = {item["value"] for item in changes.get("m_Modifications") or ()
             if item.get("propertyPath") == "m_Name" and item.get("value")
             and all((item.get("target") or {}).get(k) == source[k] for k in ("guid", "fileID"))}
    return names.pop() if len(names) == 1 else None


def _parse(path, rel, guid, paths, stopped):
    with path.open(encoding="utf-8-sig") as stream:
        first = stream.readline(256)
        if not first.startswith(("%YAML", "--- !u!")):
            raise ValueError("not_unity_yaml")
        text = first + stream.read()
    headers = UNITY_HEADER.findall(text)
    if not headers:
        raise ValueError("not_unity_yaml")
    documents = yaml.load_all(UNITY_HEADER.sub("---", text), Loader=getattr(yaml, "CBaseLoader", yaml.BaseLoader))
    objects = {}
    for (_, file_id), document in zip(headers, documents, strict=True):
        if stopped():
            raise InterruptedError("stopped")
        if not isinstance(document, dict) or len(document) != 1 or file_id in objects:
            raise ValueError("invalid_object")
        kind, fields = next(iter(document.items()))
        if not isinstance(fields, dict):
            raise ValueError("invalid_fields")
        objects[file_id] = (kind, fields)
    hierarchy = _prefab(objects) if path.suffix.lower() in {".unity", ".prefab"} else {}
    names = {row["fileID"]: row.get("path") for group in ("hierarchy", "components")
             for row in hierarchy.get(group, ())}
    modes = {body.get("m_WriteDefaultValues") for kind, body in objects.values() if kind == "AnimatorState"}
    for file_id, (kind, body) in objects.items():
        if stopped():
            raise InterruptedError("stopped")
        identity = f"yaml:{guid}:{file_id}"
        node = dict(goid=identity, path=rel, type=kind, guid=guid, edges=[], assets=[], issues=[],
                    partial=True, coverage="saved_yaml", gameObjectPath=names.get(file_id))
        if path.suffix.lower() == ".unity":
            node["scenePath"] = rel
        edges = node["edges"]
        symbols = set()
        if kind == "MonoBehaviour":
            if {"expressionsMenu", "expressionParameters", "baseAnimationLayers", "specialAnimationLayers"} <= body.keys():
                avatar = names.get(file_id) or _prefab_root_name(objects, body)
                node["root"] = avatar or rel
                if avatar:
                    node["avatarPath"] = node["gameObjectPath"] = avatar
            if {"programSource", "serializedProgramAsset"} <= body.keys():
                node["root"] = rel
            symbols = set(_symbols(body))
            for name in sorted(symbols):
                edges.append(["symbol", identity, name, None])
        for field, ref in _references(body):
            owner = (ref.get("guid") or guid).lower()
            symbol, _, subfield = field.partition(".")
            if symbol in symbols:
                field = f"{symbol}[{subfield}]" if subfield else symbol
            edge = ["udon_var_ref" if symbol in symbols else "reference",
                    f"yaml:{owner}:{ref['fileID']}", field, None]
            if owner != guid:
                edge.extend([owner, paths.get(owner)])
                node["assets"].append(paths.get(owner) or owner)
            edges.append(edge)
        if kind in {"AnimatorStateTransition", "AnimatorTransition"}:
            for condition in body.get("m_Conditions") or ():
                if name := condition.get("m_ConditionEvent"):
                    edges.append(["condition", identity, name, None])
        if kind == "Mesh":
            for channel in (body.get("m_Shapes") or {}).get("channels") or ():
                if name := channel.get("name"):
                    edges.append(["blendshape", identity, name, None])
        if kind == "AnimatorController" and {"0", "1"}.issubset(modes):
            node["issues"].append(["mixed_write_defaults", identity])
        for param in body.get("m_AnimatorParameters") or body.get("parameters") or ():
            if isinstance(param, dict):
                name = param.get("m_Name") or param.get("name") or param.get("nameOrPrefix")
                if name:
                    parameter_type = param.get("m_Type") or param.get("syncType") or param.get("valueType")
                    edges.append(["parameter", identity, name, None, parameter_type])
        if kind == "AnimationClip":
            seen = set()
            for field, curves in body.items():
                if field.endswith("Curves") and isinstance(curves, list):
                    for curve in curves:
                        if not isinstance(curve, dict) or "attribute" not in curve or "path" not in curve:
                            continue
                        binding = f"{curve['path']}|{curve.get('classID', '')}|{curve['attribute']}"
                        if binding not in seen:
                            edges.append(["drives", None, binding, None, identity])
                            seen.add(binding)
        node["assets"] = sorted(set(node["assets"]))
        yield node


def _stamp(path, meta, guid):
    info = path.stat()
    return [guid, info.st_ino, info.st_size, info.st_mtime_ns, file_change_time_ns(path, info), meta.stat().st_mtime_ns]


def _inventory(root, assets, stopped, failures):
    paths, candidates = {}, {}
    for folder, dirs, files in os.walk(assets, onerror=lambda error: failures.append(str(error))):
        if stopped():
            raise InterruptedError("stopped")
        parent = Path(folder)
        dirs[:] = [d for d in dirs if not path_is_reparse_or_link(parent / d)]
        for name in files:
            if stopped():
                raise InterruptedError("stopped")
            if name.endswith(".meta"):
                continue
            path = parent / name
            meta = parent / (name + ".meta")
            rel = path.relative_to(root).as_posix()
            supported = path.suffix.lower() in _YAML_ASSETS
            if path_is_reparse_or_link(meta) or path_is_reparse_or_link(path) or not path.is_file():
                if supported:
                    failures.append(rel)
                continue
            try:
                # The importer may include nested references. Only the top-level
                # GUID identifies this asset, including unparsed dependencies.
                with authorized_path(meta, [root]).open("rb") as stream:
                    guid = next((g for line in stream if (g := import_meta_guid(line))), None)
                if not guid:
                    failures.append(rel)
                    continue
                if guid in paths:
                    other = paths[guid]
                    if other:
                        failures.append(other)
                        candidates.pop(other, None)
                    paths[guid] = None
                    failures.append(rel)
                    continue
                paths[guid] = rel
                if supported:
                    candidates[rel] = _stamp(path, meta, guid)
            except OSError:
                failures.append(rel)
    return paths, candidates


def _current(previous, stamp, paths):
    if not previous or not previous.startswith("["):
        return False
    saved, dependencies = json.loads(previous)
    return saved == stamp and all(paths.get(guid) == rel for guid, rel in dependencies.items())


def _discard(db, rel):
    db.execute("DELETE FROM assets WHERE path=? AND source='offline'", (rel,))
    db.execute("DELETE FROM files WHERE path=? AND source='offline'", (rel,))


def index_saved(project, stopped, progress, require_grant):
    root = Path(project.root)
    assets = authorized_path(root / "Assets", [root])
    if not assets.is_dir() or not authorized_path(root / "ProjectSettings/ProjectVersion.txt", [root]).is_file():
        raise ValueError("not_unity_project")
    failures = []
    paths, candidates = _inventory(root, assets, stopped, failures)
    require_grant()
    with project.lock:
        db = project.db
        previous = dict(db.execute("SELECT path,stamp FROM files WHERE source='offline'"))
    reused = parsed = 0
    for rel, stamp in candidates.items():
        if stopped():
            raise InterruptedError("stopped")
        if _current(previous.get(rel), stamp, paths):
            reused += 1
            progress(parsed=parsed, reused=reused, total=len(candidates))
            continue
        require_grant()
        try:
            path = authorized_path(root / rel, [root])
            guid = stamp[0]
            nodes = list(_parse(path, rel, guid, paths, stopped))
            if _stamp(path, path.with_name(path.name + ".meta"), guid) != stamp:
                raise ValueError("changed_during_read")
            # If the target moves, the referring file has not changed. Keep the
            # resolved dependency paths with this file's resumable checkpoint.
            dependencies = {edge[4]: edge[5] for node in nodes for edge in node["edges"]
                            if edge[0] in {"reference", "udon_var_ref"} and len(edge) == 6}
            encoded_stamp = encode(stamp)
            require_grant()
            with project.lock, db:
                _discard(db, rel)
                for node in nodes:
                    if stopped():
                        raise InterruptedError("stopped")
                    save(db, node, "offline", encoded_stamp)
                db.execute("INSERT INTO files VALUES (?,'offline',?)", (rel, encode([stamp, dependencies])))
            parsed += 1
        except InterruptedError:
            raise
        except (OSError, ValueError, TypeError, AttributeError, KeyError, RecursionError, yaml.YAMLError):
            failures.append(rel)
            require_grant()
            with project.lock, db:
                _discard(db, rel)
        progress(parsed=parsed, reused=reused, total=len(candidates))
    require_grant()
    with project.lock, db:
        for rel in previous.keys() - candidates.keys():
            if stopped():
                raise InterruptedError("stopped")
            _discard(db, rel)
    return dict(sourceProject=project.root, parsed=parsed, reused=reused, total=len(candidates),
                partial=True, coverage="Assets/saved_yaml", unconfirmed=failures,
                unchecked=["binary assets", "nested prefab expansion", "unsaved scene bindings",
                           "runtime Udon values", "SDK build output", "Unity dependency hashes"])
