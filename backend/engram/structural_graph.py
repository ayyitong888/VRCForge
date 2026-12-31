"""One cache per authorized Unity root. A graph never changes an execution target."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import os
from pathlib import Path
import sqlite3
from threading import Event, RLock
from uuid import NAMESPACE_URL, uuid4, uuid5

from backend.common.paths import path_is_reparse_or_link
from .index import lookup_term, page, project_rows, saved_summary, stored
from .offline import index_saved
from .project import Project
from .refresh import refresh


def _root(path):
    return os.path.normcase(os.path.abspath(path)) if path else ""


class StructuralGraph:
    def __init__(self, directory: Path, *, authorized=None, client=None, current=None):
        self.directory = directory
        self.authorized = authorized
        self.current = current
        self.client = client
        self.projects = {}
        self.lock = RLock()
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="engram")
        self.jobs = {}
        self.closed = False

    def path_for(self, root):
        return self.directory / (uuid5(NAMESPACE_URL, _root(root)).hex + ".sqlite3")

    def project(self, project):
        root = _root(project)
        if not root:
            raise ValueError("project_required")
        with self.lock:
            if root not in self.projects:
                self.projects[root] = Project(root, self.path_for(root))
            return self.projects[root]

    def close(self):
        with self.lock:
            self.closed = True
            for event, _ in self.jobs.values():
                event.set()
        self.pool.shutdown(wait=True, cancel_futures=True)
        for project in list(self.projects.values()):
            project.close()
        self.projects.clear()

    def clear(self, project):
        root = _root(project)
        with self.lock:
            for event, info in self.jobs.values():
                if root in info["projects"]:
                    event.set()
            cache = self.projects.pop(root, None)
        try:
            (cache or Project(root, self.path_for(root))).clear()
            return True
        except (sqlite3.Error, OSError, ValueError):
            return False

    def cursor(self, project):
        current = self.projects.get(_root(project))
        return current.position() if current else {}

    def gap(self, project):
        for root, cache in list(self.projects.items()):
            if project is None or _root(project) == root:
                with cache.lock:
                    cache.detach()

    def _bound(self, root):
        if self.current:
            return root == _root(self.current())
        return not self.authorized or root in self._allowed()

    def receive(self, project, sync):
        if not project or self.closed or not self._bound(_root(project)):
            return
        cache = self.project(project)
        if cache.receive(sync) and self.client and not self.closed:
            self._schedule([cache.root], "refresh")

    def _allowed(self):
        return {_root(p) for p in self.authorized() if p} if self.authorized else set(self.projects)

    def _schedule(self, roots, mode):
        with self.lock:
            if self.closed:
                return {"ok": False, "error": "graph_closed"}
            for _, job in self.jobs.values():
                if job["status"] in {"queued", "running"} and job["mode"] == mode and job["projects"] == roots:
                    return dict(job)
            job_id = uuid4().hex
            info = dict(jobId=job_id, mode=mode, projects=roots, status="queued", results=[])
            event = Event()
            self.jobs[job_id] = event, info
            self.pool.submit(self._run, event, info)
            return dict(info)

    def _run(self, event, job):
        job["status"] = "running"
        errors = False
        for root in job["projects"]:
            if event.is_set():
                break
            job.update(current=root, progress={})
            try:
                if job["mode"] == "index":
                    if root not in self._allowed() or path_is_reparse_or_link(Path(root)):
                        raise PermissionError("project_not_authorized")

                    def require_grant():
                        if event.is_set() or root not in self._allowed():
                            raise InterruptedError("stopped")

                    result = index_saved(self.project(root), event.is_set, job["progress"].update, require_grant)
                else:
                    cache = self.project(root)

                    def interrupted():
                        return event.is_set() or not self._bound(root)

                    if interrupted():
                        raise InterruptedError("stopped")
                    cursor = cache.cursor
                    client = self.client(root)
                    try:
                        result = refresh(cache, client, interrupted, job["progress"].update)
                    except ValueError as error:
                        # A concurrent import joined this running job. Consume its
                        # newer journal position once, under the same stop handle.
                        if str(error) != "snapshot_changed" or cache.cursor == cursor:
                            raise
                        job["progress"] = {"resumed": True}
                        result = refresh(cache, client, interrupted, job["progress"].update)
                result = {**result, "sourceProject": root}
            except InterruptedError:
                event.set()
                if job["mode"] == "refresh":
                    cache.stale = True
                break
            except Exception as error:
                if job["mode"] == "refresh":
                    cache.stale = True
                errors = True
                result = {"sourceProject": root, "error": str(error), "partial": True}
            job["results"] = [*job["results"], result]
        job["status"] = "stopped" if event.is_set() else "partial" if errors else "completed"

    def _saved(self, root, params):
        result = dict(source="engram_disk", sourceProject=root, stale=True, partial=True,
                      observed=False, items=[], coverage="unindexed")
        if params.get("mode") == "diff_since":
            return {**result, "gap": True}
        path = self.path_for(root)
        if not path.is_file():
            return result
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            term = lookup_term(params)
            if not term and params.get("mode", "summary") == "summary":
                return {**result, **saved_summary(db, params), "freshness": "saved_snapshot_not_live_verified"}
            rows = list(stored(db, term))
            sources = sorted({node["origin"] for node in rows})
            data = project_rows(rows, params)
            return {**result, **data, "partial": True, "coverage": sources,
                    "freshness": "saved_snapshot_not_live_verified"}

    def query(self, params):
        root = _root(params.get("projectPath") or params.get("projectRoot"))
        mode = params.get("mode", "summary")
        sources = params.get("sourceProjects")
        selected = _root(self.current()) if self.current and not sources and mode not in {"discover", "status", "stop"} else ""
        root = root or selected
        if not root and mode not in {"discover", "status", "stop"} and not sources:
            return {"ok": False, "error": "project_required"}
        scoped = sources is not None or mode in {"discover", "index", "status", "stop"}
        allowed = {root} if root and root == selected and not scoped else self._allowed()
        if root and self.authorized and root not in allowed:
            return {"ok": False, "error": "project_not_authorized"}
        if sources is not None and (not isinstance(sources, list) or not sources
                                    or not all(isinstance(p, str) and p for p in sources)):
            return {"ok": False, "error": "sourceProjects_required"}
        if mode in {"status", "stop"}:
            with self.lock:
                if mode == "status" and not params.get("jobId"):
                    return page([{**job, "stopRequested": event.is_set()} for event, job in self.jobs.values()
                                 if job["status"] in ("queued", "running") and set(job["projects"]) <= allowed], params)
                saved = self.jobs.get(params.get("jobId"))
                if not saved or not set(saved[1]["projects"]) <= allowed:
                    return {"ok": False, "error": "unknown_job"}
                event, job = saved
                if mode == "stop":
                    event.set()
                return {**job, "stopRequested": event.is_set()}
        if mode == "discover":
            return page([{"sourceProject": p, "indexed": self.path_for(p).is_file()}
                         for p in sorted(allowed)], params)
        if sources or mode == "index":
            roots = list(dict.fromkeys(_root(p) for p in sources or [root]))
            if not set(roots) <= allowed:
                return {"ok": False, "error": "project_not_authorized"}
            if params.get("refresh"):
                return {"ok": False, "error": "refresh_bound_project_only"}
            if mode == "index":
                destination = self.directory.resolve()
                if any(destination.is_relative_to(Path(p).resolve()) for p in roots):
                    return {"ok": False, "error": "index_location_inside_read_only_project"}
                return self._schedule(roots, "index")
            return {"sources": [self._saved(p, params) for p in roots]}
        if self.current and root != selected:
            if params.get("refresh"):
                return {"ok": False, "error": "refresh_bound_project_only"}
            return self._saved(root, params)
        cache = self.project(root)
        if params.get("refresh"):
            if not self.client:
                return {"ok": False, "error": "core_unavailable"}
            return self._schedule([root], "refresh")
        if not cache.cursor and not cache.nodes and cache.path.exists() and mode != "diff_since":
            return self._saved(root, params)
        return cache.query(params)

    def overview(self, project):
        root = _root(project)
        if not root or not self._bound(root):
            return None
        cache = self.projects.get(root)
        if cache and cache.nodes:
            return cache.overview()
        path = self.path_for(project)
        if not path.is_file():
            return None
        try:
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                count, conflicts, size = db.execute(
                    "SELECT count(*),sum(conflicts),count(DISTINCT root) FROM catalog").fetchone()
                if count:
                    roots = [r[0] for r in db.execute(
                        "SELECT DISTINCT root FROM catalog WHERE root IS NOT NULL ORDER BY root LIMIT 10")]
                    return dict(source="engram_disk", roots=roots, rootCount=size,
                                assets=count, conflicts=conflicts, stale=True, partial=True)
        except (sqlite3.Error, OSError):
            return None

    def signatures(self, project, arguments):
        root = _root(project)
        cache = self.projects.get(root) if self._bound(root) else None
        return cache.signatures(arguments) if cache else {}

    def outcome(self, project, tool, arguments, receipt, signatures=None):
        root = _root(project)
        cache = self.projects.get(root) if self._bound(root) else None
        if cache:
            try:
                cache.outcome(tool, arguments, receipt, signatures)
            except (sqlite3.Error, OSError, TypeError, ValueError, AttributeError, OverflowError, KeyError):
                return

    def warnings(self, project, data, *, tool=None):
        root = _root(project)
        cache = self.projects.get(root) if self._bound(root) else None
        return cache.warnings(data, tool) if cache else []
