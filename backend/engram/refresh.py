"""Pull a dependency manifest and request only changed file payloads on the Core read lane."""
from __future__ import annotations

import json

from .bindings import Bindings
from .index import key, save, stored


def refresh(project, client, stopped, progress=None):
    run = {}

    def request(phase, **params):
        if stopped():
            raise InterruptedError("stopped")
        response = client.engram_page(dict(run, phase=phase, **params))
        if not isinstance(response, dict) or response.get("error") or response.get("isError"):
            raise ValueError((response or {}).get("error") or "engram_page_failed")
        if stopped():
            raise InterruptedError("stopped")
        return response

    def payload(phase, **params):
        response = request(phase, **params)
        chunks = [response["json"]]
        while "offset" in response:
            response = request("chunk", offset=response["offset"])
            chunks.append(response["json"])
        return json.loads("".join(chunks))

    run["run"] = request("start")["run"]
    manifest = {}
    while True:
        block = request("manifest")
        manifest.update((row["path"], row) for row in block["entries"])
        if progress:
            progress(phase="manifest", manifestCount=len(manifest))
        if not block["more"]:
            break
    changed, warm = [], []
    incomplete = set()
    touched = set()
    with project.lock:
        db = project.db
        old = dict(db.execute("SELECT path,stamp FROM files WHERE source='unity'"))
        for path, row in manifest.items():
            if not row["dirty"] and row["hash"] and row["hash"] == old.get(path):
                warm.append(path)
            else:
                changed.append(path)
        removed = old.keys() - manifest.keys()
        project.needs_refresh = True
        for path in warm:
            if stopped():
                raise InterruptedError("stopped")
            if path not in project.resident:
                found = False
                for node in stored(db, source="unity", path=path):
                    project.put(dict(node, revalidated=True))
                    found = True
                if not found:
                    project.partial_files.add(path)
                project.resident.add(path)
            if path in project.partial_files:
                incomplete.add(path)
    if progress:
        progress(phase="assets", reusedFiles=len(warm), changedFiles=len(changed), serializedFiles=0)
    for start in range(0, len(changed), 16):
        batch = changed[start:start+16]
        files = payload("assets", paths=batch)["files"]
        if [f["path"] for f in files] != batch:
            raise ValueError("incomplete_asset_page")
        for file in files:
            path, h, nodes = file["path"], file["hash"], file["nodes"]
            if h != manifest[path]["hash"]:
                raise ValueError("dependency_changed")
            partial = file.get("partial") or any(n.get("partial") for n in nodes)
            dirty = manifest[path]["dirty"] or any(n["dirty"] or not n.get("goid") for n in nodes)
            with project.lock, db:
                if stopped():
                    raise InterruptedError("stopped")
                project.partial_files.discard(path)
                for identity in list(project.reverse.get(path, ())):
                    if project.nodes[identity]["path"] == path:
                        touched.add(identity)
                        project.forget(identity)
                db.execute("DELETE FROM assets WHERE path=? AND source='unity'", (path,))
                db.execute("DELETE FROM files WHERE path=? AND source='unity'", (path,))
                for node in nodes:
                    if not dirty:
                        project.causes.expire(db, project.root, key(node), h)
                        save(db, node)
                    else:
                        node["partial"] = True
                    touched.update(project.put(node))
                # An unsupported, unchanged file yields no nodes. Keep this negative
                # observation partial, but retry real read errors on the next pull.
                if not dirty and h and not file.get("error") and (not file.get("partial") or not nodes):
                    db.execute("INSERT INTO files VALUES (?,'unity',?)", (path, h))
                    project.resident.add(path)
                if dirty or partial or not h or not nodes:
                    incomplete.add(path)
                    project.partial_files.add(path)

        if progress:
            progress(serializedFiles=start + len(batch))
    scene = []
    phase = "scene"
    while True:
        block = payload(phase)
        scene.extend(block["nodes"])
        if progress:
            progress(phase="scene", sceneBindings=len(scene))
        if block["partial"]:
            incomplete.add("scene")
        if not block["more"]:
            break
        phase = "objects"
    if not request("finish").get("ok"):
        raise ValueError("snapshot_changed")
    with project.lock, db:
        if stopped():
            raise InterruptedError("stopped")
        for path in removed:
            project.partial_files.discard(path)
            project.resident.discard(path)
            db.execute("DELETE FROM assets WHERE path=? AND source='unity'", (path,))
            db.execute("DELETE FROM files WHERE path=? AND source='unity'", (path,))
        incoming = {key(node) for node in scene}
        for identity in project.scene_keys - incoming:
            project.forget(identity)
            touched.add(identity)
        for path in removed:
            for identity in list(project.reverse.get(path, ())):
                if project.nodes[identity]["path"] == path:
                    project.forget(identity)
                    touched.add(identity)
        for node in scene:
            previous = project.nodes.get(key(node))
            if not previous or any(previous.get(k) != value for k, value in node.items()):
                touched.update(project.put(node))
        project.bindings = Bindings()
        project.bindings.build(project.nodes, scene)
        project.mark(touched)
        project.stale = False
        project.needs_refresh = "scene" in incomplete
    return dict(reusedFiles=len(warm), serializedFiles=len(changed), removedFiles=len(removed),
                sceneBindings=len(scene), partialPaths=sorted(incomplete), manifestCount=len(manifest))
