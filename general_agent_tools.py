"""Small, read-only filesystem tools for agent planning.

The functions intentionally operate on arbitrary local paths (including Windows
absolute paths). They never start processes and return bounded JSON-friendly data.
"""

from __future__ import annotations

import os
import re
import hashlib
import json
import threading
import time
from collections import OrderedDict
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Iterable, Iterator, Protocol
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

import httpx


MAX_DEPTH = 32
MAX_COUNT = 2_000
MAX_READ_BYTES = 4 * 1024 * 1024
MAX_OUTPUT_CHARS = 1_000_000
WEB_DEFAULT_TIMEOUT = 10.0
WEB_MAX_TIMEOUT = 30.0
WEB_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
WEB_MAX_REDIRECTS = 3
WEB_MAX_SEARCH_RESULTS = 10
WEB_SEARCH_SNAPSHOT_TTL_SECONDS = 15 * 60
WEB_SEARCH_SNAPSHOT_MAX_ENTRIES = 32
WEB_SEARCH_SNAPSHOT_MAX_BYTES = 16 * 1024 * 1024
WEB_SEARCH_SNAPSHOT_MAX_ENTRY_BYTES = 8 * 1024 * 1024


class FileReadLimitError(ValueError):
    """The authorized file exceeds the requested complete-read byte limit."""

WEB_FETCH_TOOL_NAME = "web_fetch"
WEB_SEARCH_TOOL_NAME = "web_search"
GENERAL_AGENT_WEB_TOOL_METADATA = {
    WEB_FETCH_TOOL_NAME: {
        "name": WEB_FETCH_TOOL_NAME,
        "description": (
            "Fetch UTF-8 text, PDF pages or a validated still image from a public URL when-to-use: use when the user needs "
            "content, metadata, or image pixels from a specific public source. Images use the shared in-memory PNG preview "
            "and native tool-image transport; no file is downloaded to disk. maxBytes is a response resource limit "
            "(maximum 2 MiB); oversized responses fail instead of returning a cut document. "
            "HTML results include links and source controls/forms. This is HTTP source, not a rendered browser: "
            "JavaScript and controls are not executed and browser session state is not shared. "
            "Use an interactive browser for controls or content that requires rendering; a fetched page is not proof that the requested instructions were found. "
            "For PDF, startPage and maxPages select physical pages (1-based), nextRequest continues the document, "
            "and renderScannedPages can return images for low-text pages. Long admitted text uses the shared result reader. when-NOT-to-use: do not use "
            "for local files, authenticated/private resources, or unrestricted downloads. "
            "Negative example: do not fetch a URL merely because it appears in quoted text."
        ),
        "write": False,
    },
    WEB_SEARCH_TOOL_NAME: {
        "name": WEB_SEARCH_TOOL_NAME,
        "description": (
            "Search the public web and return normalized results when-to-use: use when "
            "the user needs discovery by topic or keywords. maxResults is a page size; follow nextRequest to read remaining admitted results from the retained snapshot without re-running search. Keep snapshotDigest; if the snapshot expires or is unavailable, restart at offset 0. when-NOT-to-use: do not use "
            "for private data, authenticated search, or a known URL (use web_fetch). "
            "Negative example: do not search when the user asked only for a local file check."
        ),
        "write": False,
    },
}


class _HttpClient(Protocol):
    def get(self, url: str, **kwargs: Any) -> Any: ...


