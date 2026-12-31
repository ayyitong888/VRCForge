"""One project, one SQLite connection and one editor binding interval."""
from __future__ import annotations

from collections import defaultdict, deque
from pathlib import Path
import sqlite3
from threading import RLock

from .bindings import Bindings
from .causal_cache import CausalCache, observations, operations
from .index import drive_keys, issues, key, lookup_term, observed_root, open_store, page, project_rows, save, stored, terms


class Project:
    def __init__(self, root: str, path: Path):
        self.root, self.path = root, path
        self.lock = RLock()
        self.causes = CausalCache()
        self._db = None
        self.cursor = {}
        self.last = {}
        self.retired = set()
        self.nodes = {}
        self.scene_keys = set()
        self.resident = set()
        self.partial_files = set()
        self.owners = {}
        self.live = defaultdict(set)
        self.handles = {}
        self.transient = set()
        self.reverse = defaultdict(set)
        self.bindings = Bindings()
        self.revision = 0
        self.changes = deque(maxlen=256)
        self.horizon = 0
        self.stale = True
        self.needs_refresh = True
        self.asset_count = self.conflict_count = 0
        self.roots = defaultdict(set)

    @property
    def db(self):
        if self._db is None:
            db = open_store(self.path)
            try:
                self.causes.load(db)
            except Exception:
                db.close()
                raise
            self._db = db
        return self._db

    def close(self):
        with self.lock:
            if self._db is not None:
                self._db.close()
                self._db = None

    def clear(self):
        with self.lock:
            if self.path.exists():
                with self.db as db:
                    db.execute("DELETE FROM assets")
                    db.execute("DELETE FROM files")
                    self.causes.clear(db, self.root)
            self.close()

    def detach(self, *, gap=True):
        if self.cursor:
            self.last = self.cursor
        for identity in self.scene_keys | self.transient:
            self.forget(identity)
        # Numeric instance IDs can be reused. Retire their interval without
        # traversing resident assets or deleting equally named semantic terms.
        self.owners.clear()
        self.live.clear()
        self.handles.clear()
        self.bindings = Bindings()
        self.changes.clear()
        self.revision += 1
        self.horizon = self.revision
        self.cursor = {}
        self.needs_refresh = True
        self.stale |= gap

    def forget(self, identity):
        node = self.nodes.pop(identity, None)
        if not node:
            return
        if identity in self.bindings.inputs:
            self.bindings = Bindings()
        if node["scene"]:
            self.scene_keys.discard(identity)
        else:
            self.resident.discard(node["path"])
        self.transient.discard(identity)
        if self.owners.get(node["id"]) == identity:
            del self.owners[node["id"]]
        for handle in self.handles.pop(identity, ()):
            entries = self.live[handle]
            entries.discard(identity)
            if not entries:
                del self.live[handle]
        for term in node["_terms"]:
            entries = self.reverse[term]
            entries.discard(identity)
            if not entries:
                del self.reverse[term]
        self.asset_count -= int(not node["scene"])
        self.conflict_count -= len(node["_issues"])
        if root := observed_root(node):
            roots = self.roots[root]
            roots.discard(identity)
            if not roots:
                del self.roots[root]

    def put(self, node):
        identity = key(node)
        prior = self.owners.get(node["id"])
        changed = {identity}
        if prior and prior != identity:
            changed.update((prior, *self.reverse.get(prior, ()), *self.live.get(node["id"], ())))
        for old in changed:
            self.forget(old)
        refs = set(terms(node))
        handles = {h for h in (node["id"], *node["watch"], *(e[3] for e in node["edges"])) if h and h != identity}
        if handles:
            self.handles[identity] = handles
            for handle in handles:
                self.live[handle].add(identity)
            self.owners[node["id"]] = identity
        refs.discard(None)
        refs.discard("")
        drives = defaultdict(list)
        for term, edge in drive_keys(node["edges"]):
            drives[term].append(edge)
        node = dict(node, _terms=refs, _issues=issues(node), _drives=drives)
        self.nodes[identity] = node
        if node["scene"]:
            self.scene_keys.add(identity)
        else:
            if node.get("dirty") or not node.get("hash"):
                self.transient.add(identity)
            if node.get("partial"):
                self.partial_files.add(node["path"])
        for term in refs:
            self.reverse[term].add(identity)
        self.asset_count += int(not node["scene"])
        self.conflict_count += len(node["_issues"])
        if root := observed_root(node):
            self.roots[root].add(identity)
        return changed

    def mark(self, changed):
        if changed:
            self.revision += 1
            if len(self.changes) == self.changes.maxlen:
                self.horizon = self.changes[0][0]
            self.changes.append((self.revision, sorted(changed)))

    def position(self):
        return dict(self.cursor, revision=self.revision) if self.cursor else {}

    def invalidate(self, delta):
        changed = set()
        if delta.get("sceneReset"):
            changed.update(self.scene_keys)
        paths = delta.get("paths", ())
        if delta.get("resync") and not (paths or delta.get("dirty") or delta.get("sceneReset")):
            # Oversized journal events carry no object or path to invalidate.
            self.stale = True
        for handle in delta.get("dirty", ()):
            changed.update(self.live.get(handle, ()))
        for path in paths:
            changed.update(self.reverse.get(path, ()))
        for identity in changed:
            self.forget(identity)
        if paths or delta.get("resync") or changed:
            self.needs_refresh = True
        return changed

    def accept(self, node):
        if not node["scene"] and node.get("goid") and node.get("hash") and not node["dirty"]:
            self.causes.expire(self.db, self.root, node["goid"], node["hash"])
            save(self.db, node)
        return self.put(node)

    def receive(self, sync):
        with self.lock:
            if not isinstance(sync, dict) or not sync.get("session"):
                self.detach()
                return False
            try:
                cursor = {k: sync[k] for k in ("session", "editorEpoch", "sceneEpoch", "seq")}
                cursor["instance"] = sync.get("instance")
                previous = self.cursor
                start, end = sync["from"], sync["seq"]
                last = previous or self.last
                if cursor["session"] in self.retired:
                    return False
                if last and last["session"] != cursor["session"]:
                    if (last.get("instance") and cursor["instance"] == last["instance"]
                            and cursor["editorEpoch"] < last["editorEpoch"]):
                        return False
                    self.retired.add(last["session"])
                    self.detach()
                    previous = {}
                elif last and (cursor["sceneEpoch"] < last["sceneEpoch"] or end < last["seq"]):
                    return False
                if previous and end == previous["seq"] and previous["sceneEpoch"] == cursor["sceneEpoch"]:
                    return False
                refresh = start == -1
                if start == -1:
                    self.detach(gap=not previous or previous["sceneEpoch"] == cursor["sceneEpoch"])
                elif (not previous or previous["sceneEpoch"] != cursor["sceneEpoch"]
                      or previous["editorEpoch"] != cursor["editorEpoch"] or start > previous["seq"]):
                    self.detach()
                    return True
                rows = sync.get("changes", ())
                if start != -1 and len(rows) != end - start:
                    self.detach()
                    return True
                for seq, delta in enumerate(rows, end - len(rows) + 1):
                    if previous and seq <= previous["seq"]:
                        continue
                    changed = self.invalidate(delta)
                    refresh |= bool(delta.get("paths") or delta.get("resync"))
                    if proof := delta.get("asset"):
                        identity = proof["goid"]
                        self.causes.expire(self.db, self.root, identity, proof["hash"])
                        saved = next((n for n in stored(self.db, identity, source="unity")
                                      if key(n) == identity and n["hash"] == proof["hash"]), None)
                        if saved:
                            changed.update(self.put(dict(saved, **proof, revalidated=True)))
                        else:
                            self.forget(identity)
                            changed.add(identity)
                            refresh = True
                    if node := delta.get("node"):
                        with self.db:
                            changed.update(self.accept(node))
                    self.mark(changed)
                self.cursor = cursor
                if not last and rows and not any(d.get("resync") for d in rows):
                    self.stale = False
                return refresh
            except (KeyError, ValueError, TypeError, AttributeError, IndexError, sqlite3.Error, OSError):
                self.detach()
                return False

    def select(self, term):
        if not term:
            return self.nodes.values()
        keys = self.reverse.get(term, set())
        if live := self.live.get(term):
            keys = keys | live
        return (self.nodes[k] for k in keys)

    def query(self, params):
        with self.lock:
            out = dict(source="engram_cached", sourceProject=self.root, observed=False, items=[],
                       stale=self.stale, partial=self.needs_refresh, asOf=self.position(),
                       coverage=["unity"], freshness="stale" if self.stale else "editor_snapshot")
            if params.get("mode") == "diff_since":
                prior = params.get("previousResultId") or {}
                seq = prior.get("seq") if isinstance(prior, dict) else None
                revision = prior.get("revision") if isinstance(prior, dict) else None
                if (not self.cursor or type(seq) is not int or seq > self.cursor["seq"]
                        or type(revision) is not int or not self.horizon <= revision <= self.revision
                        or any(prior.get(k) != self.cursor[k] for k in ("session", "editorEpoch", "sceneEpoch"))):
                    return {**out, "gap": True}
                keys = sorted({k for n, batch in self.changes if n > revision for k in batch})
                return {**out, "observed": True, **page(keys, params), "unchanged": not keys}
            term = lookup_term(params)
            selection = self.select(term)
            if params.get("mode") == "drivers_of" and term:
                target, field = term if isinstance(term, tuple) and len(term) == 2 else (term, None)
                resolved = self.bindings.targets.get(target, target)
                if resolved in self.bindings.by_property:
                    selection = (dict(goid=edge[4], path=self.nodes[edge[4]]["path"], edges=[edge],
                                      _bound=True, _issues=[])
                                 for edge in self.bindings.drivers(target, field))
            if params.get("mode") == "avatar_map" and term in self.bindings.members:
                selection = (self.nodes[k] for k in self.bindings.members[term] if k in self.nodes)
            result = project_rows(selection, params)
            result["partial"] |= self.needs_refresh
            return {**out, **result}

    def overview(self):
        with self.lock:
            if not self.nodes:
                return None
            return dict(source="engram_cached", assets=self.asset_count,
                        conflicts=self.conflict_count + self.bindings.conflicts,
                        stale=self.stale, partial=self.needs_refresh or bool(self.partial_files), roots=list(self.roots)[:10],
                        rootCount=len(self.roots))

    @staticmethod
    def signature(node):
        return [node["type"], node.get("hash"), node.get("assets"),
                sorted({e[2] for e in node["edges"] if e[0] == "component"})]

    def signatures(self, arguments):
        with self.lock:
            if self.stale or not self.cursor:
                return {}
            targets = {t: self.bindings.targets[t] for t, op, *_ in operations(arguments)
                       if op == "blend" and t in self.bindings.targets and arguments.get("_authoring")}
            normalized = self.bindings.normalize(arguments, targets)
            signatures = {target: self.signature(self.nodes[target]) for target, *_ in operations(normalized)
                          if target in self.nodes and not self.nodes[target].get("partial")}
            if targets:
                signatures["_targets"] = targets
            return signatures

    def warnings(self, arguments, tool):
        with self.lock:
            if not tool or self.stale or not self.cursor:
                return []
            if self._db is None and self.path.is_file():
                self.db  # Load saved corrections even when this scene has no persistent assets.
            result = []
            for target, op, values, typ in operations(self.bindings.normalize(arguments)):
                node = self.nodes.get(target)
                if not node or node.get("partial"):
                    continue
                facts = list(self.bindings.warnings(self.nodes, target, op, values, typ))
                facts.extend(self.causes.lookup(self.root, tool, target, self.signature(node), op, typ, values))
                if facts:
                    result.append({"target": target, "facts": facts[:4]})
            return result[:3]

    def outcome(self, tool, arguments, receipt, signatures):
        if not tool or not isinstance(receipt, dict) or receipt.get("preview") is True:
            return
        with self.lock:
            if signatures is None:
                signatures = self.signatures(arguments)
            arguments = self.bindings.normalize(arguments, signatures.get("_targets", {}))
            for field in observations(arguments, receipt):
                if isinstance(field, dict) and (signature := signatures.get(field.get("objectId"))):
                    self.causes.record(self.db, self.root, tool, arguments, receipt, field, signature)
