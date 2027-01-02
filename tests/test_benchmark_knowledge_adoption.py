"""Small ledger replays for the standalone Benchmark reader."""
import hashlib
import json
from zipfile import ZipFile

from scripts.benchmark_knowledge_adoption import adoption, evaluate, markdown


def start(t):
    return {"createdAt": t, "requestPhase": "start", "localDispatchId": str(t), "runtimePhase": "native",
            "turnId": "turn", "sessionId": "main"}


def call(t, tool, status="ok", **args):
    row = {"sessionId": "main", "turnId": "turn", "event": "runtime_turn_timeline_event"}
    p = {"tool": "vrcforge_" + tool, "toolCallId": str(t)}
    return [
        {**row, "createdAt": t, "chatToolInput": args, "timelineEvent": {"kind": "tool_call", "payload": p}},
        {**row, "createdAt": t + .1, "timelineEvent": {"kind": "tool_result", "payload": dict(p, status=status)}},
    ]


COMPACT = {"runtimePhase": "compaction", "requestPhase": "terminal", "status": "completed", "createdAt": 5}


def test_reads_and_actual_card_are_measured_at_decision_time():
    provider = [start(1), start(3), COMPACT, start(6), start(8)]
    runs = [
        *call(1.2, "read_installed_skill", "failed", name="guide", file="references/missing.md"),
        *call(2, "read_installed_skill", name="guide"),
        *call(4, "execute_transaction", "done", members=[{"tool": "unity_add_wardrobe_outfit"}]),
        *call(6.2, "read_installed_skill", name="guide", file="references/process.md"),
        *call(6.5, "create_wardrobe"),
        *call(8.1, "execute_transaction", "done", members=[{"tool": "vrcforge_write_animation_curve"}]),
    ]
    card = dict(event="question_created", kind="visual_checkpoint")
    cards = [dict(card, createdAt=t, reviewFacts={"observations": [{"stateIndex": 0}, {"stateIndex": state}]})
             for t, state in ((4, 0), (9, 1))]
    k, times = adoption({"skills": True}, provider, runs, [], cards, [])
    assert k["tier"] == "Skill_ON_Partial"
    assert k["explicitReads"]["SKILL.md"] == k["explicitReads"]["references/*.md"] == 1
    assert k["compactionSurvivalRate"] == 0
    assert not k["probes"]["create_wardrobe"]["covered"]  # Read finished after this request started.
    assert k["probes"]["write_animation_curve"]["covered"]
    assert times == {"firstWardrobeRegistration": 4.1, "firstMultiOutfitReview": 9}


def test_only_skill_sources_survive_and_only_the_target_counts():
    provider = [start(1), start(3), COMPACT, start(6)]
    runs = call(4, "create_wardrobe")
    audit = [
        dict(event="agent_guidance_review", uses=[{"track": "ephemeral_fault"}]),
        dict(event="skill_auto_expanded", timestamp=2, skillName="guide"),
        dict(event="task_domain_pin_added", timestamp=2.1, name="guide", file="references/r.md"),
        dict(event="knowledge_rehydrated", timestamp=5.5, sources=[
            {"kind": "archive"}, {"kind": "skill", "name": "guide", "file": "references/r.md"}]),
    ]
    k, _ = adoption({"skills": True, "skill": "guide"}, provider, runs, audit, [], [])
    assert k["tier"] == "Skill_ON_Adopted"
    assert k["autoExpandedEvents"] == 1 and k["rehydratedCount"] == 2
    assert k["wallHitByTrack"] == {"task_domain": 1, "ephemeral_fault": 1}
    assert k["compactionSurvivalRate"] == .5
    assert k["probes"]["firstAfterCompaction"][0]["sources"] == [
        {"name": "guide", "file": "references/r.md", "evidence": "delivery"}]
    other, _ = adoption({"skill": "unrelated"}, provider, runs, audit, [], [])
    assert other["tier"] == "Skill_ON_Unadopted"


def test_only_reattached_bodies_in_the_first_request_survive():
    context = {"skillReattachment": {"deliveries": [{"name": "guide", "text": "instructions"}]}}
    text = "Runtime context snapshot (data): " + json.dumps(context)
    wire = json.dumps({"role": "developer", "content": text}, separators=(",", ":"))
    body = {"sha256": hashlib.sha256(wire.encode()).hexdigest()}
    messages = [{"role": "system", "content": text}]
    runs = call(2, "read_installed_skill", name="guide")
    for first, expected in ((True, 1), (False, 0)):
        provider = [start(1), start(3), COMPACT, start(6), start(8)]
        provider[3 if first else 4]["payloadMetrics"] = {"items": [body]}
        k, _ = adoption({}, provider, runs, [], [], messages)
        assert k["compactionSurvivalRate"] == expected


def test_directory_and_snapshot_zip_recount_without_extracting(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    archive = tmp_path / "run.zip"
    ending = dict(start(3), requestPhase="terminal", localDispatchId="1", status="completed", latencyMs=2000)
    skill = {"role": "system", "content": "Runtime context snapshot (data): " + json.dumps({
        "runtimeContextInformation": 'Installed Skill guides (metadata only):\n{"items":[{"name":"demo"}]}',
        "knowledgeSources": [{"name": "demo", "file": "SKILL.md", "bodyVisible": False}],
    })}
    history = {"sessionId": "main", "native": {"messages": [skill]}}
    files = {
        "provider-requests.jsonl": "\n".join(json.dumps(x) for x in (start(1), ending)),
        "runtime-runs.jsonl": "\n".join(json.dumps(dict(event="runtime_turn_" + event, createdAt=t,
                   agent="desktop-agent", sessionId="main", turnId="turn", status="completed"))
                   for t, event in [(1, "started"), (4, "completed")]),
        "approvals.jsonl.1": json.dumps(dict(event="agent_guidance_review", sessionId="main", uses=[{}])),
        "agent-questions.jsonl": "", "native-history/snapshot.json": json.dumps(history),
    }
    with ZipFile(archive, "w") as z:
        for name, body in files.items():
            (root / name).parent.mkdir(exist_ok=True)
            (root / name).write_text(body, encoding="utf-8")
            z.writestr(("snapshot/" if name.startswith("native-history") else "snapshot/runtime/") + name, body)
    result = evaluate(root)
    assert evaluate(archive) == result
    assert result["knowledge"]["wallHitByTrack"] == {"legacy_unspecified": 1}
    assert result["knowledge"]["tier"] == "Skill_ON_Unadopted"
    assert "demo" in markdown(result)
    assert set(tmp_path.iterdir()) == {root, archive}
    (root / "manifest.json").write_text('{"skills":false}', encoding="utf-8")
    assert evaluate(root)["knowledge"]["tier"] == "Skill_OFF"
