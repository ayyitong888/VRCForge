"""Read an approved package without touching Unity or the destination project."""

from __future__ import annotations

import hashlib
import os
import re
import tarfile
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack
from contextvars import copy_context
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Any

from backend.common.paths import stat_identity
from backend.diagnostics.dispatch_timing import tool_interval
from backend.unity.package_inventory import unitypackage_member_parts
from outfit_package_inspector import UnityPackageSourceReader
from unity_mcp_core_client import runtime_stop_requested


def import_meta_guid(data: bytes) -> str:
    # Only the top-level identity counts. Importers can also store nested GUID references.
    match = re.search(rb"(?m)^guid:[ \t]*([0-9a-fA-F]{32})[ \t]*\r?$", data.removeprefix(b"\xef\xbb\xbf"))
    return match[1].decode("ascii").lower() if match else ""


def package_assets(source, expected: set[str]) -> dict[str, dict[str, Any]]:
    assets = {}
    groups = {}
    with tarfile.open(fileobj=source, mode="r|*") as archive:
        for member in archive:
            if not member.isfile():
                continue
            parts = unitypackage_member_parts(member.name)
            if parts is None or parts[1] not in {"pathname", "asset", "asset.meta"}:
                continue
            guid, leaf = parts
            record = groups.setdefault(guid, {"group": guid})
            extracted = archive.extractfile(member)
            if extracted is None:
                raise RuntimeError(f"UnityPackage member is unreadable: {member.name}")
            if leaf == "pathname":
                asset_path = extracted.read(32768).decode("utf-8", errors="replace").strip().replace("\\", "/")
                if asset_path in expected:
                    # Keep the same record as later members arrive in any archive order.
                    assets[asset_path] = record
            elif leaf == "asset.meta":
                meta = extracted.read(32768)
                record["folderAsset"] = b"folderAsset: yes" in meta
                record["guid"] = import_meta_guid(meta)
            else:
                record["assetSha256"] = hashlib.file_digest(extracted, "sha256").hexdigest()
    return assets


@dataclass(frozen=True)
class PackageReadback:
    identity: dict
    assets: dict

    def current_assets(self) -> dict:
        path = Path(self.identity["path"])
        if stat_identity(path, kind="Import source file") != self.identity:
            raise RuntimeError("UnityPackage changed before content readback.")
        return self.assets


def _scan(path: Path, expected: set[str], digest: str, stop: Event) -> PackageReadback:
    with tool_interval("importSourceRead"):
        try:
            identity = stat_identity(path, kind="Import source file")
            with path.open("rb") as source:
                opened = os.fstat(source.fileno())
                if (opened.st_dev, opened.st_ino) != (identity["device"], identity["inode"]):
                    raise RuntimeError("UnityPackage changed while opening the source.")
                # Bind the very stream used for member evidence, including any gzip tail.
                reader = UnityPackageSourceReader(source, opened, cancelled=stop.is_set)
                assets = package_assets(reader, expected)
                facts = {"scanLimit": None}
                reader.finish(facts)
                if facts["scanLimit"] or facts["packageSource"]["sha256"] != digest:
                    raise RuntimeError("UnityPackage differs from the approved source.")
            return PackageReadback(identity, assets)
        except (OSError, tarfile.TarError, EOFError) as exc:
            raise RuntimeError(f"UnityPackage source readback failed: {exc}") from exc


def start_source_read(scope: ExitStack, path: str, paths: list[str], digest: str) -> Future[PackageReadback]:
    # End this operation's only reader before journal-owned materializations can be released.
    stop = Event()

    def close():
        with tool_interval("importReaderShutdown"):
            stop.set()
            pool.shutdown(wait=True, cancel_futures=True)

    with tool_interval("importReaderSubmit"):
        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="import-readback")
        scope.callback(close)
        return pool.submit(copy_context().run, _scan, Path(path), set(paths), digest, stop)


@tool_interval("importReaderJoin")
def finish_source_read(future: Future[PackageReadback]) -> PackageReadback:
    while not future.done():
        if runtime_stop_requested():
            raise RuntimeError("Stopped while waiting for UnityPackage source readback.")
        try:
            return future.result(timeout=0.1)
        except TimeoutError:
            continue
    return future.result()
