"""Shared MCP Resource registry for internal and external VRCForge Agents.

The registry owns SQLite snapshots under the Gateway audit directory.
The pre-v2 registry.json is preserved but never read. Each SQLite database owns a URI epoch. It never
scans Unity or resolves a hierarchy path: producers must explicitly publish a
captured value, and readers can only retrieve an already-published immutable
revision.  Authentication remains owned by the loopback Gateway MCP boundary.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
import threading
import time
from contextlib import closing, contextmanager, nullcontext
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from backend_owner_lease import BackendOwnerLease
from execution_target import project_root_key


RESOURCE_SCHEMA = "vrcforge.resource.v1"
RESOURCE_MIME_TYPE = "application/vnd.vrcforge.resource+json"
RESOURCE_PAGING_DESCRIPTION = (
    "Large arrays: append vrcforge.pointer, vrcforge.offset and vrcforge.limit (1–128); "
    "pages return nextPageUri."
)

RESOURCE_TEMPLATES: tuple[dict[str, Any], ...] = (
    {
        "uriTemplate": "vrcforge://session/current/identity{?projectPath}",
        "name": "Current Project Identity",
        "description": "Current verified Unity identity for the specified project in this MCP session. With one connected project, projectPath may be omitted. Use a listed immutable URI for historical identity.",
        "mimeType": RESOURCE_MIME_TYPE,
        "resourceType": "session_identity_lock",
    },
    {
        "uriTemplate": "vrcforge://snapshot/{scope}/{stableId}?revision={revision}&store={store}",
        "name": "Unity Snapshot",
        "description": "Previously captured Scene, object, component or asset snapshot. Reading never performs an implicit Unity scan.",
        "mimeType": RESOURCE_MIME_TYPE,
        "resourceType": "unity_snapshot",
    },
    {
        "uriTemplate": "vrcforge://operation/{operationId}/receipt?revision={revision}&store={store}",
        "name": "Operation Receipt",
        "description": "Immutable read or supervised-write result, including operationId, ExecutionTarget digest, commit and readback state. " + RESOURCE_PAGING_DESCRIPTION,
        "mimeType": RESOURCE_MIME_TYPE,
        "resourceType": "operation_receipt",
    },
    {
        "uriTemplate": "vrcforge://checkpoint/{checkpointId}/diff?revision={revision}&store={store}",
        "name": "Checkpoint Diff",
        "description": "Previously captured checkpoint or diff evidence; reading cannot create, restore or mutate a checkpoint.",
        "mimeType": RESOURCE_MIME_TYPE,
        "resourceType": "checkpoint_diff",
    },
    {
        "uriTemplate": "vrcforge://catalog/tools/{catalogGeneration}?revision={revision}&store={store}",
        "name": "Tool Catalog Snapshot",
        "description": "Immutable projection of the shared internal/external Tool registry for one catalog generation.",
        "mimeType": RESOURCE_MIME_TYPE,
        "resourceType": "tool_catalog",
    },
    {
        "uriTemplate": "vrcforge://control-graph/{graphId}?revision={revision}&store={store}",
        "name": "Control Graph",
        "description": "Previously captured avatar control-graph evidence such as parameters, menus and animation links.",
        "mimeType": RESOURCE_MIME_TYPE,
        "resourceType": "control_graph",
    },
    {
        "uriTemplate": "vrcforge://gesture-manager/{sessionId}/runtime?revision={revision}&store={store}",
        "name": "Gesture Manager Runtime",
        "description": "Previously captured Gesture Manager runtime state and test evidence; reading does not enter Play Mode.",
        "mimeType": RESOURCE_MIME_TYPE,
        "resourceType": "gm_runtime",
    },
)


def _json_clone(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))


def _content_hash(value: Any) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _revision_uri(base_uri: str, revision: int, epoch: str) -> str:
    parts = urlsplit(base_uri)
    query = parse_qs(parts.query, keep_blank_values=True)
    query["revision"] = [str(revision)]
    query["store"] = [epoch]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query, doseq=True), parts.fragment))


def _base_uri(uri: str) -> str:
    parts = urlsplit(uri)
    query = parse_qs(parts.query, keep_blank_values=True)
    query.pop("revision", None)
    query.pop("store", None)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query, doseq=True), parts.fragment))


def scoped_base_uri(base_uri: str, context_id: str | None) -> str:
    """Partition current context; this is not an authentication credential."""
    if context_id is None:
        return base_uri
    if not isinstance(context_id, str) or not context_id:
        raise McpResourceError("context_id must be a non-empty string")
    parts = urlsplit(base_uri)
    query = parse_qs(parts.query, keep_blank_values=True)
    query["context"] = [context_id]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query, doseq=True), parts.fragment))


_PROJECT_QUERY_KEY = "projectStore"
_PROJECT_STORE_PATTERN = re.compile(r"[a-f0-9]{32}")


def _normalized_project_root(project_root: str | Path | None) -> str:
    if not project_root:
        return ""
    path = Path(project_root).expanduser()
    if not path.is_absolute():
        raise McpResourceError("Resource project root must be an absolute path")
    return project_root_key(path)


def _partitioned_uri(base_uri: str, store_key: str) -> str:
    if not store_key:
        return base_uri
    parts = urlsplit(base_uri)
    query = parse_qs(parts.query, keep_blank_values=True)
    if _PROJECT_QUERY_KEY in query:
        raise McpResourceError("A resource producer cannot set its own project store")
    query[_PROJECT_QUERY_KEY] = [store_key]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query, doseq=True), parts.fragment))


def _uri_store_key(uri: str) -> str:
    keys = parse_qs(urlsplit(uri).query, keep_blank_values=True).get(_PROJECT_QUERY_KEY)
    if not keys:
        return ""
    if len(keys) != 1 or not _PROJECT_STORE_PATTERN.fullmatch(keys[0]):
        raise McpResourceError("Resource URI has an invalid project store")
    return keys[0]


class McpResourceError(ValueError):
    pass


class McpResourceRegistry:
    """Shared on-disk Resource store with transaction-locked immutable revisions."""

    def __init__(self, store_dir: Path) -> None:
        self.store_dir = Path(store_dir)
        self._connections = threading.local()
        # Gateway/runtime boundaries bind these before dispatch; workers
        # inherit the binding through asyncio.to_thread.
        self.context: ContextVar[str | None] = ContextVar("mcp_resource_context", default=None)
        self.project: ContextVar[str | None] = ContextVar("mcp_resource_project", default=None)

    @contextmanager
    def project_context(self, project_root: str | Path | None):
        if not project_root:
            yield
            return
        token = self.project.set(str(project_root))
        try:
            yield
        finally:
            self.project.reset(token)

    def project_scoped_uri(self, base_uri: str, project_root: str | Path | None = None) -> str:
        return _partitioned_uri(base_uri, self._project_store_key(project_root or self.project.get()))

    def _known_project_stores(self) -> list[str]:
        return sorted(
            item.parent.name
            for item in (self.store_dir / "projects").glob("*/registry-v2.sqlite3")
            if _PROJECT_STORE_PATTERN.fullmatch(item.parent.name)
        )

    def _legacy_project_root(self, store: str) -> str:
        # Reuse old partition names by reading the stored project, without
        # opening that partition for schema changes or allocating a new epoch.
        index = self._index_path(store).absolute()
        try:
            with closing(sqlite3.connect(index.as_uri() + "?mode=ro", uri=True)) as connection:
                rows = connection.execute(
                    "SELECT DISTINCT coalesce(nullif(json_extract(payload,'$.identity.projectRoot'),''), "
                    "nullif(json_extract(payload,'$.identity.executionTarget.project.root'),''), "
                    "CASE WHEN json_extract(payload,'$.resourceType')='knowledge_context' "
                    "THEN coalesce(json_extract(payload,'$.data.storageProject'),json_extract(payload,'$.data.projectRoot')) "
                    "ELSE json_extract(payload,'$.data.projectRoot') END) FROM records"
                )
                roots = {_normalized_project_root(value) for (value,) in rows if value}
        except (sqlite3.Error, OSError, TypeError, ValueError):
            return ""
        return next(iter(roots)) if len(roots) == 1 else ""

    def _project_store_key(self, project_root: str | Path | None, *, allocate: bool = False) -> str:
        root = _normalized_project_root(project_root)
        if not root:
            return ""
        with self._transaction() as connection:
            if connection.execute("SELECT 1 FROM sqlite_master WHERE name='project_stores'").fetchone():
                match = connection.execute("SELECT store FROM project_stores WHERE project_root=?", (root,)).fetchone()
                if match:
                    return match[0]

        with self._transaction(write=True) as connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS project_stores (project_root TEXT PRIMARY KEY, store TEXT NOT NULL UNIQUE)"
            )
            mapped = dict(connection.execute("SELECT project_root, store FROM project_stores"))
            if root in mapped:
                return mapped[root]
            existing = set(self._known_project_stores())
            for store in sorted(existing.difference(mapped.values())):
                legacy_root = self._legacy_project_root(store)
                if legacy_root and legacy_root not in mapped:
                    connection.execute("INSERT INTO project_stores VALUES (?, ?)", (legacy_root, store))
                    mapped[legacy_root] = store
            if allocate and root not in mapped:
                store = secrets.token_hex(16)
                while store in existing or store in mapped.values():
                    store = secrets.token_hex(16)
                connection.execute("INSERT INTO project_stores VALUES (?, ?)", (root, store))
                mapped[root] = store
            connection.commit()
            return mapped.get(root, "")

    @property
    def generation(self) -> int:
        root = self.project.get()
        selected = self._project_store_key(root)
        stores = ["", selected] if selected else ([""] if root else ["", *self._known_project_stores()])
        total = 0
        for store in stores:
            if not self._index_path(store).exists():
                continue
            with self._transaction(store=store) as connection:
                total += int(connection.execute("SELECT generation FROM metadata").fetchone()[0])
        return total

    def revision_uri(self, base_uri: str, revision: int, *, project_root: str | Path | None = None) -> str:
        """Build an immutable handle in the selected persistent namespace."""
        store = self._project_store_key(project_root or self.project.get(), allocate=True)
        uri = _partitioned_uri(scoped_base_uri(base_uri, self.context.get()), store)
        with self._transaction(store=store) as connection:
            epoch = connection.execute("SELECT epoch FROM metadata").fetchone()[0]
            return _revision_uri(uri, revision, epoch)

    def templates(self) -> list[dict[str, Any]]:
        return _json_clone(RESOURCE_TEMPLATES)

    def publish(
        self,
        *,
        base_uri: str,
        name: str,
        resource_type: str,
        data: Any,
        identity: Mapping[str, Any] | None = None,
        source_mode: str,
        refresh_rule: str,
        description: str = "",
        stale: bool = False,
        stale_reason: str = "",
        only_if_absent: bool = False,
        context_id: str | None = None,
        project_root: str | Path | None = None,
    ) -> dict[str, Any]:
        return self.publish_many([{
            "base_uri": base_uri, "name": name, "resource_type": resource_type,
            "data": data, "identity": identity, "source_mode": source_mode,
            "refresh_rule": refresh_rule, "description": description, "stale": stale,
            "stale_reason": stale_reason, "only_if_absent": only_if_absent,
        }], context_id=context_id, project_root=project_root)[0]

    def publish_many(
        self,
        entries: Sequence[Mapping[str, Any]],
        *,
        validate_records=None,
        context_id: str | None = None,
        project_root: str | Path | None = None,
    ) -> list[dict[str, Any]]:
        """Publish a validated finite batch in one SQLite transaction.

        Only affected revisions are read or written. A failure, including domain
        validation or commit, rolls back the entire batch and revision counters.
        """
        if context_id is None:
            context_id = self.context.get()
        prepared = _json_clone(list(entries))
        if not prepared:
            return []
        if all(entry["resource_type"] == "tool_catalog" for entry in prepared):
            store = ""
        else:
            root = _normalized_project_root(project_root or self.project.get())
            roots = {_normalized_project_root((entry.get("identity") or {}).get("projectRoot"))
                     for entry in prepared} - {""}
            if len(roots) > 1 or (root and roots and root not in roots):
                raise McpResourceError("One Resource publication batch must belong to one project")
            store = self._project_store_key(root or next(iter(roots), ""), allocate=True)
        return self._publish_batch(prepared, store, context_id, validate_records)

    def publish_knowledge_context(self, base_uri: str, data: Mapping[str, Any], *, previous: Mapping[str, Any] | None = None) -> dict[str, Any]:
        # An existing topic stays in its original store even when it was bound
        # to a project later or the old store has no recoverable project root.
        store = (_uri_store_key(previous["uri"]) if previous else
                 self._project_store_key(data.get("storageProject"), allocate=True))
        entry = {
            "base_uri": base_uri, "name": "Current task knowledge", "resource_type": "knowledge_context",
            "source_mode": "external_agent", "refresh_rule": "Explicit queries and linked tool results.", "data": _json_clone(data),
        }
        return self._publish_batch([entry], store, self.context.get())[0]

    def _publish_batch(self, prepared, store, context_id, validate_records=None):
        with self._transaction(write=True, store=store) as connection:
            before = connection.total_changes
            records = [
                self._publish_staged(**entry, context_id=context_id, store=store)
                for entry in prepared
            ]
            if validate_records is not None:
                validate_records(records)
            if connection.total_changes != before:
                self._persist_locked()
            return records

    def _publish_staged(
        self,
        *,
        base_uri: str,
        name: str,
        resource_type: str,
        data: Any,
        identity: Mapping[str, Any] | None = None,
        source_mode: str,
        refresh_rule: str,
        description: str = "",
        stale: bool = False,
        stale_reason: str = "",
        only_if_absent: bool = False,
        context_id: str | None = None,
        store: str = "",
    ) -> dict[str, Any]:
        if not base_uri.startswith("vrcforge://") or {"revision", "store", _PROJECT_QUERY_KEY}.intersection(parse_qs(urlsplit(base_uri).query, keep_blank_values=True)):
            raise McpResourceError("base_uri must be a revision-free vrcforge:// URI")
        if not name.strip() or not resource_type.strip():
            raise McpResourceError("name and resource_type are required")
        if resource_type == "tool_catalog":
            context_id = None
        base_uri = _partitioned_uri(scoped_base_uri(base_uri, context_id), store)
        identity = identity or {}
        connection = self._connection
        row = connection.execute("SELECT r.payload FROM latest l JOIN records r ON r.uri=l.uri WHERE l.base_uri=?", (base_uri,)).fetchone()
        latest = json.loads(row[0]) if row else None
        if latest and only_if_absent:
            return latest
        content_metadata = {}
        if resource_type != "knowledge_context":
            payload_hash = _content_hash({"identity": identity, "data": data})
            if latest and latest.get("contentHash") == payload_hash and bool(latest.get("stale")) == stale:
                return latest
            content_metadata["contentHash"] = payload_hash
        revision = int(latest.get("revision", 0) if latest else 0) + 1
        epoch = connection.execute("SELECT epoch FROM metadata").fetchone()[0]
        uri = _revision_uri(base_uri, revision, epoch)
        envelope = {
            "schema": RESOURCE_SCHEMA,
            "uri": uri,
            "canonicalUri": base_uri,
            "name": name,
            "description": description or name,
            "resourceType": resource_type,
            "schemaVersion": 1,
            "identity": identity,
            "revision": revision,
            **content_metadata,
            "capturedAt": datetime.now(timezone.utc).isoformat(),
            "sourceMode": source_mode,
            "stale": bool(stale),
            "staleReason": stale_reason if stale else "",
            "refreshRule": refresh_rule,
            "data": data,
            **({"contextId": context_id} if context_id is not None else {}),
        }
        connection.execute("INSERT INTO records(uri,payload) VALUES (?,?)", (uri, json.dumps(envelope, ensure_ascii=False, separators=(",", ":"), allow_nan=False)))
        connection.execute("INSERT INTO latest(base_uri,uri) VALUES (?,?) ON CONFLICT(base_uri) DO UPDATE SET uri=excluded.uri", (base_uri, uri))
        connection.execute("UPDATE metadata SET generation=generation+1")
        return envelope

    def list(
        self,
        *,
        cursor: str = "",
        page_size: int = 100,
        context_id: str | None = None,
        project_root: str | Path | None = None,
    ) -> dict[str, Any]:
        if context_id is None:
            context_id = self.context.get()
        if page_size < 1 or page_size > 500:
            raise McpResourceError("page_size must be between 1 and 500")
        root = project_root or self.project.get()
        store = self._project_store_key(root)
        cursor_prefix = f"project:{store}:" if root else ""
        if context_id is not None:
            scoped_base_uri("vrcforge://context", context_id)
            cursor_prefix += f"context:{_content_hash(context_id)}:"
        if cursor_prefix and cursor and not cursor.startswith(cursor_prefix):
            raise McpResourceError("cursor belongs to a different context or project")
        try:
            offset = int(cursor[len(cursor_prefix):] if cursor else "0")
        except ValueError as exc:
            raise McpResourceError("cursor must be a non-negative integer") from exc
        if offset < 0:
            raise McpResourceError("cursor must be a non-negative integer")

        stores = ["", store] if store else ([""] if root else ["", *self._known_project_stores()])
        rows = []
        generation = 0
        for current in stores:
            if not self._index_path(current).exists():
                continue
            with self._transaction(store=current) as connection:
                predicate = ""
                parameters: tuple[Any, ...] = ()
                if root and not current:
                    predicate = "WHERE json_extract(r.payload,'$.resourceType')='tool_catalog'"
                elif context_id is not None:
                    predicate = "WHERE (json_extract(r.payload,'$.contextId')=? OR json_extract(r.payload,'$.resourceType')='tool_catalog')"
                    parameters = (context_id,)
                page_rows = connection.execute(
                    "SELECT r.payload FROM latest l JOIN records r ON r.uri=l.uri "
                    + predicate + " ORDER BY r.rowid DESC LIMIT ?",
                    (*parameters, offset + page_size + 1),
                ).fetchall()
                rows.extend(json.loads(row[0]) for row in page_rows)
                generation += int(connection.execute("SELECT generation FROM metadata").fetchone()[0])
        if len(stores) > 1:
            rows.sort(key=lambda item: item["capturedAt"], reverse=True)
        page = rows[offset:offset + page_size]
        resources = [
            {
                "uri": item["uri"],
                "name": item["name"],
                "description": (
                    item["description"]
                    + (" " + RESOURCE_PAGING_DESCRIPTION if item["resourceType"] == "operation_receipt" else "")
                ),
                "mimeType": "image/png" if item["resourceType"] in {"runtime_observation_frame", "texture_asset_preview", "scene_capture_preview"} else RESOURCE_MIME_TYPE,
                "_meta": {
                    "resourceType": item["resourceType"],
                    "revision": item["revision"],
                    **({"contentHash": item["contentHash"]} if "contentHash" in item else {}),
                    "stale": item["stale"],
                    "identity": item["identity"],
                },
            }
            for item in page
        ]
        next_offset = offset + len(page)
        return {
            "resources": resources,
            "resourceGeneration": generation,
            **({"nextCursor": cursor_prefix + str(next_offset)} if next_offset < len(rows) else {}),
        }

    def read_context_alias(self, uri: str, context_id: str, *, project_root: str | Path | None = None) -> dict[str, Any]:
        """Resolve an unversioned alias without selecting another project's current data."""
        scoped = scoped_base_uri(uri, context_id)
        root = project_root or self.project.get()
        selected = self._project_store_key(root)
        stores = [selected] if selected else ([] if root else self._known_project_stores())
        matches = []
        for store in stores:
            if not self._index_path(store).exists():
                continue
            with self._transaction(store=store) as connection:
                row = connection.execute(
                    "SELECT uri FROM latest WHERE base_uri=?", (_partitioned_uri(scoped, store),),
                ).fetchone()
            if row is not None:
                matches.append(row[0])
        if len(matches) > 1:
            raise McpResourceError("Resource alias is ambiguous across projects; use a project-qualified or immutable URI")
        if matches:
            return self.read(matches[0])
        legacy = self.read(scoped)
        envelope = legacy["structuredContent"]
        legacy_root = envelope.get("identity", {}).get("projectRoot")
        if envelope["resourceType"] == "knowledge_context":
            legacy_root = envelope["data"].get("projectRoot") or legacy_root
        if root and _normalized_project_root(root) != _normalized_project_root(legacy_root):
            raise McpResourceError("Resource was not previously captured for this project")
        return legacy

    def read(self, uri: str) -> dict[str, Any]:
        if not isinstance(uri, str) or not uri.startswith("vrcforge://"):
            raise McpResourceError("resources/read requires a vrcforge:// URI")
        store = _uri_store_key(uri)
        if not self._index_path(store).exists():
            raise McpResourceError("Resource store is retired or unknown; explicitly recapture with a read Tool")
        with self._transaction(store=store) as connection:
            query = parse_qs(urlsplit(uri).query, keep_blank_values=True)
            stores = query.get("store")
            if stores is not None and stores != [connection.execute("SELECT epoch FROM metadata").fetchone()[0]]:
                raise McpResourceError("Resource store is retired or unknown; explicitly recapture with a read Tool")
            if "revision" not in query:
                row = connection.execute("SELECT r.payload FROM latest l JOIN records r ON r.uri=l.uri WHERE l.base_uri=?", (_base_uri(uri),)).fetchone()
            else:
                row = connection.execute("SELECT payload FROM records WHERE uri=?", (uri,)).fetchone()
            if row is None:
                raise McpResourceError("Resource was not previously captured in this store; legacy or retired handles must explicitly recapture with a read Tool")
            envelope = json.loads(row[0])
        if envelope["resourceType"] == "knowledge_context" and envelope.get("contextId") != self.context.get():
            raise McpResourceError("Knowledge context belongs to a different MCP resource session.")
        if envelope["resourceType"] == "runtime_observation_frame":
            from runtime_frame_resources import read_published_frame
            return read_published_frame(envelope)
        if envelope["resourceType"] == "texture_asset_preview":
            from texture_preview_resources import read_texture_preview
            return read_texture_preview(envelope)
        if envelope["resourceType"] == "scene_capture_preview":
            from scene_capture_preview import read_scene_capture_preview
            return read_scene_capture_preview(envelope)
        if envelope["resourceType"] == "runtime_observation_state_page":
            from runtime_state_resources import read_state_page
            return read_state_page(envelope)
        return {
            "contents": [
                {
                    "uri": envelope["uri"],
                    "mimeType": RESOURCE_MIME_TYPE,
                    "text": json.dumps(envelope, ensure_ascii=False, separators=(",", ":"), allow_nan=False),
                }
            ],
            "structuredContent": envelope,
        }

    def validate_reference(
        self,
        uri: str,
        *,
        expected_type: str | None = None,
        expected_identity: Mapping[str, Any] | None = None,
        context_id: str | None = None,
        allow_stale: bool = False,
    ) -> dict[str, Any]:
        """Validate an exact, immutable Resource reference for a Prompt context."""
        if context_id is None:
            context_id = self.context.get()
        if not isinstance(uri, str) or not uri.startswith("vrcforge://"):
            raise McpResourceError("Resource reference must be a vrcforge:// URI")
        parts = urlsplit(uri)
        query = parse_qs(parts.query, keep_blank_values=True)
        revisions = query.get("revision") or []
        if len(revisions) != 1 or not revisions[0].isdigit() or int(revisions[0]) < 1:
            raise McpResourceError("Resource reference must include one positive revision")
        store = _uri_store_key(uri)
        if not self._index_path(store).exists():
            raise McpResourceError("Resource reference is unknown or stale; legacy or retired handles require explicit recapture")
        with self._transaction(store=store) as connection:
            row = connection.execute("SELECT payload FROM records WHERE uri=?", (uri,)).fetchone()
            if row is None:
                raise McpResourceError("Resource reference is unknown or stale; legacy or retired handles require explicit recapture")
            selected = json.loads(row[0])
            if context_id is not None and selected.get("resourceType") != "tool_catalog" and selected.get("contextId") != context_id:
                raise McpResourceError("Resource reference belongs to a different context; historical reads remain available")
            if expected_type == "session_identity_lock":
                latest = connection.execute("SELECT uri FROM latest WHERE base_uri=?", (_base_uri(uri),)).fetchone()
                if latest is None or latest[0] != uri:
                    raise McpResourceError("Session Identity Lock revision is no longer current")
        if expected_type and selected.get("resourceType") != expected_type:
            raise McpResourceError("Resource reference has the wrong resource type")
        if selected.get("stale") and not allow_stale:
            raise McpResourceError("Resource reference is stale")
        if expected_identity:
            actual = selected.get("identity")
            if not isinstance(actual, Mapping) or any(
                actual.get(key) != value for key, value in expected_identity.items()
            ):
                raise McpResourceError("Resource reference does not match the expected identity")
        return selected

    @staticmethod
    def _topic_revision_bounds(canonical):
        prefix = canonical + ("&" if "?" in canonical else "?") + "revision="
        return prefix, prefix + "\uffff"

    def investigation_operations(self, record, project_root, cited):
        """Return only cited operations first executed in this bound topic since its last clear."""
        if not cited or not project_root:
            return set()
        bounds = self._topic_revision_bounds(record["canonicalUri"])
        with self._transaction(store=_uri_store_key(record["uri"])) as connection:
            rows = connection.execute(
                "WITH topic AS (SELECT rowid AS seq, json_extract(payload,'$.data.lastOperationResource') AS op, "
                "json_extract(payload,'$.data.projectRoot') AS project, json_type(payload,'$.data.investigation') AS kind, "
                "lag(json_type(payload,'$.data.investigation')) OVER (ORDER BY rowid) AS previous_kind "
                "FROM records WHERE uri BETWEEN ? AND ?) "
                "SELECT op, project, min(seq) FROM topic WHERE op IN (SELECT value FROM json_each(?)) GROUP BY op "
                "HAVING min(seq) > coalesce((SELECT max(seq) FROM topic WHERE kind='null' "
                "AND (coalesce(op,'')='' OR previous_kind IS NOT 'null')), 0)",
                (*bounds, json.dumps(list(cited))),
            )
            return {op for op, project, _ in rows if project and project_root_key(project) == project_root_key(project_root)}

    def investigation_topic_histories(self, project_root: str):
        """Stream the retained work-item revisions, without loading unrelated topic payloads."""
        if not project_root:
            return
        selected = self._project_store_key(project_root)
        for store in ("", selected) if selected else ("",):
            if not self._index_path(store).exists():
                continue
            with self._transaction(store=store) as connection:
                topics = connection.execute(
                    "SELECT l.base_uri, json_extract(r.payload,'$.data.projectRoot') "
                    "FROM latest l JOIN records r ON r.uri=l.uri WHERE l.base_uri LIKE 'vrcforge://knowledge/%'"
                )
                for canonical, bound in topics:
                    if not bound or project_root_key(bound) != project_root_key(project_root):
                        continue
                    rows = connection.execute(
                        "SELECT uri, json_extract(payload,'$.contextId'), json_extract(payload,'$.revision'), "
                        "json_extract(payload,'$.capturedAt'), json_extract(payload,'$.data.projectRoot'), "
                        "json_extract(payload,'$.data.sourceUris'), json_extract(payload,'$.data.lastOperationResource'), "
                        "json_type(payload,'$.data.investigation'), json_extract(payload,'$.data.investigation'), "
                        "json_extract(payload,'$.data.userIntent') "
                        "FROM records WHERE uri BETWEEN ? AND ? ORDER BY rowid", self._topic_revision_bounds(canonical),
                    )
                    yield rows

    def _index_path(self, store: str = "") -> Path:
        directory = self.store_dir / "projects" / store if store else self.store_dir
        return directory / "registry-v2.sqlite3"

    @property
    def _connection(self):
        return getattr(self._connections, "current", None)

    @contextmanager
    def _transaction(self, *, write=False, store: str = ""):
        # SQLite owns file-level locking and allows readers to see the last
        # committed state while a writer stages a transaction. Each project
        # has a separate database and connection lifecycle.
        index = self._index_path(store)
        index.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(index, timeout=5, isolation_level=None)
        previous = self._connection
        try:
            connection.execute("PRAGMA synchronous=FULL")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                # A project only needs the existing OS lease to set its
                # initial WAL mode. Normal project reads and writes use SQLite.
                with self._project_schema_guard(index) if store else nullcontext():
                    version = connection.execute("PRAGMA user_version").fetchone()[0]
                    if version == 0:
                        if store:
                            connection.execute("PRAGMA journal_mode=WAL")
                        connection.execute("BEGIN IMMEDIATE")
                        version = connection.execute("PRAGMA user_version").fetchone()[0]
                        if version == 0:
                            connection.execute("CREATE TABLE metadata (id INTEGER PRIMARY KEY CHECK(id=1), epoch TEXT NOT NULL, generation INTEGER NOT NULL)")
                            connection.execute("CREATE TABLE records (uri TEXT PRIMARY KEY, payload TEXT NOT NULL)")
                            connection.execute("CREATE TABLE latest (base_uri TEXT PRIMARY KEY, uri TEXT NOT NULL)")
                            connection.execute("CREATE INDEX latest_uri ON latest(uri)")
                            connection.execute("INSERT INTO metadata VALUES (1, ?, 0)", (secrets.token_hex(16),))
                            connection.execute("PRAGMA user_version=2")
                            version = 2
                        connection.commit()
            if version != 2:
                raise McpResourceError("Unsupported Resource database version; existing store was not changed")
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            self._connections.current = connection
            yield connection
            if connection.in_transaction:
                connection.rollback()
        except sqlite3.Error as exc:
            raise McpResourceError("Resource registry could not be loaded or committed; no publication was committed.") from exc
        finally:
            self._connections.current = previous
            connection.close()

    @staticmethod
    @contextmanager
    def _project_schema_guard(index: Path):
        lease = BackendOwnerLease(index.with_name("schema.lock"))
        deadline = time.monotonic() + 5
        while not lease.acquire():
            if time.monotonic() >= deadline:
                raise McpResourceError("Project Resource database could not initialize; no publication was committed.")
            time.sleep(.02)
        try:
            yield
        finally:
            lease.release()

    def _persist_locked(self) -> None:
        self._connection.commit()


__all__ = [
    "McpResourceError",
    "McpResourceRegistry",
    "RESOURCE_MIME_TYPE",
    "RESOURCE_SCHEMA",
    "RESOURCE_TEMPLATES",
]
