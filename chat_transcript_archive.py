"""Lossless content-addressed blobs for oversized durable chat agent items."""
from __future__ import annotations

import copy
import gzip
import hashlib
import json
import os
import re
import stat
import threading
from collections import OrderedDict
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping, Sequence

ARCHIVE_SCHEMA = "vrcforge.chat_transcript_archive.v1"
ARCHIVE_REF_KEY = "__vrcforge_chat_transcript_archive__"
ARCHIVE_INLINE_ITEM_MAX_BYTES = 64 * 1024
REF_FIELD = ARCHIVE_REF_KEY
MODEL_CONTEXT_FIELDS = frozenset({"detail", "blockHandoff", "summarizedItemIds", "lastPublicItemId", "compactionRecovery"})
_MODEL_CONTEXT_INDEX = "modelContextStoredSeparately"
ARCHIVE_MAX_UNCOMPRESSED_BYTES = 128 * 1024 * 1024
DOCUMENT_VERSIONS = (1, 2)
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_BLOB_CACHE_LIMIT = 32 * 1024 * 1024
_BLOB_CACHE_LOCK = threading.Lock()
_BLOB_CACHE: OrderedDict[Path, tuple[tuple[int, ...], dict[str, Any], bytes]] = OrderedDict()
_BLOB_CACHE_BYTES = 0


class ChatTranscriptArchiveError(ValueError):
    """Raised when an archive reference or blob fails integrity/scope checks."""


class _ValidatedArchiveReuse:
    """Transaction-local references captured while validating archived blobs."""

    __slots__ = ("_refs",)

    def __init__(self, refs: Mapping[str, Mapping[str, Any]]) -> None:
        self._refs = MappingProxyType({digest: MappingProxyType(dict(ref)) for digest, ref in refs.items()})


def _canonical_bytes(value: Any) -> bytes:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise ChatTranscriptArchiveError("chat item is not canonical JSON") from exc


def _chat_id(chat: Mapping[str, Any]) -> str:
    value = str(chat.get("id") or "").strip()
    if not value:
        raise ChatTranscriptArchiveError("chat id is required for archived items")
    return value


def _archive_digest(chat_id: str, item_bytes: bytes) -> str:
    return hashlib.sha256(chat_id.encode("utf-8") + b"\0" + item_bytes).hexdigest()


def _link_like(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    # Windows junctions and other reparse points must not redirect the archive root.
    return bool(getattr(info, "st_file_attributes", 0) & 0x400)


def blob_path(store_path: str | Path, digest: str) -> Path:
    """Return the only archive path allowed for a store and digest."""
    normalized = str(digest or "").strip()
    if not _DIGEST_RE.fullmatch(normalized):
        raise ChatTranscriptArchiveError("archive digest is invalid")
    store = Path(store_path)
    if not store.name or store.name in {".", ".."}:
        raise ChatTranscriptArchiveError("store path is invalid")
    root_unresolved = store.parent / f".{store.name}.archive"
    shard_unresolved = root_unresolved / normalized[:2]
    file_unresolved = shard_unresolved / f"{normalized}.json.gz"
    for candidate in (root_unresolved, shard_unresolved, file_unresolved):
        if _link_like(candidate):
            raise ChatTranscriptArchiveError("archive path contains a link-like component")
    root = root_unresolved.resolve(strict=False)
    candidate = (root / normalized[:2] / f"{normalized}.json.gz").resolve(strict=False)
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise ChatTranscriptArchiveError("archive path escapes store root") from exc
    return candidate


def _validate_ref(ref: Mapping[str, Any]) -> dict[str, Any]:
    required = {"schema", "digest", "chatId", "itemId", "itemType", "sha256", "uncompressedBytes", "compressedBytes", "codec"}
    if (set(ref) != required or ref.get("schema") != ARCHIVE_SCHEMA
            or ref.get("codec") != "gzip"
            or ref.get("itemType") not in {"agent", "compact"}):
        raise ChatTranscriptArchiveError("archive reference shape is invalid")
    digest = ref.get("digest")
    content_hash = ref.get("sha256")
    if not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest):
        raise ChatTranscriptArchiveError("archive digest is invalid")
    if not isinstance(content_hash, str) or not _DIGEST_RE.fullmatch(content_hash):
        raise ChatTranscriptArchiveError("archive content hash is invalid")
    for field in ("chatId", "itemId"):
        value = ref.get(field)
        if not isinstance(value, str) or not value.strip() or len(value) > 1024:
            raise ChatTranscriptArchiveError(f"archive {field} is invalid")
    for field in ("uncompressedBytes", "compressedBytes"):
        value = ref.get(field)
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ChatTranscriptArchiveError(f"archive {field} is invalid")
    if ref["uncompressedBytes"] > ARCHIVE_MAX_UNCOMPRESSED_BYTES:
        raise ChatTranscriptArchiveError("archive uncompressed size exceeds cap")
    if ref["compressedBytes"] > ARCHIVE_MAX_UNCOMPRESSED_BYTES + 1024 * 1024:
        raise ChatTranscriptArchiveError("archive compressed size exceeds cap")
    return dict(ref)


