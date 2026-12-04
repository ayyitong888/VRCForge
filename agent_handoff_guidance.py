"""Project the Skill content actually delivered in historical native tool messages."""

import json

from agent_handoff_legacy_receipt import projected_object
from agent_tool_result_reader import PAGE_SCHEMA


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
            elif tool == "vrcforge_read_installed_skill" and (read := projected_object(text, "installedSkillRead")):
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
            identity = {k: args[k] for k in ("name", "file") if isinstance(args.get(k), str)}
            page = obs.pop("deliveredGuidancePage", None)
            if isinstance(page, dict):
                ref = page.get("resultRef")
                if ref and identity:
                    page_sources[ref] = identity
                identity = {**page_sources.get(ref, {}), **identity}
                source = {**identity, "page": {k: page[k] for k in (
                    "source", "jsonPointer", "offset", "returnedItems", "totalItems", "textOffset",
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
                source = {**identity, **{k: read[k] for k in ("name", "file", "version") if isinstance(read.get(k), str)}}
                ref = ""
            else:
                continue
            # The recovery archive predates this prompt projection and retains the original.
            obs.pop("installedSkillRead", None)
            obs["observation"] = ""
            yield source, body, ref


def guidance_continuation(prior, archived, retained_messages, page_sources):
    """Describe the available guidance using only receipts in the retained provider projection."""
    transaction = [dict(row) for row in retained_messages if row.get("tool_calls") or (
        row.get("role") == "tool" and "vrcforge_read_" in str(row.get("content", "")))]
    unpack_guidance_observations(transaction, decode_receipts=True)
    visible = {}
    for source, body, ref in take_delivered_guidance({"transaction": transaction}, page_sources):
        if body and source.get("name"):
            visible.setdefault((source["name"], source.get("file")), []).append((ref, source))
    locators = {}
    for source in (*prior, *archived):
        source = {key: value for key, value in source.items() if key not in ("bodyVisible", "visiblePages")}
        # Repeated reads of the same file or page now point to the newest archive.
        key = (source.get("name") or source["archiveId"], source.get("file"), source.get("version"),
               json.dumps(source.get("page"), sort_keys=True))
        locators[key] = source
    missing = False
    for source in locators.values():
        matching = visible.get((source.get("name"), source.get("file")), ())
        reads = [(ref, read.get("page")) for ref, read in matching
                 if not source.get("version") or source["version"] == read.get("version")]
        pages = [page for _, page in reads if page]
        complete = any(page is None for _, page in reads)
        ranges = {}
        for ref, page in reads:
            if (ref and page and page.get("source") == "owner_model" and page.get("jsonPointer") == "/text"
                    and "textEnd" in page):
                ranges.setdefault((ref, page["textTotalChars"]), []).append((page["textOffset"], page["textEnd"]))
        for (_, total), spans in ranges.items():
            end = 0
            for start, following in sorted(spans):
                if start > end:
                    break
                end = max(end, following)
            if end == total:
                complete = True
        source["bodyVisible"] = complete
        if pages and not complete:
            source["visiblePages"] = pages
        missing |= not complete
    result = {"archivedGuidanceReads": list(locators.values())}
    if missing:
        result["guidanceReadStatus"] = (
            "For a specific question and symptoms, use the Skill body or pages already visible. "
            "Start with read_installed_skill for any relevant missing section or page; use "
            "read_tool_result with archiveId for the exact earlier transaction."
        )
    return result
