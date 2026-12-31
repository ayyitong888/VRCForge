"""Exact postings for immutable Unity assets and ephemeral editor bindings."""
from __future__ import annotations

from collections import defaultdict
import json
import sqlite3


def key(node):
    return node.get("goid") or "live:" + node["id"]


def yaml_identity(identity):
    # Unity GlobalObjectId combines asset GUID and local file ID. A nonzero
    # prefab instance id is a different object and must never be collapsed.
    fields = identity.split("-")
    if len(fields) == 5 and fields[0] == "GlobalObjectId_V1" and fields[-1] == "0":
        return "yaml:" + fields[2] + ":" + fields[3]
    return identity


def terms(node):
    yield key(node)
    if key(node).startswith("GlobalObjectId_V1-"):
        yield yaml_identity(key(node))
    for field in ("path", "scenePath", "avatarPath", "gameObjectPath", "root", "type", "guid"):
        if node.get(field):
            yield node[field]
    yield from node["assets"]
    for edge in node["edges"]:
        kind, target, prop = edge[:3]
        if target:
            yield target
        if kind == "drives":
            path, _, name = prop.rpartition("|")
            renderer = path.rpartition("|")[0]
            yield renderer
            yield name
            yield (renderer, name)
            if target:
                yield (target, name)
        elif kind.startswith("udon_") or kind == "symbol":
            name = prop.split(":")[-1].split("[")[0]
            yield name
            yield ("symbol", name, None)
            if kind == "udon_var_ref":
                yield from edge[4:6]
        elif kind in ("parameter", "condition"):
            yield prop
            yield ("parameter", prop, None)
        elif kind in ("blendshape", "feature", "binding", "clip", "prefab", "fx"):
            yield prop
        elif kind == "reference":
            yield from edge[4:6]


def issues(node):
    drivers = defaultdict(set)
    for edge in node["edges"]:
        if edge[0] == "drives":
            drivers[edge[1], edge[2]].add(edge[4])
    return [*node["issues"], *[["multiple_drivers", target, prop, sorted(sources)]
                              for (target, prop), sources in drivers.items() if len(sources) > 1]]


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def open_store(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, check_same_thread=False)
    try:
        db.executescript("""
            PRAGMA foreign_keys=ON;
            CREATE TABLE IF NOT EXISTS assets(
                id TEXT PRIMARY KEY, path TEXT, hash TEXT, data TEXT, source TEXT, stamp TEXT,
                alias TEXT, root TEXT, conflicts INTEGER);
            CREATE INDEX IF NOT EXISTS by_path ON assets(path);
            CREATE INDEX IF NOT EXISTS confirmed ON assets(alias,path) WHERE alias IS NOT NULL;
            CREATE INDEX IF NOT EXISTS by_conflict ON assets(conflicts DESC,id,source,root,path);
            CREATE VIEW IF NOT EXISTS catalog AS SELECT id,path,source,root,conflicts FROM assets a
                WHERE source='unity' OR NOT EXISTS (
                    SELECT 1 FROM assets u WHERE u.alias=a.id AND u.path=a.path);
            CREATE TABLE IF NOT EXISTS postings(
                term TEXT, id TEXT REFERENCES assets(id) ON DELETE CASCADE, PRIMARY KEY(term,id));
            CREATE INDEX IF NOT EXISTS by_node ON postings(id);
            CREATE TABLE IF NOT EXISTS drivers(
                term TEXT, id TEXT REFERENCES assets(id) ON DELETE CASCADE, edge TEXT,
                PRIMARY KEY(term,id,edge));
            CREATE INDEX IF NOT EXISTS driver_owner ON drivers(id);
            CREATE TABLE IF NOT EXISTS files(
                path TEXT, source TEXT, stamp TEXT, PRIMARY KEY(path,source));
        """)
        return db
    except Exception:
        db.close()
        raise


def drive_keys(edges):
    for edge in edges:
        if edge[0] == "drives":
            renderer, _, name = edge[2].rsplit("|", 2)
            yield (renderer, name), edge
            if edge[1]:
                yield (edge[1], name), edge


def observed_root(node):
    # A SceneAsset alone says nothing about the presence of a World or Avatar.
    return node.get("root") if node["type"] != "UnityEditor.SceneAsset" else None


def save(db, node, source="unity", stamp=None):
    # Persist structural facts only. A live instance id is meaningless on the next load.
    stable = {k: node[k] for k in ("goid", "path", "type", "assets", "issues", "hash", "root",
              "scenePath", "gameObjectPath", "avatarPath", "partial", "guid", "coverage") if k in node}
    stable["edges"] = [[kind, target, prop, None, *extra]
                       for kind, target, prop, _, *extra in node["edges"]
                       if not (target or "").startswith("live:")]
    identity = stable["goid"]
    alias = yaml_identity(identity)
    db.execute("INSERT OR REPLACE INTO assets VALUES (?,?,?,?,?,?,?,?,?)",
               (identity, node["path"], node.get("hash"), encode(stable), source, stamp,
                alias if alias != identity else None, observed_root(node), len(issues(stable))))
    db.executemany("INSERT INTO postings VALUES (?,?)",
                   ((encode(term), identity) for term in set(terms(stable)) if term))
    db.executemany("INSERT OR IGNORE INTO drivers VALUES (?,?,?)",
                   ((encode(term), identity, encode(edge)) for term, edge in drive_keys(stable["edges"])))


