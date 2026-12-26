"""Observed Core deltas. Scene instances never survive the editor observation interval."""
from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import sqlite3
from threading import RLock

from .causal_cache import CausalCache


def _root(path):
    return os.path.normcase(os.path.abspath(path)) if path else ""


def _ids(value):
    """Exact identities only. Paths, chat text and names cannot select a node."""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            pending.extend(item.values())
        elif isinstance(item, (list, tuple)):
            pending.extend(item)
        elif isinstance(item, str) and item.startswith("GlobalObjectId_V1-"):
            yield item


def _key(node):
    return node.get("goid") or "live:" + node["id"]


@dataclass
class _View:
    cursor: dict = field(default_factory=dict)
    nodes: dict = field(default_factory=dict)
    owners: dict = field(default_factory=dict)
    reverse: dict = field(default_factory=lambda: defaultdict(set))
    changes: deque = field(default_factory=lambda: deque(maxlen=256))
    retired: set = field(default_factory=set)
    horizon: int = 0
    last: dict = field(default_factory=dict)

    def discard(self):
        if self.cursor:
            self.last = self.cursor.copy()
        self.nodes.clear()
        self.owners.clear()
        self.reverse.clear()
        self.changes.clear()
        self.cursor.clear()

    @staticmethod
    def dependencies(node):
        yield node["id"]
        yield node["path"]
        yield from node["watch"]
        yield from node["assets"]
        for edge in node["edges"]:
            yield edge[1]
            yield edge[3]

    def forget(self, key):
        node = self.nodes.pop(key, None)
        if node:
            self.owners.pop(node["id"], None)
            for dep in self.dependencies(node):
                if dep and dep in self.reverse:
                    refs = self.reverse[dep]
                    refs.discard(key)
                    if not refs:
                        del self.reverse[dep]

    def update(self, delta, seq):
        changed = set()
        for dep in (*delta.get("dirty", ()), *delta.get("paths", ())):
            changed.update(self.reverse.get(dep, ()))
        for key in changed:
            self.forget(key)
        node = delta.get("node")
        if node:
            key = _key(node)
            prior = self.owners.get(node["id"])
            if prior and prior != key:
                # Saving or moving between scenes can replace a persistent id without an Undo event.
                obsolete = {prior, *self.reverse.get(prior, ()), *self.reverse.get(node["id"], ())}
                for old in obsolete:
                    self.forget(old)
                changed.update(obsolete)
            if self.nodes.get(key) != node:
                self.forget(key)
                self.nodes[key] = node
                self.owners[node["id"]] = key
                for dep in self.dependencies(node):
                    if dep:
                        self.reverse[dep].add(key)
                changed.add(key)
        if changed:
            if len(self.changes) == self.changes.maxlen:
                self.horizon = self.changes[0][0]
            self.changes.append((seq, sorted(changed)))
        return node if node and _key(node) in changed else None

    def select(self, target):
        if not target:
            return self.nodes.values()
        return [self.nodes[k] for k in sorted({target} | self.reverse.get(target, set())) if k in self.nodes]


def _issues(node):
    drivers = defaultdict(set)
    for edge in node["edges"]:
        if edge[0] == "drives" and edge[1]:
            drivers[edge[1], edge[2]].add(edge[4])
    return [*node["issues"], *[["multiple_drivers", key, prop, sorted(sources)]
                              for (key, prop), sources in drivers.items() if len(sources) > 1]]