def is_archived_item(item: Any) -> bool:
    """Return whether an index item has a structurally valid archive reference."""
    if not isinstance(item, Mapping) or REF_FIELD not in item:
        return False
    ref = item.get(REF_FIELD)
    try:
        normalized = _validate_ref(ref) if isinstance(ref, Mapping) else None
    except ChatTranscriptArchiveError:
        return False
    index_shape_ok = (
        item.get("type") == "compact" and item.get(_MODEL_CONTEXT_INDEX) is True
        and not (MODEL_CONTEXT_FIELDS & item.keys())
    ) or set(item).issubset({"id", "type", "createdAt", REF_FIELD})
    created_at_ok = "createdAt" not in item or isinstance(item.get("createdAt"), str)
    return (normalized is not None and index_shape_ok and item.get("type") == normalized["itemType"]
            and isinstance(item.get("id"), str) and bool(item["id"].strip())
            and created_at_ok and normalized["itemId"] == item["id"])


def _reject_input_ref(item: Any) -> None:
    if isinstance(item, Mapping) and ARCHIVE_REF_KEY in item:
        raise ChatTranscriptArchiveError("encode_chats accepts hydrated items, not archive references")


def _has_compaction_recovery(item: Mapping[str, Any]) -> bool:
    if item.get("compactionRecovery"):
        return True
    response = item.get("response")
    return isinstance(response, Mapping) and bool((response.get("contextCompaction") or {}).get("recovery"))


