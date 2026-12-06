"""Project the Skill content actually delivered in historical native tool messages."""

import json
import re

from agent_handoff_legacy_receipt import projected_object
from agent_tool_result_reader import PAGE_SCHEMA


def without_legacy_guidance_prose(text, locators):
    """Remove only identifiable delivery fragments from a legacy handoff."""
    for source in locators:
        if not isinstance(source, dict) or not isinstance(source.get("archiveId"), str):
            continue
        archive = rf"archive[ \t]+`?{re.escape(source['archiveId'])}`?"
        visibility = r"`?bodyVisible=(?:false|true)`?"
        separator = r"[ \t]*[,，;；][ \t]*"
        file = source.get("file") or "SKILL.md"
        old_request = rf"继续前须先读取 `{re.escape(file)}`{separator}"
        fragment = rf"(?:(?:{old_request})?{archive}{separator}{visibility}|{visibility}{separator}{archive})"
        text = re.sub(fragment + r"[。.]?", "", text)
    return text.rstrip()


def _skill_identity(value):
    if not isinstance(value, dict):
        return {}
    return {key: value[key] for key in ("name", "file", "version") if isinstance(value.get(key), str) and value[key]}


def guidance_page_sources(prior):
    """Recover the identity of a delivered page from its existing reader reference."""
    return {source["page"]["resultRef"]: _skill_identity(source) for source in prior
            if isinstance(source.get("page"), dict) and source["page"].get("resultRef") and source.get("name")}


def unpack_guidance_observations(transaction, *, decode_receipts=False):
    """Decode the owner projection before sanitizing its text, including escaped line breaks."""
    changed = False
    for row in transaction:
        if not isinstance(row, dict) or row.get("role") != "tool" or not isinstance(row.get("content"), str):
            continue
        try:
            receipt = json.loads(row["content"])
        except ValueError:
            continue
        if not isinstance(receipt, dict) or not isinstance(receipt.get("observations"), list):
            continue
        if decode_receipts:
            row["content"] = receipt
        for obs in receipt["observations"]:
            if not isinstance(obs, dict):
                continue
            tool, text = obs.get("runtimeTool"), obs.get("observation")
            if tool not in ("vrcforge_read_installed_skill", "vrcforge_read_tool_result") or not isinstance(text, str):
                continue
            marker = "modelInformationPage" if tool == "vrcforge_read_installed_skill" else "retainedResultPage"
            page = projected_object(text, marker)
            if page.get("schema") == PAGE_SCHEMA and page.get("ok") and page.get("sourceTool") == "vrcforge_read_installed_skill":
                obs["deliveredGuidancePage"] = page
            elif tool == "vrcforge_read_installed_skill" and (
                read := obs.get("installedSkillRead") or projected_object(text, "installedSkillRead")
            ):
                obs["installedSkillRead"] = read
            else:
                continue
            obs["observation"] = ""
            changed = True
            row["content"] = receipt
    return changed


def take_delivered_guidance(entry, page_sources):
    """Move instruction bodies out of generic log excerpts into separately budgeted compact inputs."""
    requests = {}
    for row in entry.get("transaction", ()):
        for call in row["tool_calls"] if isinstance(row.get("tool_calls"), list) else ():
            function = call.get("function") if isinstance(call, dict) else None
            if not isinstance(function, dict) or not isinstance(call.get("id"), str):
                continue
            args = function.get("arguments")
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    continue
            if isinstance(args, dict) and function.get("name") == "call_tool":
                args = args.get("arguments")
            if isinstance(args, dict):
                requests[call.get("id")] = args
        result = row.get("content")
        if row.get("role") != "tool" or not isinstance(result, dict) or not isinstance(result.get("observations"), list):
            continue
        for obs in result["observations"]:
            if not isinstance(obs, dict):
                continue
            tool = obs.get("runtimeTool")
            text = obs.get("observation") or ""
            if not isinstance(text, str) or tool not in ("vrcforge_read_installed_skill", "vrcforge_read_tool_result"):
                continue
            args = requests.get(row.get("tool_call_id"), {})
            identity = {**{key: args[key] for key in ("name", "file") if isinstance(args.get(key), str)},
                        **_skill_identity(obs.pop("installedSkillSource", None))}
            page = obs.pop("deliveredGuidancePage", None)
            if isinstance(page, dict):
                ref = page.get("resultRef")
                if ref and identity:
                    page_sources[ref] = identity
                identity = {**page_sources.get(ref, {}), **identity}
                source = {**identity, "page": {k: page[k] for k in (
                    "resultRef", "source", "jsonPointer", "offset", "returnedItems", "totalItems", "textOffset",
                    "textTotalChars", "hasMore", "previewTruncated", "sourceCompleteness") if k in page}}
                body = page.get("items")
                if isinstance(page.get("textOffset"), int) and isinstance(page.get("textTotalChars"), int):
                    # Coordinates from the delivered page address the complete, already
                    # sanitized source. Keep the exclusive end without copying its text.
                    following = page.get("nextRequest")
                    args = following.get("arguments") if isinstance(following, dict) else None
                    end = args.get("textOffset") if isinstance(args, dict) else None
                    if isinstance(end, int) or page.get("hasMore") is False:
                        source["page"]["textEnd"] = end if isinstance(end, int) else page["textTotalChars"]
            elif tool == "vrcforge_read_installed_skill":
                read = obs.get("installedSkillRead")
                if not isinstance(read, dict):
                    continue
                body = read.get("instructions", read.get("content"))
                if not isinstance(body, str):
                    continue
                source = {**identity, **_skill_identity(read)}
                ref = ""
            else:
                continue
            # The recovery archive predates this prompt projection and retains the original.
            obs.pop("installedSkillRead", None)
            obs["observation"] = ""
            if source.get("name"):
                source.setdefault("file", "SKILL.md")
            source.setdefault("version", None)
            yield source, body, ref