class StructuralGraph:
    def __init__(self, directory: Path):
        self.path = directory / "structure.sqlite3"
        self.views = {}
        self.lock = RLock()
        self.causes = CausalCache()
        self.db = None

    def _database(self):
        if self.db is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(self.path, check_same_thread=False, timeout=0)
            try:
                db.execute("""CREATE TABLE IF NOT EXISTS assets (
                    project TEXT, id TEXT, hash TEXT, data TEXT, PRIMARY KEY(project,id))""")
                self.causes.load(db)
            except Exception:
                db.close()
                raise
            self.db = db
        return self.db

    def close(self):
        with self.lock:
            if self.db is not None:
                self.db.close()
                self.db = None
            self.views.clear()
            self.causes.rows.clear()

    def clear(self, project):
        with self.lock:
            root = _root(project)
            self.views.pop(root, None)
            try:
                if self.db is not None or self.path.exists():
                    db = self._database()
                    with db:
                        db.execute("DELETE FROM assets WHERE project=?", (root,))
                        self.causes.clear(db, root)
            except (sqlite3.Error, OSError, ValueError):
                return False
            return True

    def cursor(self, project):
        with self.lock:
            view = self.views.get(_root(project))
            return view.cursor.copy() if view else {}

    def gap(self, project):
        with self.lock:
            if project is None:
                for view in self.views.values():
                    view.discard()
            elif view := self.views.get(_root(project)):
                view.discard()

    def receive(self, project, sync):
        root = _root(project)
        if not root:
            return
        with self.lock:
            view = self.views.setdefault(root, _View())
            if not isinstance(sync, dict) or not sync.get("session"):
                view.discard()
                return
            try:
                cursor = {key: sync[key] for key in ("session", "editorEpoch", "sceneEpoch", "seq")}
                cursor["instance"] = sync.get("instance")
                previous = view.cursor
                start, end = sync["from"], sync["seq"]
                if cursor["session"] in view.retired:
                    return
                last = previous or view.last
                if last and last["session"] != cursor["session"]:
                    if (last.get("instance") and cursor.get("instance") == last["instance"]
                            and cursor["editorEpoch"] < last["editorEpoch"]):
                        return
                    view.retired.add(last["session"])
                    view.discard()
                elif last and (cursor["sceneEpoch"] < last["sceneEpoch"] or end < last["seq"]):
                    return
                if previous and end == previous["seq"] and previous["sceneEpoch"] == cursor["sceneEpoch"]:
                    return
                if start == -1:
                    view.discard()
                    view.horizon = end
                elif (not previous or previous["sceneEpoch"] != cursor["sceneEpoch"]
                      or previous["editorEpoch"] != cursor["editorEpoch"] or start > previous["seq"]):
                    view.discard()
                    return
                rows = sync.get("changes", ())
                if start != -1 and len(rows) != end - start:
                    view.discard()
                    return
                disk = []
                for index, delta in enumerate(rows, end - len(rows) + 1):
                    if previous and index <= previous["seq"]:
                        continue
                    if proof := delta.get("asset"):
                        # This path is reached only on a complete, clean Core revalidation.
                        current = view.nodes.get(proof["goid"])
                        if (current and current["id"] == proof["id"] and not current["dirty"]
                                and current.get("hash") == proof["hash"]):
                            continue
                        row = self._database().execute(
                            "SELECT data FROM assets WHERE project=? AND id=? AND hash=?",
                            (root, proof["goid"], proof["hash"])).fetchone()
                        if row:
                            facts = json.loads(row[0])
                            facts["edges"] = [[kind, obj, prop, None, *rest]
                                              for kind, obj, prop, *rest in facts["edges"]]
                            view.update({"node": {**facts, **proof, "scene": False, "watch": [],
                                                  "dirty": 0, "revalidated": True}}, index)
                        else:
                            view.update({"dirty": [proof["id"]]}, index)
                        continue
                    node = view.update(delta, index)
                    if node and not node["scene"] and node.get("goid") and node.get("hash") and not node["dirty"] and not node.get("partial"):
                        # Never persist session-local handles, arbitrary tool receipts or chat content.
                        facts = {k: node[k] for k in ("goid", "path", "type", "assets", "issues")}
                        facts["edges"] = [[kind, obj, field, *extra] for kind, obj, field, _, *extra in node["edges"]
                                          if obj and not obj.startswith("live:")]
                        disk.append((root, node["goid"], node["hash"], json.dumps(facts, separators=(",", ":"))))
                if disk or (rows and self.db is None):
                    db = self._database()
                    with db:
                        db.executemany("INSERT OR REPLACE INTO assets VALUES (?,?,?,?)", disk)
                view.cursor = cursor
            except (KeyError, ValueError, TypeError, AttributeError, IndexError, sqlite3.Error, OSError):
                view.discard()

    def query(self, params):
        root = _root(params.get("projectPath") or params.get("projectRoot"))
        mode = params.get("mode", "summary")
        target = params.get("target")
        with self.lock:
            view = self.views.get(root)
            out = {"source": "engram_cached", "observed": False, "items": []}
            if not view or not view.cursor:
                return out
            out["asOf"] = view.cursor.copy()
            if mode == "diff_since":
                prior = params.get("previousResultId") or {}
                seq = prior.get("seq") if isinstance(prior, dict) else None
                if (type(seq) is not int or not view.horizon <= seq <= view.cursor["seq"]
                        or any(prior.get(k) != view.cursor[k] for k in ("session", "editorEpoch", "sceneEpoch"))):
                    return {**out, "gap": True}
                keys = sorted({key for n, batch in view.changes if n > seq for key in batch})
                return {**out, "observed": True, "items": keys[:16], "truncated": len(keys) > 16,
                        "unchanged": not keys}
            remaining = 1550
            for node in view.select(target):
                out["observed"] = True
                if node.get("revalidated"):
                    out["revalidated"] = True
                if node.get("partial"):
                    out["partial"] = True
                key = _key(node)
                if mode in ("drivers_of", "dependents_of"):
                    rows = ([key, *edge[:3], *edge[4:]] for edge in node["edges"]
                            if (mode != "drivers_of" or edge[0] == "drives")
                            and (not target or edge[1] == target)
                            and (not params.get("property") or edge[2] == params["property"]))
                elif mode == "wd_audit":
                    rows = ([key, *issue] for issue in node["issues"] if issue[0] == "mixed_write_defaults")
                else:
                    rows = [[key, node["type"], node["path"], len(node["edges"]), _issues(node)[:3]]]
                for row in rows:
                    remaining -= len(json.dumps(row, ensure_ascii=False).encode()) + 1
                    if remaining < 0:
                        return {**out, "truncated": True}
                    out["items"].append(row)
            return out

    def overview(self, project):
        with self.lock:
            view = self.views.get(_root(project))
            if not view or not view.nodes:
                return None
            result = {"source": "engram_cached", "seq": view.cursor["seq"], "nodes": len(view.nodes)}
            node = next(reversed(view.nodes.values()))
            result["last"] = [_key(node), node["type"], node["path"]]
            result["issues"] = list(dict.fromkeys(i[0] for i in _issues(node)))[:3]
            return result

    def warnings(self, project, data, seen=None, tool=None):
        root = _root(project)
        with self.lock:
            view = self.views.get(root)
            if not view or not view.nodes:
                return []
            result = []
            for target in dict.fromkeys(_ids(data)):
                for node in view.select(target):
                    key = _key(node)
                    if seen is not None and key in seen:
                        continue
                    issues = _issues(node)
                    if tool and target == key:
                        issues.extend(self.causes.lookup(root, tool, target, self._signature(node), data))
                    if issues:
                        result.append({"target": key, "facts": issues[:4]})
                        if seen is not None:
                            seen.add(key)
                    if len(result) == 3:
                        return result
            return result

    @staticmethod
    def _signature(node):
        return [node["type"], node.get("hash"), node.get("assets"),
                sorted({e[2] for e in node["edges"] if e[0] == "component"})]

    def signatures(self, project, arguments):
        with self.lock:
            view = self.views.get(_root(project))
            if not view or not view.nodes:
                return {}
            return {key: self._signature(view.nodes[key]) for key in set(_ids(arguments))
                    if key in view.nodes and not view.nodes[key].get("partial")}

    def outcome(self, project, tool, arguments, receipt, signatures=None):
        if not tool or not isinstance(receipt, dict) or receipt.get("preview") is True:
            return
        root = _root(project)
        with self.lock:
            if signatures is None:
                signatures = self.signatures(project, arguments)
            try:
                for field in receipt.get("fieldObservations", [receipt]):
                    signature = signatures.get(field.get("objectId"))
                    if signature:
                        self.causes.record(self._database(), root, tool, arguments, receipt, field, signature)
            except (sqlite3.Error, OSError, TypeError, ValueError, AttributeError, OverflowError):
                return