def stored(db, target=None, *, source=None, path=None):
    # Prefer the confirmed object only where the same lookup also has a YAML
    # observation. Uncovered fields, files and offline-only reads remain intact.
    confirmed = set()
    for node in _stored(db, target, source, path):
        if not source:
            identity = node["path"], yaml_identity(node["goid"])
            if node["origin"] == "unity":
                confirmed.add(identity)
            elif identity in confirmed:
                continue
        yield node


def _stored(db, target, source, path):
    if isinstance(target, tuple) and len(target) == 2 and not source and not path:
        for ident, rel, origin, edge in db.execute(
                "SELECT d.id,a.path,a.source,d.edge FROM drivers d JOIN assets a ON d.id=a.id WHERE d.term=? ORDER BY a.source DESC",
                (encode(target),)):
            yield dict(goid=ident, path=rel, edges=[json.loads(edge)], issues=[], origin=origin, partial=True)
        return
    sql = "SELECT data,source FROM assets WHERE 1"
    args = []
    if target:
        sql += " AND id IN (SELECT id FROM postings WHERE term=?)"
        args.append(encode(target))
    if source:
        sql += " AND source=?"
        args.append(source)
    if path:
        sql += " AND path=?"
        args.append(path)
    if not source:
        sql += " ORDER BY source DESC"
    for data, origin in db.execute(sql, args):
        node = json.loads(data)
        yield dict(node, id=node["goid"], scene=False, watch=[], dirty=0, origin=origin)


def lookup_term(params):
    for argument, kind in (("symbol", "symbol"), ("parameterName", "parameter")):
        if params.get(argument):
            return (kind, params[argument], None)
    target = next((params.get(k) for k in ("target", "goid", "assetPath", "gameObjectPath",
                   "avatarPath", "scenePath", "parameterName", "rendererPath", "symbol") if params.get(k)), None)
    if params.get("mode") == "drivers_of" and target and params.get("property"):
        return (target, params["property"].rsplit("|", 1)[-1])
    return target


def _window(params):
    return max(0, int(params.get("cursor", 0))), min(200, max(1, int(params.get("limit", 32))))


def _page(items, total, end):
    more = end < total
    return dict(items=items, total=total, truncated=more, nextCursor=end if more else None)


def page(rows, params):
    start, limit = _window(params)
    return _page(rows[start:start+limit], len(rows), start+limit)


def saved_summary(db, params):
    # Read full edge payloads only for the requested page, never the entire project.
    offset, limit = _window(params)
    counts = dict(db.execute("SELECT source,count(*) FROM catalog GROUP BY source"))
    rows = db.execute("""SELECT data FROM assets WHERE id IN
        (SELECT id FROM catalog ORDER BY conflicts DESC,id LIMIT ? OFFSET ?)
        ORDER BY conflicts DESC,id""", (limit, offset))
    items = [[n["goid"], n["type"], n["path"], len(n["edges"]), issues(n)]
             for (data,) in rows for n in [json.loads(data)]]
    return dict(observed=bool(counts), coverage=sorted(counts),
                **_page(items, sum(counts.values()), offset+limit))


def project_rows(nodes, params):
    mode = params.get("mode", "summary")
    term = lookup_term(params)
    target = term if not isinstance(term, tuple) else term[1] if len(term) == 3 else term[0]
    prop = params.get("property")
    rows, drivers = [], defaultdict(set)
    partial = observed = revalidated = False
    for node in nodes:
        observed = True
        revalidated |= bool(node.get("revalidated"))
        partial |= bool(node.get("partial"))
        identity = key(node)
        conflicts = node["_issues"] if "_issues" in node else issues(node)
        direct = target in (identity, node["path"], node.get("gameObjectPath"))
        priority = 0 if conflicts else 1 if direct else 2
        if mode in ("drivers_of", "dependents_of", "impact_of", "avatar_map"):
            edges = node["edges"]
            if mode == "drivers_of" and isinstance(term, tuple) and "_drives" in node:
                edges = node["_drives"].get(term, ())
            for edge in edges:
                kind, obj, field = edge[:3]
                if mode == "drivers_of":
                    if kind != "drives":
                        continue
                    renderer = field.rsplit("|", 2)[0]
                    if target and target not in (obj, renderer) and not node.get("_bound"):
                        continue
                    if prop and prop not in (field, field.rsplit("|", 1)[-1]):
                        continue
                    drivers[obj, field].add(edge[4])
                elif mode in ("dependents_of", "impact_of") and target:
                    if target not in (obj, field) and not (kind in ("reference", "udon_var_ref") and target in edge[4:6]):
                        continue
                rows.append((priority, [identity, kind, obj, field, *edge[4:]]))
            if mode == "avatar_map" or (mode == "impact_of" and target in node["assets"]):
                rows.append((priority, [identity, node["type"], node["path"], len(node["edges"]), conflicts]))
        elif mode == "wd_audit":
            rows.extend((0, [identity, *issue]) for issue in conflicts if issue[0] == "mixed_write_defaults")
        else:
            rows.append((priority, [identity, node["type"], node["path"], len(node["edges"]), conflicts]))
    collisions = [[obj, field, sorted(src)] for (obj, field), src in drivers.items() if len(src) > 1]
    high = {(a, b) for a, b, _ in collisions}
    rows.sort(key=lambda pair: (0 if high and (pair[1][2], pair[1][3]) in high else pair[0]+1,
                                pair[1][0], str(pair[1][2:])))
    result = dict(observed=observed, partial=partial or not observed, **page([r for _, r in rows], params))
    if revalidated:
        result["revalidated"] = True
    if collisions:
        result["multiple_drivers"] = page(sorted(collisions, key=str), params)
    return result