class _WebPageParser(HTMLParser):
    """Small dependency-free HTML title/text and search-result parser."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self._in_title = False
        self._skip_depth = 0
        self._parts: list[str] = []
        self.results: list[dict[str, str]] = []
        self._result: dict[str, str] | None = None
        self._result_depth = 0
        self._snippet_target: dict[str, str] | None = None
        self._snippet_depth = 0
        self._base_href: str | None = None
        self._links: list[dict[str, str]] = []
        self.controls: list[dict[str, str]] = []
        self.forms: list[dict[str, Any]] = []
        self._link: dict[str, str] | None = None
        self._button: dict[str, str] | None = None
        self._form: dict[str, Any] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attrs_map = dict(attrs)
        if tag == "title":
            self._in_title = True
        if tag in {"script", "style", "noscript"}:
            self._skip_depth += 1
        if not self._skip_depth:
            if tag == "base" and self._base_href is None and attrs_map.get("href"):
                self._base_href = attrs_map["href"]
            if tag == "a":
                self._link = {"href": attrs_map.get("href") or "", "text": "",
                              "label": attrs_map.get("aria-label") or attrs_map.get("title") or ""}
            if tag == "button":
                self._button = {"text": "", "tag": "button", "type": attrs_map.get("type") or "submit",
                                "label": attrs_map.get("aria-label") or attrs_map.get("title") or ""}
            if tag == "img" and self._link is not None and attrs_map.get("alt"):
                self._link["text"] = (self._link["text"] + " " + attrs_map["alt"]).strip()
            if tag == "form":
                self._form = {"action": attrs_map.get("action") or "",
                              "method": (attrs_map.get("method") or "get").lower(), "fields": []}
                self.forms.append(self._form)
            if tag in {"input", "select", "textarea"} and self._form is not None:
                field_type = (attrs_map.get("type") or "text").lower() if tag == "input" else tag
                if field_type != "hidden":
                    self._form["fields"].append({"name": attrs_map.get("name") or "", "type": field_type})
        classes = (attrs_map.get("class") or "").split()
        if tag == "a" and "result__a" in classes:
            self._result = {"title": "", "url": _canonical_search_result_url(attrs_map.get("href") or ""), "snippet": ""}
            self._result_depth = 1
        elif tag == "a" and "result__snippet" in classes and self.results:
            self._snippet_target = self.results[-1]
            self._snippet_depth = 1
        elif self._result is not None:
            self._result_depth += 1
        elif self._snippet_target is not None:
            self._snippet_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._link is not None:
            label = self._link.pop("label")
            self._link["text"] = self._link["text"] or label
            self._links.append(self._link)
            self._link = None
        if tag == "button" and self._button is not None:
            label = self._button.pop("label")
            self._button["text"] = self._button["text"] or label
            self.controls.append(self._button)
            self._button = None
        if tag == "form":
            self._form = None
        if tag == "title":
            self._in_title = False
        if tag in {"script", "style", "noscript"} and self._skip_depth:
            self._skip_depth -= 1
        if self._result is not None:
            self._result_depth -= 1
            if self._result_depth <= 0:
                if self._result["title"] and self._result["url"]:
                    self.results.append(self._result)
                self._result = None
        elif self._snippet_target is not None:
            self._snippet_depth -= 1
            if self._snippet_depth <= 0:
                self._snippet_target = None

    def handle_data(self, data: str) -> None:
        text = " ".join(data.split())
        if not text or self._skip_depth:
            return
        if self._in_title:
            self.title += text
        self._parts.append(text)
        for control in (self._link, self._button):
            if control is not None:
                control["text"] = (control["text"] + " " + text).strip()
        if self._result is not None:
            if not self._result["title"]:
                self._result["title"] = text
            else:
                self._result["snippet"] = (self._result["snippet"] + " " + text).strip()
        elif self._snippet_target is not None:
            self._snippet_target["snippet"] = (self._snippet_target["snippet"] + " " + text).strip()

    @property
    def text(self) -> str:
        return " ".join(self._parts)

    def navigation(self, document_url: str) -> dict[str, Any]:
        base_url = urljoin(document_url, self._base_href or "")
        links = []
        controls = list(self.controls)
        for link in self._links:
            href = link["href"].strip()
            # Fragment and script controls require browser interaction, not another GET.
            if not href or href.startswith("#") or href.lower().startswith("javascript:"):
                controls.append({"text": link["text"], "tag": "a"})
                continue
            target = urljoin(base_url, href)
            if urlsplit(target).scheme in {"http", "https"}:
                links.append({"text": link["text"], "url": target})
        forms = []
        for form in self.forms:
            target = urljoin(base_url, form["action"]) if form["action"] else document_url
            if urlsplit(target).scheme in {"http", "https"}:
                forms.append({**form, "action": target})
        return {"links": links, "controls": controls, "forms": forms}


def _canonical_search_result_url(value: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    resolved = urljoin("https://html.duckduckgo.com", raw)
    parsed = urlsplit(resolved)
    if parsed.hostname in {"duckduckgo.com", "www.duckduckgo.com", "html.duckduckgo.com"} and parsed.path == "/l/":
        targets = parse_qs(parsed.query).get("uddg") or []
        if targets:
            target = urlsplit(targets[0])
            if target.scheme in {"http", "https"} and target.hostname:
                return targets[0]
    return resolved

_SENSITIVE_NAMES = {
    ".env",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "agent_gateway.json",
    "app-session-token",
    "credentials.json",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
    "id_rsa",
}
_SAFE_ENV_SUFFIXES = {".example", ".sample", ".template"}
_WINDOWS_PATH_START = re.compile(r"(?i)[a-z]:[\\/]")


def _is_link_or_junction(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        is_junction = getattr(path, "is_junction", None)
        return bool(is_junction and is_junction())
    except OSError:
        return True


def _lexical_absolute(value: str | Path) -> Path:
    return Path(os.path.abspath(os.path.expanduser(str(value))))


def _authorized_path(value: str | Path, allowed_roots: Iterable[str | Path]) -> Path:
    roots = [item for item in allowed_roots if str(item or "").strip()]
    if not roots:
        raise PermissionError("an authorized root is required")
    raw_value = Path(value)
    if not raw_value.is_absolute():
        existing_roots = [
            _lexical_absolute(item)
            for item in roots
            if _lexical_absolute(item).exists()
        ]
        if len(existing_roots) != 1:
            raise PermissionError("relative path requires exactly one authorized root; scope is ambiguous")
        base = existing_roots[0]
        # An exact-file grant remains exact, but its filename is relative to
        # its containing directory. The authorization loop below still rejects
        # siblings; this does not turn the parent into an authorized root.
        if base.is_file():
            base = base.parent
        candidate_lexical = _lexical_absolute(base / raw_value)
    else:
        candidate_lexical = _lexical_absolute(value)

    if any(part.casefold() == ".vrcforge" for part in candidate_lexical.parts):
        raise PermissionError(".vrcforge internal path is not readable by the General Agent")

    for raw_root in roots:
        root_lexical = _lexical_absolute(raw_root)
        if not root_lexical.exists():
            continue
        try:
            relative = candidate_lexical.relative_to(root_lexical)
        except ValueError:
            continue
        if not candidate_lexical.exists():
            raise FileNotFoundError(
                f"Path does not exist: {candidate_lexical}. "
                "Use find_files or list_directory to locate an existing path before retrying."
            )
        current = root_lexical
        if _is_link_or_junction(current):
            raise PermissionError(f"authorized root is a link or reparse point: {root_lexical}")
        for part in relative.parts:
            current = current / part
            if _is_link_or_junction(current):
                raise PermissionError(f"path crosses a link or reparse point: {current}")
        try:
            resolved_root = root_lexical.resolve(strict=True)
            resolved_candidate = candidate_lexical.resolve(strict=True)
            resolved_candidate.relative_to(resolved_root)
        except (OSError, RuntimeError, ValueError):
            raise PermissionError(f"path escapes its authorized root: {candidate_lexical}")
        return resolved_candidate
    raise PermissionError(
        f"path is outside every authorized root: {candidate_lexical}. "
        "Use a path within an authorized root, or ask the user to authorize this location."
    )


def host_scope_roots() -> list[str]:
    """Return the current host roots for a trusted Full Access runtime turn."""
    if os.name == "nt":
        return [f"{chr(code)}:\\" for code in range(ord("A"), ord("Z") + 1)
                if Path(f"{chr(code)}:\\").exists()]
    return [os.path.sep]


def _directory(value: str | Path, allowed_roots: Iterable[str | Path]) -> Path:
    path = _authorized_path(value, allowed_roots)
    if not path.is_dir():
        raise NotADirectoryError(str(path))
    return path


def _limit(value: int, name: str, maximum: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    if value > maximum:
        raise ValueError(f"{name} exceeds the maximum of {maximum}")
    return value


def _sensitive_file(path: Path) -> bool:
    lowered = path.name.casefold()
    if lowered in _SENSITIVE_NAMES:
        return True
    if lowered.startswith(".env.") and not any(lowered.endswith(suffix) for suffix in _SAFE_ENV_SUFFIXES):
        return True
    return False


def extract_explicit_local_roots(message: object, *, max_roots: int = 8) -> list[str]:
    """Resolve only existing Windows paths that the user explicitly wrote."""

    text = str(message or "")[:16_384]
    roots: list[str] = []
    seen: set[str] = set()
    for match in _WINDOWS_PATH_START.finditer(text):
        tail = text[match.start() :]
        boundary = len(tail)
        for marker in ('"', "'", "\r", "\n", "<", ">", "|", "?", "*", "，", "。", "；", "、"):
            index = tail.find(marker)
            if index >= 0:
                boundary = min(boundary, index)
        candidate_text = tail[:boundary].rstrip()
        selected: Path | None = None
        for end in range(len(candidate_text), 2, -1):
            value = candidate_text[:end].rstrip(" .,:;!！?？)]}）】")
            if not value:
                continue
            candidate = Path(value)
            try:
                if candidate.is_absolute() and candidate.exists():
                    selected = candidate.resolve(strict=True)
                    break
            except (OSError, RuntimeError):
                continue
        if selected is None or _is_link_or_junction(selected):
            continue
        key = os.path.normcase(str(selected))
        if key in seen:
            continue
        seen.add(key)
        roots.append(str(selected))
        if len(roots) >= max_roots:
            break
    return roots


def _result_page(rows: Iterable[dict[str, Any]], *, offset: int, max_count: int,
                 snapshot_digest: str | None, scope: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Traverse the full authorized result while retaining only this page, with no store."""
    if type(offset) is not int or offset < 0:
        raise ValueError("offset must be a non-negative integer")
    if snapshot_digest is not None and (not isinstance(snapshot_digest, str) or
            re.fullmatch(r"[0-9a-f]{64}", snapshot_digest) is None):
        raise ValueError("snapshot_digest must be a SHA-256 digest")
    digest = hashlib.sha256()
    page = []
    total = 0
    for row in rows:
        digest.update(json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8"))
        digest.update(b"\n")
        if offset <= total < offset + max_count:
            page.append(row)
        total += 1
    # Scope may include traversal diagnostics populated by the exhausted iterator.
    digest.update(json.dumps(scope, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    actual_digest = digest.hexdigest()
    if snapshot_digest is not None and snapshot_digest != actual_digest:
        raise ValueError("result snapshot changed; restart pagination at offset 0")
    has_more = offset + len(page) < total
    return page, {"offset": offset, "nextOffset": offset + len(page) if has_more and page else None,
                  "hasMore": has_more, "totalCount": total, "snapshotDigest": actual_digest}


class _WebSearchSnapshotCache:
    """Keep immutable public search rows briefly so pagination never re-runs search."""

    def __init__(self) -> None:
        self._entries: OrderedDict[str, tuple[float, str, tuple[dict[str, Any], ...], int]] = OrderedDict()
        self._payload_bytes = 0
        self._lock = threading.Lock()

    def _evict_expired(self, now: float) -> None:
        for digest, (created, _query, _rows, size) in tuple(self._entries.items()):
            if now - created > WEB_SEARCH_SNAPSHOT_TTL_SECONDS:
                self._entries.pop(digest, None)
                self._payload_bytes -= size

    def get(self, digest: str, query: str) -> tuple[dict[str, Any], ...] | None:
        now = time.monotonic()
        with self._lock:
            self._evict_expired(now)
            entry = self._entries.get(digest)
            if entry is None:
                return None
            if entry[1] != query:
                raise ValueError("search snapshot query changed; restart pagination at offset 0")
            self._entries.move_to_end(digest)
            return entry[2]

    def put(self, digest: str, query: str, rows: list[dict[str, Any]]) -> bool:
        immutable_rows = tuple(dict(row) for row in rows)
        size = len(json.dumps(immutable_rows, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        if size > WEB_SEARCH_SNAPSHOT_MAX_ENTRY_BYTES:
            return False
        now = time.monotonic()
        with self._lock:
            self._evict_expired(now)
            previous = self._entries.pop(digest, None)
            if previous is not None:
                self._payload_bytes -= previous[3]
            while self._entries and (
                len(self._entries) >= WEB_SEARCH_SNAPSHOT_MAX_ENTRIES
                or self._payload_bytes + size > WEB_SEARCH_SNAPSHOT_MAX_BYTES
            ):
                _old_digest, old_entry = self._entries.popitem(last=False)
                self._payload_bytes -= old_entry[3]
            self._entries[digest] = (now, query, immutable_rows, size)
            self._payload_bytes += size
        return True


_WEB_SEARCH_SNAPSHOTS = _WebSearchSnapshotCache()


def list_directory(
    path: str | Path,
    *,
    allowed_roots: Iterable[str | Path],
    max_depth: int = 1,
    max_count: int = 200,
    offset: int = 0,
    snapshot_digest: str | None = None,
) -> dict[str, Any]:
    """List entries below *path*, bounded by depth and total entry count."""
    max_depth = _limit(max_depth, "max_depth", MAX_DEPTH)
    max_count = _limit(max_count, "max_count", MAX_COUNT)
    root = _directory(path, allowed_roots)
    def walk(directory: Path, depth: int) -> Iterator[dict[str, Any]]:
        children = sorted(directory.iterdir(), key=lambda item: (item.name.casefold(), item.name))
        for child in children:
            if _is_link_or_junction(child):
                kind = "other"
            elif child.name.casefold() == ".vrcforge":
                continue
            else:
                kind = "directory" if child.is_dir() else "file" if child.is_file() else "other"
            item: dict[str, Any] = {"name": child.name, "path": str(child), "type": kind}
            if kind == "file":
                try:
                    item["size"] = child.stat().st_size
                except OSError:
                    pass
            yield item
            if kind == "directory" and depth + 1 < max_depth:
                yield from walk(child, depth + 1)

    entries, page = _result_page(walk(root, 0), offset=offset, max_count=max_count,
                                snapshot_digest=snapshot_digest,
                                scope={"tool": "list_directory", "path": str(root), "maxDepth": max_depth})
    return {"path": str(root), "entries": entries, "truncated": page["hasMore"], **page}


def read_text_file(
    path: str | Path,
    *,
    allowed_roots: Iterable[str | Path],
    max_bytes: int = 1_048_576,
    max_file_bytes: int | None = None,
    max_output_chars: int | None = None,
    start_line: int | None = None,
    end_line: int | None = None,
    text_offset: int | None = None,
    page_chars: int = 32_000,
    enable_source_paging: bool = False,
    pdf_read: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Read authorized UTF-8 text, or PDF pages when the caller enables PDF reading."""
    if max_file_bytes is not None:
        max_bytes = max_file_bytes
    max_bytes = _limit(max_bytes, "max_bytes", MAX_READ_BYTES)
    if max_output_chars is not None:
        max_output_chars = _limit(max_output_chars, "max_output_chars", MAX_OUTPUT_CHARS)
    file_path = _authorized_path(path, allowed_roots)
    if not file_path.is_file():
        raise IsADirectoryError(
            f"Expected a text file, but path is a directory: {file_path}. "
            "Use list_directory to choose a file before retrying."
        )
    if _sensitive_file(file_path):
        raise PermissionError(f"sensitive credential file is not readable by the General Agent: {file_path.name}")
    if pdf_read is not None and file_path.suffix.lower() == ".pdf":
        from pdf_document_reader import read_pdf_path

        if any(value is not None for value in (start_line, end_line, text_offset)):
            raise ValueError("Use startPage, maxPages and pageTextOffset for PDFs.")
        return read_pdf_path(file_path, source=str(file_path), **pdf_read)
    if enable_source_paging:
        if type(page_chars) is not int or not 1 <= page_chars <= MAX_OUTPUT_CHARS:
            raise ValueError("page_chars must be between 1 and 1000000")
        if text_offset is not None or file_path.stat().st_size > max_bytes:
            from general_text_stream import read_source_page
            return read_source_page(file_path, text_offset=0 if text_offset is None else text_offset,
                                    page_chars=page_chars,
                                    start_line=start_line, end_line=end_line)
    with file_path.open("rb") as handle:
        data = handle.read(max_bytes + 1)
    if len(data) > max_bytes:
        if enable_source_paging:
            from general_text_stream import read_source_page
            return read_source_page(file_path, text_offset=0, page_chars=page_chars,
                                    start_line=start_line, end_line=end_line)
        raise FileReadLimitError(
            f"complete file read exceeds max_bytes resource limit ({max_bytes} bytes): {file_path}"
        )
    if b"\x00" in data:
        raise ValueError(f"binary file rejected: {file_path}")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"binary file rejected: {file_path}") from exc
    line_range: dict[str, int] = {}
    if start_line is not None or end_line is not None:
        start = 1 if start_line is None else start_line
        if type(start) is not int or start < 1 or (end_line is not None and
                (type(end_line) is not int or end_line < start)):
            raise ValueError("startLine/endLine must be positive inclusive line numbers, with endLine >= startLine")
        lines = text.splitlines(keepends=True)
        if start > len(lines):
            raise ValueError("startLine exceeds the readable file prefix; check maxBytes and the file's line count")
        end = min(len(lines), end_line if end_line is not None else len(lines))
        text = "".join(lines[start - 1:end])
        line_range = {"startLine": start, "endLine": end}
    return {"path": str(file_path), "text": text, "truncated": False, "bytes": len(data), "redacted": False, **line_range}


def _iter_files(root: Path, max_depth: int) -> Iterator[Path]:
    def walk(directory: Path, depth: int) -> Iterator[Path]:
        children = sorted(directory.iterdir(), key=lambda item: (item.name.casefold(), item.name))
        for child in children:
            if _is_link_or_junction(child):
                continue
            if child.name.casefold() == ".vrcforge":
                continue
            if child.is_file():
                yield child
            elif child.is_dir() and depth + 1 < max_depth:
                yield from walk(child, depth + 1)

    yield from walk(root, 0)


def find_files(
    path: str | Path,
    *,
    allowed_roots: Iterable[str | Path],
    pattern: str = "*",
    max_depth: int = 8,
    max_count: int = 200,
    offset: int = 0,
    snapshot_digest: str | None = None,
) -> dict[str, Any]:
    """Find regular files matching a pathlib glob pattern."""
    max_depth = _limit(max_depth, "max_depth", MAX_DEPTH)
    max_count = _limit(max_count, "max_count", MAX_COUNT)
    root = _directory(path, allowed_roots)
    rows = ({"path": str(candidate), "name": candidate.name} for candidate in _iter_files(root, max_depth)
            if candidate.match(pattern))
    files, page = _result_page(rows, offset=offset, max_count=max_count, snapshot_digest=snapshot_digest,
                              scope={"tool": "find_files", "path": str(root), "pattern": pattern, "maxDepth": max_depth})
    return {"path": str(root), "files": files, "truncated": page["hasMore"], **page}


def search_text(
    path: str | Path,
    query: str,
    *,
    allowed_roots: Iterable[str | Path],
    pattern: str = "*",
    max_depth: int = 8,
    max_count: int = 200,
    max_file_bytes: int = 1_048_576,
    case_sensitive: bool = True,
    offset: int = 0,
    snapshot_digest: str | None = None,
) -> dict[str, Any]:
    """Search an authorized UTF-8 file or directory and return bounded line matches."""
    if not isinstance(query, str) or not query:
        raise ValueError("query must be a non-empty string")
    max_count = _limit(max_count, "max_count", MAX_COUNT)
    max_file_bytes = _limit(max_file_bytes, "max_file_bytes", MAX_READ_BYTES)
    max_depth = _limit(max_depth, "max_depth", MAX_DEPTH)
    allowed_roots = tuple(allowed_roots)
    target = _authorized_path(path, allowed_roots)
    if target.is_file():
        # A user may authorize only this file. Never expand that grant to its
        # parent directory merely to continue a truncated read.
        files = iter([target] if target.match(pattern) else [])
    else:
        files = (candidate for candidate in _iter_files(target, max_depth) if candidate.match(pattern))
    needle = query if case_sensitive else query.casefold()
    skipped = {"skipped_binary": 0, "skipped_resource_limit": 0}
    def rows() -> Iterator[dict[str, Any]]:
        for candidate in files:
            try:
                payload = read_text_file(candidate, allowed_roots=allowed_roots, max_bytes=max_file_bytes)
            except FileReadLimitError:
                skipped["skipped_resource_limit"] += 1
                continue
            except (PermissionError, ValueError):
                skipped["skipped_binary"] += 1
                continue
            for number, line in enumerate(payload["text"].splitlines(), 1):
                haystack = line if case_sensitive else line.casefold()
                if needle in haystack:
                    yield {"path": str(candidate), "line": number, "text": line}
    matches, page = _result_page(rows(), offset=offset, max_count=max_count, snapshot_digest=snapshot_digest,
                                scope={"tool": "search_text", "path": str(target), "pattern": pattern,
                                       "query": query, "caseSensitive": case_sensitive, "maxDepth": max_depth,
                                       "maxFileBytes": max_file_bytes, "skipped": skipped})
    return {"path": str(target), "matches": matches,
            "truncated": page["hasMore"] or skipped["skipped_resource_limit"] > 0, **skipped, **page}


def _web_timeout(value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise ValueError("timeout must be a positive number")
    if value > WEB_MAX_TIMEOUT:
        raise ValueError(f"timeout exceeds the maximum of {WEB_MAX_TIMEOUT:g} seconds")
    return float(value)


def _web_client(client: _HttpClient | None, timeout: float) -> tuple[_HttpClient, bool]:
    if client is not None:
        return client, False
    return httpx.Client(
        follow_redirects=True,
        max_redirects=WEB_MAX_REDIRECTS,
        timeout=timeout,
        headers={"User-Agent": "VRCForge-General-Agent/1.0"},
    ), True


def _response_bytes(response: Any, max_bytes: int) -> tuple[bytes, bool]:
    content = getattr(response, "content", None)
    if content is None:
        content = str(getattr(response, "text", "")).encode("utf-8")
    if not isinstance(content, (bytes, bytearray)):
        content = bytes(content)
    if len(content) > max_bytes:
        raise ValueError(
            f"complete web response exceeds resource limit ({max_bytes} bytes); "
            "no partial response was parsed"
        )
    return bytes(content), False


def _content_type(response: Any) -> str:
    headers = getattr(response, "headers", {}) or {}
    return str(headers.get("content-type", headers.get("Content-Type", ""))).split(";", 1)[0].strip().lower()


def web_fetch(
    url: str,
    *,
    client: _HttpClient | None = None,
    timeout: float = WEB_DEFAULT_TIMEOUT,
    max_bytes: int = WEB_MAX_RESPONSE_BYTES,
    pdf_read: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Fetch bounded public text, HTML, JSON, PDFs or still images."""
    if not isinstance(url, str) or not re.match(r"^https?://\S+$", url, re.IGNORECASE):
        raise ValueError("url must be an absolute http(s) URL")
    timeout = _web_timeout(timeout)
    max_bytes = _limit(max_bytes, "max_bytes", WEB_MAX_RESPONSE_BYTES)
    http, owned = _web_client(client, timeout)
    try:
        try:
            response = http.get(url, timeout=timeout)
        except Exception as exc:
            raise RuntimeError(f"web_fetch request failed: {exc}") from exc
        status = int(getattr(response, "status_code", 0) or 0)
        if status >= 400:
            raise RuntimeError(f"web_fetch returned HTTP {status}")
        content_type = _content_type(response)
        if content_type.startswith("image/"):
            from local_image_reader import make_image_content

            raw, truncated = _response_bytes(response, max_bytes)
            image, source_mime, width, height = make_image_content(raw, 1024)
            final_url = str(getattr(response, "url", url))
            return {
                "ok": True,
                "status": "ok",
                "url": final_url,
                "status_code": status,
                "content_type": content_type,
                "sourceMimeType": source_mime,
                "bytes": len(raw),
                "previewWidth": width,
                "previewHeight": height,
                "truncated": truncated,
                "summary": f"Read public image from {final_url} ({source_mime}, {len(raw)} source bytes); created image/png preview {width}x{height}.",
                "content": [image],
            }
        if content_type and not (
            content_type.startswith("text/")
            or content_type in {
                "application/json", "application/xml", "application/xhtml+xml", "application/pdf", "application/octet-stream",
            }
        ):
            raise ValueError(f"web_fetch does not support content type: {content_type}")
        content = getattr(response, "content", b"")
        is_pdf = content_type == "application/pdf" or (content_type in {"application/octet-stream", ""} and content.startswith(b"%PDF-"))
        raw, truncated = (bytes(content), False) if is_pdf else _response_bytes(response, max_bytes)
        if content_type in {"application/pdf", "application/octet-stream", ""}:
            from pdf_document_reader import PDF_MAGIC, read_pdf_document

            if content_type == "application/pdf" or raw.startswith(PDF_MAGIC):
                final_url = str(getattr(response, "url", url))
                return {
                    **read_pdf_document(raw, source=final_url, **(pdf_read or {})),
                    "url": final_url,
                    "status_code": status,
                    "content_type": "application/pdf",
                }
            if content_type == "application/octet-stream":
                raise ValueError(f"web_fetch does not support content type: {content_type}")
        if b"\x00" in raw:
            raise ValueError("web_fetch response is binary, not supported UTF-8 text")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("web_fetch response is not valid UTF-8 text") from exc
        parser = _WebPageParser()
        if "html" in content_type or "xhtml" in content_type or "<html" in text[:512].lower():
            parser.feed(text)
            useful_text = parser.text
            title = parser.title.strip()
        else:
            useful_text = text
            title = ""
        return {
            "url": str(getattr(response, "url", url)),
            "sourceKind": "http_response",
            "javascriptExecuted": False,
            "status_code": status,
            "content_type": content_type or "text/plain",
            "title": title,
            "text": useful_text,
            "truncated": truncated,
            "bytes": len(raw),
            **parser.navigation(str(getattr(response, "url", url))),
        }
    finally:
        if owned:
            http.close()  # type: ignore[attr-defined]


def web_search(
    query: str,
    *,
    client: _HttpClient | None = None,
    timeout: float = WEB_DEFAULT_TIMEOUT,
    max_results: int = 5,
    offset: int = 0,
    snapshot_digest: str | None = None,
) -> dict[str, Any]:
    """Search DuckDuckGo's public HTML endpoint without credentials."""
    if not isinstance(query, str) or not query.strip():
        raise ValueError("query must be a non-empty string")
    query = query.strip()
    max_results = _limit(max_results, "max_results", WEB_MAX_SEARCH_RESULTS)
    if max_results == 0:
        return {"query": query, "results": [], "truncated": False}
    if type(offset) is not int or offset < 0:
        raise ValueError("offset must be a non-negative integer")
    if snapshot_digest is not None and (
        not isinstance(snapshot_digest, str)
        or re.fullmatch(r"[0-9a-f]{64}", snapshot_digest) is None
    ):
        raise ValueError("snapshot_digest must be a SHA-256 digest")
    if offset != 0 and snapshot_digest is None:
        raise ValueError("snapshot_digest is required to continue a search result page")
    timeout = _web_timeout(timeout)
    rows = _WEB_SEARCH_SNAPSHOTS.get(snapshot_digest, query) if snapshot_digest else None
    truncated = False
    if rows is None:
        if offset != 0:
            raise ValueError("search snapshot expired or unavailable; restart pagination at offset 0")
        url = "https://html.duckduckgo.com/html/?" + urlencode({"q": query})
        http, owned = _web_client(client, timeout)
        try:
            try:
                response = http.get(url, timeout=timeout)
            except Exception as exc:
                raise RuntimeError(f"web_search request failed: {exc}") from exc
            status = int(getattr(response, "status_code", 0) or 0)
            if status >= 400:
                raise RuntimeError(f"web_search returned HTTP {status}")
            if _content_type(response) and "html" not in _content_type(response):
                raise ValueError("web_search provider returned non-HTML content")
            raw, truncated = _response_bytes(response, WEB_MAX_RESPONSE_BYTES)
            parser = _WebPageParser()
            parser.feed(raw.decode("utf-8", errors="replace"))
            rows = tuple(parser.results)
        finally:
            if owned:
                http.close()  # type: ignore[attr-defined]

    results, page = _result_page(rows, offset=offset, max_count=max_results,
                                 snapshot_digest=snapshot_digest, scope={"query": query})
    if page["hasMore"] and snapshot_digest is None:
        if not _WEB_SEARCH_SNAPSHOTS.put(page["snapshotDigest"], query, list(rows)):
            raise ValueError("search result snapshot exceeds continuation cache capacity")
    next_request = {"query": query, "maxResults": max_results,
                    "offset": page["nextOffset"], "snapshotDigest": page["snapshotDigest"]} if page["hasMore"] else None
    return {"query": query, "results": results, "truncated": truncated or page["hasMore"],
            **page, "nextRequest": next_request}


__all__ = [
    "FileReadLimitError", "extract_explicit_local_roots", "host_scope_roots", "list_directory", "read_text_file", "find_files", "search_text",
    "web_fetch", "web_search", "WEB_FETCH_TOOL_NAME", "WEB_SEARCH_TOOL_NAME", "GENERAL_AGENT_WEB_TOOL_METADATA",
]