def _first_missing(spans, start, end):
    """Return the first uncovered offset in the half-open interval."""
    for left, right in sorted(spans):
        if left > start:
            break
        start = max(start, right)
    return start if start < end else None


def _visible_body(reads):
    pages = [read["page"] for _, read in reads if read.get("page")]
    complete = any(not read.get("page") for _, read in reads)
    ranges = {}
    for ref, read in reads:
        page = read.get("page")
        if (ref and page and page.get("source") == "owner_model" and page.get("jsonPointer") == "/text"
                and "textEnd" in page):
            ranges.setdefault((ref, page["textTotalChars"]), []).append((page["textOffset"], page["textEnd"]))
    complete |= any(_first_missing(spans, 0, total) is None for (_, total), spans in ranges.items())
    return {"bodyVisible": complete, **({"visiblePages": pages} if pages and not complete else {})}


def _needed_recovery(need, sources):
    if not isinstance(need, dict) or not all(
        isinstance(need.get(key), str) and need[key].strip() and len(need[key]) <= 500
        for key in ("archiveId", "name", "file", "detail", "neededFor")
    ):
        return None
    matches = [source for source in sources
               if all(source.get(key) == need[key] for key in ("archiveId", "name", "file"))
               and (source.get("page") or {}).get("textOffset") == need.get("textOffset")]
    if len(matches) != 1:
        return None
    source, = matches
    if source["bodyVisible"]:
        return None
    page = source.get("page")
    visible_pages = source.get("visiblePages", ())
    if page:
        if page in visible_pages:
            return None
        if "textEnd" in page:
            spans = [(visible["textOffset"], visible["textEnd"]) for visible in visible_pages
                     if "textEnd" in visible and (source.get("version") or page.get("resultRef") == visible.get("resultRef"))
                     and all(page.get(key) == visible.get(key) for key in ("source", "jsonPointer", "textTotalChars"))]
            if _first_missing(spans, page["textOffset"], page["textEnd"]) is None:
                return None
    return {
        "detail": need["detail"].strip(),
        "neededFor": need["neededFor"].strip(),
        "source": {key: source[key] for key in ("archiveId", "name", "file", "version", "page") if key in source},
        "reader": {"tool": "vrcforge_read_tool_result", "arguments": {"archiveId": source["archiveId"]}},
    }


def _missing_archive_offset(transaction, archive_id):
    # Archive offsets address the serialized transaction, not the Skill's /text.
    spans = []
    total = None
    for row in transaction:
        receipt = row.get("content")
        if row.get("role") != "tool" or not isinstance(receipt, dict):
            continue
        for obs in receipt.get("observations", ()):
            if (not isinstance(obs, dict) or obs.get("runtimeTool") != "vrcforge_read_tool_result"
                    or not isinstance(text := obs.get("observation"), str)):
                continue
            page = projected_object(text, "retainedResultPage")
            if (page.get("schema") == PAGE_SCHEMA and page.get("ok") is True and page.get("archiveId") == archive_id
                    and isinstance(page.get("text"), str) and isinstance(page.get("textOffset"), int)
                    and isinstance(page.get("textTotalChars"), int)):
                start = page["textOffset"]
                spans.append((start, start + len(page["text"])))
                total = page["textTotalChars"]
    return _first_missing(spans, 0, total) if total is not None else 0


def guidance_continuation(prior, archived, retained_messages, page_sources, *, include_live=False, need=None):
    """Describe the available guidance using only receipts in the retained provider projection."""
    page_sources = {**guidance_page_sources(prior), **page_sources}
    transaction = [dict(row) for row in retained_messages if row.get("tool_calls") or (
        row.get("role") == "tool" and "vrcforge_read_" in str(row.get("content", "")))]
    unpack_guidance_observations(transaction, decode_receipts=True)
    visible = {}
    for source, body, ref in take_delivered_guidance({"transaction": transaction}, page_sources):
        if body is not None and source.get("name"):
            visible.setdefault((source["name"], source.get("file")), []).append((ref, source))
    locators = {}
    for source in (*prior, *archived):
        source = {key: value for key, value in source.items() if key not in ("bodyVisible", "visiblePages")}
        if source.get("name"):
            source.setdefault("file", "SKILL.md")
        source.setdefault("version", None)
        # Repeated reads of the same file or page now point to the newest archive.
        key = (source.get("name") or source["archiveId"], source.get("file"), source.get("version"),
               json.dumps({key: value for key, value in (source.get("page") or {}).items() if key != "resultRef"}, sort_keys=True))
        locators[key] = source
    for source in locators.values():
        matching = visible.get((source.get("name"), source.get("file")), ())
        reads = [(ref, read) for ref, read in matching
                 if not source.get("version") or source["version"] == read.get("version")]
        source.update(_visible_body(reads))
    result = {"archivedGuidanceReads": list(locators.values())}
    if include_live:
        versions = {}
        for (name, file), reads in visible.items():
            for ref, read in reads:
                versions.setdefault((name, file, read["version"]), []).append((ref, read))
        indexed = {key[:3] for key in locators}
        result["retainedGuidanceReads"] = [
            {"name": name, "file": file, "version": version, **_visible_body(reads)}
            for (name, file, version), reads in versions.items() if (name, file, version) not in indexed
        ]
    if recovery := _needed_recovery(need, locators.values()):
        missing = _missing_archive_offset(transaction, need["archiveId"])
        if missing is not None:
            if missing:
                recovery["reader"]["arguments"]["textOffset"] = missing
            result["guidanceRecovery"] = recovery
    return result