def encode_chats(
    chats: Sequence[Mapping[str, Any]],
    *,
    reuse: _ValidatedArchiveReuse | None = None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Pack oversized agent items and return `(index_chats, pending_blobs)`.

    The function is pure: it only returns bytes and does not create directories or files.
    """
    packed_chats: list[dict[str, Any]] = []
    pending: dict[str, dict[str, Any]] = {}
    if reuse is not None and not isinstance(reuse, _ValidatedArchiveReuse):
        raise ChatTranscriptArchiveError("archive reuse must come from validated source records")
    for chat_value in chats:
        if not isinstance(chat_value, Mapping):
            raise ChatTranscriptArchiveError("chat must be an object")
        chat_id = _chat_id(chat_value)
        items = chat_value.get("items")
        if not isinstance(items, list):
            packed_chats.append(copy.deepcopy(dict(chat_value)))
            continue
        chat = dict(chat_value)
        packed_items: list[Any] = []
        for item in items:
            _reject_input_ref(item)
            if not isinstance(item, Mapping) or item.get("type") not in {"agent", "compact"}:
                packed_items.append(item)
                continue
            item_copy = dict(item)
            display = None
            if item_copy["type"] == "compact" and MODEL_CONTEXT_FIELDS & item_copy.keys():
                display = {key: value for key, value in item_copy.items() if key not in MODEL_CONTEXT_FIELDS}
                item_copy = {key: value for key, value in item_copy.items()
                             if key in MODEL_CONTEXT_FIELDS or key in {"id", "type", "createdAt"}}
            raw = _canonical_bytes(item_copy)
            # Recovery is cold data even when the surrounding item is small;
            # archive it so the save receipt can always return one locator.
            if display is None and len(raw) <= ARCHIVE_INLINE_ITEM_MAX_BYTES and not _has_compaction_recovery(item_copy):
                packed_items.append(item_copy)
                continue
            if len(raw) > ARCHIVE_MAX_UNCOMPRESSED_BYTES:
                raise ChatTranscriptArchiveError("archived item exceeds archive size cap")
            item_id = str(item_copy.get("id") or "").strip()
            if not item_id:
                raise ChatTranscriptArchiveError("archived item id is required")
            if "createdAt" in item_copy and not isinstance(item_copy["createdAt"], str):
                raise ChatTranscriptArchiveError("archived item createdAt is invalid")
            digest = _archive_digest(chat_id, raw)
            metadata = {
                "schema": ARCHIVE_SCHEMA,
                "digest": digest,
                "chatId": chat_id,
                "itemId": item_id,
                "itemType": item_copy["type"],
                "sha256": hashlib.sha256(raw).hexdigest(),
                "uncompressedBytes": len(raw),
                "codec": "gzip",
            }
            reusable = reuse._refs.get(digest) if reuse is not None else None
            if reusable is not None:
                validated_reusable = _validate_ref(reusable)
                if any(validated_reusable[field] != metadata[field] for field in metadata):
                    raise ChatTranscriptArchiveError("validated archive reuse metadata mismatch")
                metadata = validated_reusable
            else:
                compressed = gzip.compress(raw, compresslevel=9, mtime=0)
                metadata["compressedBytes"] = len(compressed)
                _validate_ref(metadata)
            existing = pending.get(digest)
            if reusable is None:
                if existing is not None and existing["data"] != compressed:
                    raise ChatTranscriptArchiveError("archive digest collision")
                pending[digest] = {**metadata, "data": compressed}
            ref_item: dict[str, Any] = {"id": item_id, "type": item_copy["type"], ARCHIVE_REF_KEY: metadata}
            if "createdAt" in item_copy:
                ref_item["createdAt"] = item_copy["createdAt"]
            if display is not None:
                ref_item = {**display, **ref_item, _MODEL_CONTEXT_INDEX: True}
            packed_items.append(ref_item)
        chat["items"] = packed_items
        # Detach the packed record after replacing large items by references.
        packed_chats.append(copy.deepcopy(chat))
    return packed_chats, pending


def _blob_file_identity(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _read_blob(store_path: str | Path, ref: Mapping[str, Any], *, use_cache: bool = True) -> dict[str, Any]:
    global _BLOB_CACHE_BYTES
    normalized = _validate_ref(ref)
    digest = normalized["digest"]
    path = blob_path(store_path, digest)
    try:
        with path.open("rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ChatTranscriptArchiveError("archive blob is missing")
            if info.st_size != normalized["compressedBytes"]:
                raise ChatTranscriptArchiveError("archive compressed size mismatch")
            identity = _blob_file_identity(info)
            raw = None
            if use_cache:
                with _BLOB_CACHE_LOCK:
                    cached = _BLOB_CACHE.get(path)
                    if cached is not None and cached[:2] == (identity, normalized):
                        _BLOB_CACHE.move_to_end(path)
                        raw = cached[2]
            cache_miss = raw is None
            if cache_miss:
                with gzip.GzipFile(fileobj=handle, mode="rb") as stream:
                    raw = stream.read(normalized["uncompressedBytes"] + 1)
                    if len(raw) != normalized["uncompressedBytes"] or stream.read(1):
                        raise ChatTranscriptArchiveError("archive uncompressed size mismatch")
                if handle.read(1):
                    raise ChatTranscriptArchiveError("archive has trailing bytes")
                if _blob_file_identity(os.fstat(handle.fileno())) != identity:
                    raise ChatTranscriptArchiveError("archive changed while reading")
        if cache_miss:
            if hashlib.sha256(raw).hexdigest() != normalized["sha256"]:
                raise ChatTranscriptArchiveError("archive content hash mismatch")
            if _archive_digest(normalized["chatId"], raw) != digest:
                raise ChatTranscriptArchiveError("archive chat binding mismatch")
    except FileNotFoundError as exc:
        raise ChatTranscriptArchiveError("archive blob is missing") from exc
    except ChatTranscriptArchiveError:
        raise
    except (OSError, EOFError, gzip.BadGzipFile) as exc:
        raise ChatTranscriptArchiveError("archive gzip is invalid") from exc
    try:
        item = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ChatTranscriptArchiveError("archive JSON is invalid") from exc
    if (not isinstance(item, dict) or item.get("id") != normalized["itemId"]
            or item.get("type") != normalized["itemType"]):
        raise ChatTranscriptArchiveError("archive item identity mismatch")
    if use_cache and cache_miss and len(raw) <= _BLOB_CACHE_LIMIT:
        with _BLOB_CACHE_LOCK:
            old = _BLOB_CACHE.pop(path, None)
            if old is not None:
                _BLOB_CACHE_BYTES -= len(old[2])
            _BLOB_CACHE[path] = (identity, normalized, raw)
            _BLOB_CACHE_BYTES += len(raw)
            while _BLOB_CACHE_BYTES > _BLOB_CACHE_LIMIT:
                _, (_, _, evicted) = _BLOB_CACHE.popitem(last=False)
                _BLOB_CACHE_BYTES -= len(evicted)
    return item


def decode_chats_with_reuse(
    chats: Sequence[Mapping[str, Any]], store_path: str | Path,
    *, unavailable: dict[tuple[str, str], dict[str, Any]] | None = None, include_model_context: bool = True,
) -> tuple[list[dict[str, Any]], _ValidatedArchiveReuse]:
    """Hydrate packed chats and capture verified refs for one storage transaction."""
    hydrated: list[dict[str, Any]] = []
    reusable_refs: dict[str, dict[str, Any]] = {}
    for chat_value in chats:
        if not isinstance(chat_value, Mapping):
            raise ChatTranscriptArchiveError("chat must be an object")
        chat = copy.deepcopy(dict(chat_value)); chat_id = _chat_id(chat)
        items = chat.get("items")
        if not isinstance(items, list): hydrated.append(chat); continue
        result_items: list[Any] = []
        for item in items:
            if not isinstance(item, Mapping) or ARCHIVE_REF_KEY not in item:
                result_items.append(item); continue
            ref = item[ARCHIVE_REF_KEY]
            if not isinstance(ref, Mapping) or str(ref.get("chatId") or "") != chat_id:
                raise ChatTranscriptArchiveError("archive reference chat scope mismatch")
            if not is_archived_item(item):
                raise ChatTranscriptArchiveError("archive index placeholder is invalid")
            try:
                full = read_transcript_item(item, store_path, include_model_context=include_model_context)
            except ChatTranscriptArchiveError:
                if unavailable is None:
                    raise
                unavailable[(chat_id, item["id"])] = item
                result_items.append({
                    "id": item["id"], "type": "error", "text": "Archived history item is unavailable.",
                    "code": "chat_archive_unavailable",
                    **({"createdAt": item["createdAt"]} if "createdAt" in item else {}),
                })
                continue
            if str(item.get("id") or "") != str(full.get("id") or "") or item.get("type") != full.get("type"):
                raise ChatTranscriptArchiveError("archive index identity mismatch")
            sentinel = object()
            if item.get("createdAt", sentinel) != full.get("createdAt", sentinel):
                raise ChatTranscriptArchiveError("archive index createdAt mismatch")
            if include_model_context or not item.get(_MODEL_CONTEXT_INDEX):
                reusable_refs[str(ref["digest"])] = _validate_ref(ref)
            result_items.append(full)
        chat["items"] = result_items; hydrated.append(chat)
    return hydrated, _ValidatedArchiveReuse(reusable_refs)


def prune_unreferenced_blobs(
    store_path: str | Path,
    previous_chats: Sequence[Mapping[str, Any]],
    current_chats: Sequence[Mapping[str, Any]],
) -> dict[str, int]:
    """Delete only validated old archive blobs no longer referenced by the committed snapshot.

    Call after the owning transcript document commits. Unknown files and blobs
    whose existing content no longer validates are preserved.
    """
    previous: dict[str, dict[str, Any]] = {}
    current: set[str] = set()
    for chats, target in ((previous_chats, previous), (current_chats, None)):
        for chat in chats:
            if not isinstance(chat, Mapping):
                continue
            items = chat.get("items")
            if not isinstance(items, list):
                continue
            for item in items:
                if not is_archived_item(item):
                    continue
                # is_archived_item already validated the exact ref shape.
                ref = dict(item[REF_FIELD])
                if target is None:
                    current.add(ref["digest"])
                else:
                    target.setdefault(ref["digest"], ref)

    deleted_count = left_behind_count = 0
    for digest, ref in previous.items():
        if digest in current:
            continue
        try:
            path = blob_path(store_path, digest)
            if not path.exists():
                continue
            if not path.is_file() or _link_like(path):
                left_behind_count += 1
                continue
            # Reuse the archive reader's existing binding, size, and digest
            # validation before deleting bytes that may have been replaced.
            _read_blob(store_path, ref, use_cache=False)
            path.unlink()
            deleted_count += 1
        except FileNotFoundError:
            continue
        except (OSError, ChatTranscriptArchiveError):
            left_behind_count += 1
            continue
    return {"deletedCount": deleted_count, "leftBehindCount": left_behind_count}


def decode_chats(chats: Sequence[Mapping[str, Any]], store_path: str | Path) -> list[dict[str, Any]]:
    """Hydrate packed chats, validating every referenced blob and scope."""
    hydrated, _reuse = decode_chats_with_reuse(chats, store_path)
    return hydrated


def read_archived_item(ref: Mapping[str, Any], store_path: str | Path) -> dict[str, Any]:
    """Read one validated archived item blob without hydrating its chat."""
    return _read_blob(store_path, ref)


def read_transcript_item(
    item: Mapping[str, Any], store_path: str | Path, *, include_model_context: bool = True,
) -> dict[str, Any]:
    if not item.get(_MODEL_CONTEXT_INDEX):
        return read_archived_item(item[REF_FIELD], store_path)
    display = {key: value for key, value in item.items() if key not in (REF_FIELD, _MODEL_CONTEXT_INDEX)}
    if include_model_context:
        model = read_archived_item(item[REF_FIELD], store_path)
        if model.get("createdAt") != display.get("createdAt"):
            raise ChatTranscriptArchiveError("model context createdAt does not match its display record")
        display.update({key: model[key] for key in MODEL_CONTEXT_FIELDS if key in model})
    return display
