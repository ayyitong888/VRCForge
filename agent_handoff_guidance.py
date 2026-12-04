"""Project the Skill content actually delivered in historical native tool messages."""

import json

from agent_handoff_legacy_receipt import projected_object
from agent_tool_result_reader import PAGE_SCHEMA


def unpack_guidance_observations(transaction):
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
            elif tool == "vrcforge_read_installed_skill":
                read = obs.get("installedSkillRead")
                if not isinstance(read, dict):
                    continue
                body = read.get("instructions", read.get("content"))
                if not isinstance(body, str):
                    continue
                source = {**identity, **{k: read[k] for k in ("name", "file", "version") if k in read}}
                ref = ""
            else:
                continue
            # The recovery archive predates this prompt projection and retains the original.
            obs.pop("installedSkillRead", None)
            obs["observation"] = ""
            yield source, body, ref
