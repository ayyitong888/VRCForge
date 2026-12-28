"""Project the Skill content actually delivered in historical native tool messages."""

import json
import re

from agent_handoff_legacy_receipt import projected_object
from agent_tool_result_reader import PAGE_SCHEMA


def project_legacy_guidance_prose(text, locators):
    """Move only contiguous, source-bound delivery metadata out of the handoff."""
    narrative, separator, graph = text.partition("\n\nCurrent handoff graph (data): ")
    fragments = []
    field_sep = r"[ \t]*[,，;；][ \t]*"
    visibility = r"(?:当前记录[ \t]*)?`?bodyVisible=(?:false|true)\b`?"
    read = r"(?:已|(?:继续前|续作开始时)(?:须先|须)?)读取[ \t]*(?:当前安装的[ \t]*)?"
    for source in locators:
        archive_id = source.get("archiveId") if isinstance(source, dict) else None
        if not isinstance(archive_id, str) or not archive_id or archive_id not in narrative:
            continue
        archive = rf"(?:历史[ \t]*)?archive[ \t]+`?{re.escape(archive_id)}(?![\w:-])`?"
        file = re.escape(source.get("file") or "SKILL.md")
        prefix = rf"{read}`{file}`{field_sep}"
        if isinstance(name := source.get("name"), str) and name:
            label = rf"(?:(?:Skill[ \t]*|续作)参考[：:][ \t]*)?(?:{read})?"
            named_file = rf"{label}`{re.escape(name)}`(?:[ \t]*的[ \t]*|{field_sep}(?:文件[ \t]*)?)`{file}`{field_sep}"
            if isinstance(version := source.get("version"), str) and version:
                named_file += rf"(?:版本[ \t]*{re.escape(version)}{field_sep})?"
            prefix = rf"(?:{named_file}|{prefix})"
        fields = rf"(?:(?:{prefix})?{archive}(?:{field_sep}|。[ \t]*){visibility}|{visibility}{field_sep}{archive})"
        page_note = r"(?:[、，,][ \t]*(?:无|没有)可(?:用|引用)页码(?:或[ \t]*`visiblePages`)?)?"
        fragments.append(fields + page_note + rf"[。.]?(?:{read}该文件[；;。])?")

    notes = []

    def move(match):
        notes.append(match.group())
        return ""

    if fragments:
        narrative = re.sub("|".join(fragments), move, narrative)
    return (narrative.rstrip("\r\n") if notes else narrative) + separator + graph, notes


def _skill_identity(value):
    if not isinstance(value, dict):
        return {}
    return {key: value[key] for key in ("name", "file", "version") if isinstance(value.get(key), str) and value[key]}


def guidance_page_sources(prior):
    """Recover the identity of a delivered page from its existing reader reference."""
    sources = {}
    for source in prior:
        page = source.get("page")
        if isinstance(page, dict) and source.get("name") and page.get("resultRef"):
            identity = _skill_identity(source)
            if page.get("coordinates") == "file":
                identity["coordinates"] = "file"
            sources[page["resultRef"]] = identity
    return sources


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
            activation = _skill_identity(obs.get("skillActivationSource"))
            if (not activation and tool not in ("vrcforge_read_installed_skill", "vrcforge_read_tool_result")) or not isinstance(text, str):
                continue
            marker = "retainedResultPage" if tool == "vrcforge_read_tool_result" else "modelInformationPage"
            page = projected_object(text, marker)
            if activation and not obs["skillActivationSource"].get("paged") and text:
                obs["installedSkillRead"] = {**activation, "instructions": text}
            elif (page.get("schema") == PAGE_SCHEMA and page.get("ok")
                  and page.get("sourceTool") and page["sourceTool"] in ("vrcforge_read_installed_skill", activation.get("name"))):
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


def delivered_related_guidance(row, *, slot="relatedContext"):
    """Yield only original file text attached to a host-owned request slot."""
    if row.get("runtimeObservation") is not True:
        return
    from agent_runtime_session_state import NATIVE_RUNTIME_CONTEXT_PREFIX

    content = row.get("content", row.get("text"))
    if not isinstance(content, str) or not content.startswith(NATIVE_RUNTIME_CONTEXT_PREFIX) or f'"{slot}"' not in content:
        return
    try:
        payload = json.loads(content[len(NATIVE_RUNTIME_CONTEXT_PREFIX):])
    except ValueError:
        return
    context = payload.get(slot) if isinstance(payload, dict) else None
    yield from _delivered_files(context, slot)


