"""Recount a local Benchmark directory or ZIP without extracting it or calling a service.

python scripts/benchmark_knowledge_adoption.py INPUT [--output REPORT_STEM]
Without --output both formats go to stdout. The input ledgers are only opened for reading.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import zipfile
from bisect import bisect_right
from collections import Counter, defaultdict
from contextlib import nullcontext
from pathlib import Path

if __package__:
    from .benchmark_performance import at, iso, performance, stamp
else:
    from benchmark_performance import at, iso, performance, stamp


def rows(folder, name):
    # A rotated .1 precedes the live ledger. Read each member directly inside the ZIP.
    base = name + ".jsonl"
    parts = {int(p.name[len(base)+1:]): p for p in folder.iterdir()
             if p.name.startswith(base + ".") and p.name[len(base)+1:].isdigit()}
    if (folder / base).is_file():
        parts[0] = folder / base
    for _, part in sorted(parts.items(), reverse=True):
        with part.open("rb") as stream:
            for line in stream:
                if line.strip():
                    yield json.loads(line)


def layout(root):
    for folder in (root / "snapshot" / "runtime", root / "runtime", root, root / "snapshot"):
        if (folder / "provider-requests.jsonl").is_file():
            return folder
    raise ValueError("No provider-requests.jsonl in the root, runtime/ or snapshot/runtime/")


def main_session(meta, runs, provider):
    if meta.get("mainSessionId"):
        return meta["mainSessionId"]
    foreground = {r["sessionId"] for r in runs if r.get("agent") == "desktop-agent" and r.get("sessionId")}
    counts = Counter(r["sessionId"] for r in provider if r.get("runtimePhase") == "native"
                     and r.get("sessionId") and (not foreground or r["sessionId"] in foreground))
    if not counts:
        raise ValueError("No native session in the request ledger")
    return counts.most_common(1)[0][0]


def histories(root, folder, session, questions):
    # Older exports kept pre-compaction native messages in question continuations.
    for q in questions:
        if q.get("event") == "question_created":
            yield from q.get("runtimeTaskSeed", {}).get("_nativeConversation", {}).get("messages", [])
    for parent in (folder, root / "snapshot", root):
        history = parent / "native-history"
        if not history.is_dir():
            continue
        for file in history.iterdir():
            if not file.name.endswith(".json") or file.name.startswith("approval-"):
                continue
            doc = json.loads(file.read_bytes())
            if doc.get("sessionId", session) != session:
                continue
            yield from doc.get("native", {}).get("messages", [])
            for entry in doc.get("sourceEntries", []):
                text = entry.get("text", "")
                if text.startswith("Runtime context snapshot"):
                    yield {"role": "system", "content": text}
                elif text.startswith("Historical tool transaction (data): ") and "installedSkillRead" in text:
                    yield from decode_object(text.partition(": ")[2])
        break


def decode_object(text):
    try:
        return json.JSONDecoder().raw_decode(text.lstrip())[0]
    except ValueError:
        return {}


def advertisements(text):
    marker = "Installed Skill guides (metadata only):"
    if marker in text:
        catalog = decode_object(text.partition(marker)[2])
        return {s["name"] for s in catalog.get("items", []) if s.get("name")}
    return set()


def source(row):
    return row.get("skillName") or row.get("name"), row.get("file") or "SKILL.md"


def read_bodies(text):
    receipt = decode_object(text)
    for obs in receipt.get("observations", [receipt]):
        if tool_name(obs.get("runtimeTool")) != "read_installed_skill":
            continue
        data = obs.get("installedSkillRead") or decode_object(obs.get("observation", "").partition("installedSkillRead=")[2])
        if data.get("name") and (data.get("instructions") or data.get("content")):
            yield source(data)


def wire_id(item):
    # Offline only, same compact Responses item encoding as the historical recount.
    wire = json.dumps(item, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(wire.encode()).hexdigest()


def context_evidence(messages, advertised):
    """Join archived tool and developer items to actual SDK requests, never a pointer or summary."""
    items = defaultdict(set)
    for m in messages:
        text = m.get("content")
        if not isinstance(text, str):
            continue
        if m.get("role") == "tool" and "installedSkillRead" in text and m.get("tool_call_id"):
            item = {"type": "function_call_output", "call_id": m["tool_call_id"], "output": text}
            items[wire_id(item)].update(read_bodies(text))
        if m.get("role") != "system" or not text.startswith("Runtime context snapshot"):
            continue
        ctx = decode_object(text[text.find("{"):])
        advertised.update(advertisements(ctx.get("runtimeContextInformation", "")))
        bodies = set()
        for key in ("skillReattachment", "relatedContext"):
            for d in (ctx.get(key) or {}).get("deliveries", []):
                if d.get("name") and d.get("text"):
                    bodies.add(source(d))
        auto = ctx.get("skillAutoExpansion", {})
        if auto.get("coreGuidance") and auto.get("name"):
            bodies.add((auto["name"], "SKILL.md"))
            if auto.get("matchedSection", {}).get("text"):
                bodies.add((auto["name"], auto["matchedSection"]["file"]))
        pin = ctx.get("taskKnowledgePin", {})
        if pin.get("name") and pin.get("text"):
            bodies.add(source(pin))
        bodies.update(source(d) for d in ctx.get("knowledgeRehydration", {}).get("sources", [])
                      if d.get("kind") == "skill" and d.get("text") and d.get("name"))
        if bodies:
            items[wire_id({"role": "developer", "content": text})].update(bodies)
    return items


def tool_name(value):
    return (value or "").removeprefix("vrcforge_").removeprefix("unity_")


def actions(runs):
    """Keep decisions even if execution was interrupted before a receipt arrived."""
    results = {}
    for row in runs:
        event = row.get("timelineEvent", {})
        if event.get("kind") == "tool_result":
            results[row.get("turnId"), event["payload"].get("toolCallId")] = row
    for request in runs:
        event = request.get("timelineEvent", {})
        if event.get("kind") != "tool_call":
            continue
        p = event["payload"]
        row = results.get((request.get("turnId"), p.get("toolCallId")))
        args = request.get("chatToolInput") or {}
        tool = tool_name(p.get("tool"))
        if tool in ("execute_transaction", "call_batch"):
            for member in args.get("members") or args.get("steps") or []:
                yield tool_name(member.get("tool")), member.get("arguments", {}), request, row
        else:
            yield tool, args, request, row


def multi_visual(q):
    if q.get("event") != "question_created" or q.get("kind") != "visual_checkpoint":
        return False
    observations = list(q.get("reviewFacts", {}).get("observations", []))
    observations.extend(c.get("observation", {}) for c in q.get("reviewedCaptures", []))
    states = {o["stateIndex"] for o in observations if o.get("stateIndex") is not None}
    groups = [g for g in q.get("visualReview", {}).get("groups", []) if g.get("captures")]
    return len(states) > 1 or len(groups) > 1


def decision_points(runs, questions, starts, terminals):
    by_id = {s["localDispatchId"]: i for i, s in enumerate(starts)}
    calls = {(r.get("turnId"), c["id"]): by_id[r["localDispatchId"]] for r in terminals
             if r.get("localDispatchId") in by_id for c in r.get("toolCalls", []) if c.get("id")}
    times = [at(s) for s in starts]
    nodes, milestones, reads = {}, {}, []
    for tool, args, request, row in actions(runs):
        p = request["timelineEvent"]["payload"]
        key = (request.get("turnId"), (p.get("toolCallId") or "").split("/")[0])
        index = calls.get(key, bisect_right(times, at(request)) - 1)
        if tool in ("create_wardrobe", "write_animation_curve"):
            nodes.setdefault(tool, index)
        if not row:
            continue
        result = row["timelineEvent"]["payload"]
        if result.get("status") == "loaded" and args.get("activate") is True:
            reads.append((at(row), "activate_skill", (p["tool"], "SKILL.md")))
        if result.get("status") not in ("ok", "done", "completed"):
            continue
        if tool == "add_wardrobe_outfit":
            milestones.setdefault("firstWardrobeRegistration", at(row))
        entering = tool in ("gesture_manager_enter_play_mode", "enter_play_mode") or (
            tool == "set_play_mode" and args.get("isPlaying") is True)
        if entering and "isPlayMode=false" not in (result.get("summary") or ""):
            milestones.setdefault("firstPlay", at(row))
        if tool in ("read_installed_skill", "activate_skill") and args.get("name"):
            reads.append((at(row), tool, source(args)))
    card = next((q for q in questions if multi_visual(q)), None)
    if card:
        milestones["firstMultiOutfitReview"] = at(card)
        nodes["firstMultiVisual"] = bisect_right(times, at(card)) - 1
    return nodes, milestones, reads


def audit_events(audit):
    hits = Counter()
    events = []
    expanded = restored = 0
    for row in audit:
        kind = row.get("event")
        if kind == "agent_guidance_review":
            hits.update(u.get("track") or "legacy_unspecified" for u in row.get("uses", []))
        elif kind == "task_domain_pin_added":
            hits["task_domain"] += 1
            if source(row)[0]:
                events.append((at(row), source(row)))
        elif kind == "skill_auto_expanded":
            expanded += 1
            name, file = source(row)
            if name:
                events.append((at(row), (name, "SKILL.md")))
                if file != "SKILL.md":
                    events.append((at(row), (name, file)))
        elif kind == "knowledge_rehydrated":
            for d in row.get("sources", []):
                restored += 1
                if d.get("kind") == "skill" and source(d)[0]:
                    events.append((at(row), source(d)))
    return events, expanded, restored, dict(hits)


def knowledge_windows(starts, boundaries, events, items, target):
    """Count a body only after delivery. A compaction invalidates inferred session history."""
    visible, windows, after, confirmed = set(), [], [], []
    ordered = sorted(events, key=lambda event: event[0])
    cursor = boundary = 0
    for i, request in enumerate(starts):
        now = at(request)
        while boundary < len(boundaries) and boundaries[boundary] <= now:
            visible.clear()
            boundary += 1
            after.append(i)
        while cursor < len(ordered) and ordered[cursor][0] <= now:
            t, key = ordered[cursor]
            if not boundary or t >= boundaries[boundary - 1]:
                visible.add(key)
            cursor += 1
        wire = set()
        for item in request.get("payloadMetrics", {}).get("items", []):
            wire.update(items.get(item.get("sha256"), ()))
        bodies = visible | wire
        if target:
            bodies = {key for key in bodies if key[0] == target}
        windows.append(bodies)
        confirmed.append(wire & bodies)
    return windows, after, confirmed


def adoption(meta, provider, runs, audit, questions, messages):
    advertised = set()
    for r in runs:
        observe = r.get("chatTurnFields", {}).get("observe", {})
        info = observe.get("modelContextInformation", {}).get("payload", {})
        advertised.update(advertisements(info.get("text", "")))
    items = context_evidence(messages, advertised)
    starts = sorted((r for r in provider if r.get("runtimePhase") == "native" and r.get("requestPhase") == "start"), key=at)
    terminal = [r for r in provider if r.get("requestPhase") == "terminal"]
    boundaries = sorted(at(r) for r in terminal if r.get("runtimePhase") == "compaction" and r.get("status") == "completed")
    nodes, milestones, reads = decision_points(runs, questions, starts, terminal)
    events, expanded, restored, hits = audit_events(audit)
    explicit = Counter()
    for t, tool, key in reads:
        events.append((t, key))
        if tool == "read_installed_skill":
            explicit[key[1]] += 1
    target = meta.get("skill")
    windows, after, confirmed = knowledge_windows(starts, boundaries, events, items, target)
    eligible = retained = 0
    for i in after:
        if i:
            eligible += len(windows[i - 1])
            retained += len(windows[i - 1] & windows[i])

    def probe(i):
        if i is None or i < 0:
            return None
        return {"at": iso(at(starts[i])), "dispatchId": starts[i]["localDispatchId"],
                "covered": bool(windows[i]), "sources": [
                    {"name": name, "file": file, "evidence": "request_item" if (name, file) in confirmed[i] else "delivery"}
                    for name, file in sorted(windows[i])]}

    probes = {key: probe(nodes.get(key)) for key in ("create_wardrobe", "write_animation_curve", "firstMultiVisual")}
    probes["firstAfterCompaction"] = [probe(i) for i in after]
    indices = [i for i in [*nodes.values(), *after] if i >= 0]
    covered = sum(bool(windows[i]) for i in indices)
    deep = any(is_reference(file) for i in indices for _, file in windows[i])
    enabled = meta.get("skills", bool(advertised or target or expanded or reads or any(windows)))
    if not enabled:
        tier = "Skill_OFF"
    elif not any(windows) and not any(not target or key[0] == target for _, _, key in reads):
        tier = "Skill_ON_Unadopted"
    elif deep and covered == len(indices):
        tier = "Skill_ON_Adopted"
    else:
        tier = "Skill_ON_Partial"
    return {
        "tier": tier, "targetSkill": target,
        "advertisedSkills": sorted(advertised), "autoExpandedEvents": expanded, "wallHitByTrack": hits,
        "explicitReads": {"SKILL.md": explicit["SKILL.md"],
                          "references/*.md": sum(n for file, n in explicit.items() if is_reference(file)),
                          "byFile": dict(explicit)},
        "activations": sum(tool == "activate_skill" for _, tool, _ in reads),
        "compactionSurvivalRate": retained / eligible if eligible else None,
        "retainedSources": retained, "preCompactionSources": eligible, "rehydratedCount": restored,
        "probes": probes, "coveredWindows": covered, "observedWindows": len(indices),
    }, milestones


def is_reference(file):
    return file.startswith("references/") and file.endswith(".md")


def evaluate(path, session_id=None):
    path = Path(path)
    with (nullcontext(path) if path.is_dir() else zipfile.ZipFile(path)) as handle:
        root = handle if path.is_dir() else zipfile.Path(handle)
        folder = layout(root)
        manifest = next((json.loads(f.read_bytes()) for f in (root / "manifest.json", root / "snapshot" / "manifest.json")
                         if f.is_file()), {})
        meta = manifest.get("metadata", manifest)
        provider, runs, audit, questions, progress = (list(rows(folder, name)) for name in
            ("provider-requests", "runtime-runs", "approvals", "agent-questions", "agent-progress"))
        session = session_id or main_session(meta, runs, provider)
        if meta.get("mainSessionId", session) != session:
            meta = {}
        start = meta.get("startedAt")
        perf = performance(provider, runs, audit, questions, session, started_at=start, progress=progress)
        p, r, a, q = ([x for x in seq if (x.get("sessionId") or x.get("runtimeSessionId")) == session]
                      for seq in (provider, runs, audit, questions))
        r.sort(key=at)
        q.sort(key=at)
        knowledge, milestones = adoption(meta, p, r, a, q, histories(root, folder, session, q))
        origin = stamp(perf["timing"]["startedAt"])
        perf["milestones"] = {name: {"at": iso(milestones[name]), "elapsedSeconds": round(milestones[name] - origin, 3)}
                              if name in milestones else None for name in
                              ("firstWardrobeRegistration", "firstPlay", "firstMultiOutfitReview")}
        return {"sessionId": session, "performance": perf, "knowledge": knowledge}


def markdown(report):
    perf, k = report["performance"], report["knowledge"]
    lines = ["# Benchmark · " + k["tier"], "", report["sessionId"], ""]

    def display(value):
        if value is None:
            return "—"
        if isinstance(value, dict):
            return "，".join(f"{key} {display(v)}" for key, v in value.items()) or "无"
        if isinstance(value, list):
            return "、".join(display(item) for item in value) or "无"
        return str(value).replace("|", r"\|").replace("\n", " ")

    def table(title, data):
        lines.extend(["## " + title, "", "| 指标 | 结果 |", "|---|---|"])
        lines.extend(f"| {label} | {display(value)} |" for label, value in data.items())
        lines.append("")

    table("系统耗时", perf["timing"])
    table("首次成功登记、进 Play 与多套送审", perf["milestones"])
    table("主会话模型与压缩", perf["model"])
    table("四维终态", perf["endState"])
    table("知识曝光、读取与留存", {key: val for key, val in k.items() if key not in ("probes", "tier")})
    lines += ["## 决策窗口", "", "| 节点 | 请求开始（UTC） | 有效来源 |", "|---|---|---|"]
    probes = k["probes"]
    checks = [("衣柜创建", probes["create_wardrobe"]), ("曲线写入", probes["write_animation_curve"]),
              ("首次多套视觉卡", probes["firstMultiVisual"])]
    checks.extend((f"压缩 {n} 后首轮", p) for n, p in enumerate(probes["firstAfterCompaction"], 1))
    for label, probe in checks:
        if probe is None:
            lines.append(f"| {label} | — | 未观察到该节点 |")
            continue
        sources = [f"{s['name']}/{s['file']} ({s['evidence']})" for s in probe["sources"]]
        lines.append(f"| {label} | {probe['at']} | {display(sources)} |")
    lines += [
        "", "## 统计口径", "",
        "- 墙钟扣除阻塞人工等待得到净耗时。系统活跃耗时只计运行区间并集内的非等待时间。里程碑按距开场的墙钟秒数报告。",
        "- 主模型首字与解码速度只使用有实测首字的请求。破折号表示无观测或无分母。",
        "- request_item 表示在请求中匹配到归档正文，delivery 表示本次压缩周期内已读或已送达。目录和压缩指针均不计正文。",
        "- 留存率按压缩前末次请求的知识来源，统计压缩后首次请求仍可用的比例。复水量按各类来源条数计。",
        "- 分档独立于任务成败。未启用为 OFF，启用但无正文证据为 Unadopted，所有已观察节点都覆盖且有参考章节为 Adopted，其余为 Partial。",
        "- 知识指标仅计主会话。窗口覆盖衡量决策时可用的知识，无法证明模型遵循了具体建议。旧纠偏记录缺少分轨标识时单列。",
    ]
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("--session-id", help="Select one main session in a shared ledger")
    parser.add_argument("-o", "--output", type=Path, help="Write STEM.json and STEM.md outside the input")
    args = parser.parse_args()
    result = evaluate(args.input, args.session_id)
    data = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    document = markdown(result)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        for suffix, content in ((".json", data), (".md", document)):
            dest = Path(str(args.output) + suffix)
            dest.write_text(content, encoding="utf-8")
            print(dest)
    else:
        print(data, document, sep="\n")


if __name__ == "__main__":
    main()