def _delivered_files(context, slot):
    if not isinstance(context, dict) or not isinstance(context.get("deliveries"), list):
        return
    for delivery in context["deliveries"]:
        source = _skill_identity(delivery)
        if not source.get("name") or not source.get("file"):
            continue
        body = delivery.get("text")
        start, end, total = (delivery.get(key) for key in ("start", "end", "totalChars"))
        if (not isinstance(body, str) or not all(type(n) is int for n in (start, end, total))
                or not 0 <= start < end <= total or len(body) != end - start):
            continue
        yield {**source, "version": source.get("version"), "page": {
            "source": "related_context" if slot == "relatedContext" else "skill_reattachment",
            "coordinates": "file", "textOffset": start, "textEnd": end, "textTotalChars": total,
        }}, body, ""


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
            activation = _skill_identity(obs.pop("skillActivationSource", None))
            if not isinstance(text, str) or (not activation and tool not in ("vrcforge_read_installed_skill", "vrcforge_read_tool_result")):
                continue
            args = requests.get(row.get("tool_call_id"), {})
            identity = {**{key: args[key] for key in ("name", "file") if isinstance(args.get(key), str)},
                        **_skill_identity(obs.pop("installedSkillSource", None)), **activation}
            page = obs.pop("deliveredGuidancePage", None)
            if not page and tool == "vrcforge_read_tool_result" and page_sources:
                candidate = projected_object(text, "retainedResultPage")
                if (candidate.get("schema") == PAGE_SCHEMA and candidate.get("ok") and candidate.get("source") == "owner_model"
                        and candidate.get("jsonPointer") == "/text" and candidate.get("resultRef") in page_sources):
                    page = candidate
            if isinstance(page, dict):
                ref = page.get("resultRef")
                previous = page_sources.get(ref, {})
                file_page = bool(activation) or previous.get("coordinates") == "file"
                if ref and identity:
                    page_sources[ref] = {**identity, **({"coordinates": "file"} if file_page else {})}
                identity = {**_skill_identity(previous), **identity}
                source = {**identity, "page": {k: page[k] for k in (
                    "resultRef", "source", "jsonPointer", "offset", "returnedItems", "totalItems", "textOffset",
                    "textTotalChars", "hasMore", "previewTruncated", "sourceCompleteness") if k in page}}
                body = page.get("items")
                if file_page:
                    source["page"].update(source="skill_activation", coordinates="file")
                if isinstance(page.get("textOffset"), int) and isinstance(page.get("textTotalChars"), int):
                    # Coordinates from the delivered page address the complete, already
                    # sanitized source. Keep the exclusive end without copying its text.
                    following = page.get("nextRequest")
                    args = following.get("arguments") if isinstance(following, dict) else None
                    end = args.get("textOffset") if isinstance(args, dict) else None
                    if isinstance(end, int) or page.get("hasMore") is False:
                        source["page"]["textEnd"] = end if isinstance(end, int) else page["textTotalChars"]
            elif activation or tool == "vrcforge_read_installed_skill":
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
        if page and "textEnd" in page:
            if page.get("coordinates") == "file":
                key = ("file", page["textTotalChars"])
            elif ref and page.get("source") == "owner_model" and page.get("jsonPointer") == "/text":
                key = (ref, page["textTotalChars"])
            else:
                continue
            ranges.setdefault(key, []).append((page["textOffset"], page["textEnd"]))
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
               and ("version" not in need or need["version"] == source.get("version"))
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
                     if "textEnd" in visible and page.get("textTotalChars") == visible.get("textTotalChars")
                     and (page.get("coordinates") == visible.get("coordinates") == "file"
                          or (source.get("version") or page.get("resultRef") == visible.get("resultRef"))
                          and all(page.get(key) == visible.get(key) for key in ("source", "jsonPointer")))]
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


def guidance_continuation(prior, archived, retained_messages, page_sources=None, *, include_live=False, need=None, reattach=None):
    """Describe the available guidance using only receipts in the retained provider projection."""
    page_sources = dict(page_sources) if page_sources else guidance_page_sources((*prior, *archived))
    transaction = [dict(row) for row in retained_messages if row.get("tool_calls") or (
        row.get("role") == "tool" and any(marker in str(row.get("content", "")) for marker in ("vrcforge_read_", "skillActivationSource")))]
    unpack_guidance_observations(transaction, decode_receipts=True)
    visible = {}
    reads = list(take_delivered_guidance({"transaction": transaction}, page_sources))
    for row in retained_messages:
        reads.extend(delivered_related_guidance(row))
        reads.extend(delivered_related_guidance(row, slot="skillReattachment"))
    for source, body, ref in reads:
        if body is not None and source.get("name"):
            visible.setdefault((source["name"], source.get("file"), source.get("version")), []).append((ref, source))
    locators = {}
    for source in (*prior, *archived):
        source = {key: value for key, value in source.items() if key not in ("bodyVisible", "visiblePages")}
        if source.get("name"):
            source.setdefault("file", "SKILL.md")
        source.setdefault("version", None)
        # Repeated reads of the same file or page now point to the newest archive.
        key = (source.get("name") or source["archiveId"], source.get("file"), source.get("version"),
               json.dumps({key: value for key, value in (source.get("page") or {}).items() if key != "resultRef"}, sort_keys=True))
        locators.pop(key, None)
        locators[key] = source
    result = {"archivedGuidanceReads": list(locators.values())}
    if reattach:
        missing = [source for key, source in locators.items()
                   if key[:3] not in visible or not _visible_body(visible[key[:3]])["bodyVisible"]]
        if block := reattach(missing):
            result["skillReattachment"] = block
            for source, _, ref in _delivered_files(block, "skillReattachment"):
                key = (source["name"], source["file"], source["version"])
                visible.setdefault(key, []).append((ref, source))
    for key, source in locators.items():
        source.update(_visible_body(visible.get(key[:3], ())))
    if include_live:
        indexed = {key[:3] for key in locators}
        result["retainedGuidanceReads"] = [
            {"name": name, "file": file, "version": version, **_visible_body(reads)}
            for (name, file, version), reads in visible.items() if (name, file, version) not in indexed
        ]
    if recovery := _needed_recovery(need, locators.values()):
        missing = _missing_archive_offset(transaction, need["archiveId"])
        if missing is not None:
            if missing:
                recovery["reader"]["arguments"]["textOffset"] = missing
            result["guidanceRecovery"] = recovery
    return result
