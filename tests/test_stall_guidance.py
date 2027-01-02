"""Replay real planner requests and inspect the transient reference tail."""

import asyncio
import json
import threading
from functools import partial
from unittest.mock import Mock

import pytest

from agent_general_no_progress import ToolLoopProgress
from agent_runtime_session_state import NATIVE_RUNTIME_CONTEXT_PREFIX
from backend.application import reflection
from backend.context.avatar_reference import read_avatar_reference
from backend.context.instructions import transient_guidance
from backend.context.knowledge import KnowledgeContext
from tests.test_agent_observation_cycles import _gateway_case, _run
from tests.test_native_runtime_gateway import call, finish, run, setup_gateway
from tests.test_native_runtime_state_prefix import wire


def delivered(request):
    lines = request.splitlines() if isinstance(request, str) else (
        row["content"] for row in request["messages"] if row["role"] == "system"
    )
    hints = [json.loads(line[len(NATIVE_RUNTIME_CONTEXT_PREFIX):])["stallGuidance"] for line in lines
             if line.startswith(NATIVE_RUNTIME_CONTEXT_PREFIX) and '"stallGuidance"' in line]
    assert len(hints) <= 1
    return hints[0] if hints else None


@pytest.mark.parametrize("native", [True, False])
def test_unchanged_evidence_escalates_once_per_request_then_leaves_no_history(tmp_path, native):
    paths = ("same.txt",) * 5 + ("new.txt",)
    gateway, model, calls = _gateway_case(tmp_path, native=native, paths=paths, changing_results=False)
    try:
        result = _run(gateway, tmp_path)
    finally:
        gateway.continuations.shutdown_runtime_continuations(0)
    assert calls == list(paths) and result["plan"]["nextStep"] == "done"
    hints = [delivered(request) for request in model.requests]
    assert [hint and hint["level"] for hint in hints] == [None, None, "L1", "L2", "L3", "L4", None]
    for request, hint in zip(model.requests, hints):
        if hint:
            assert 1 <= len(hint["items"]) <= 3
            assert len(json.dumps({"stallGuidance": hint}, ensure_ascii=False).encode()) <= 1500
        if native:
            assert "stallGuidance" not in str(request["messages"][:-1])
    assert "stallGuidance" not in str(model.requests[-1])


@pytest.mark.parametrize("native", [True, False])
def test_changing_result_never_injects_or_looks_up_references(tmp_path, native):
    paths = ("FX 体型 眨眼 Shape Changer.txt",) * 5
    gateway, model, calls = _gateway_case(tmp_path, native=native, paths=paths, changing_results=True)
    source = Mock(side_effect=AssertionError("healthy turns never fetch Skill references"))
    gateway.turns.project_knowledge = lambda _project: KnowledgeContext(source)
    try:
        _run(gateway, tmp_path)
    finally:
        gateway.continuations.shutdown_runtime_continuations(0)
    assert calls == list(paths)
    source.assert_not_called()
    assert all("stallGuidance" not in str(request) for request in model.requests)


@pytest.mark.parametrize("wait", [
    {"status": "polling"}, {"result": {"status": "pending"}}, {"result": {"polling": True}},
    {"result": {"result": {"status": "polling"}}}, {"polling": True},
])
def test_wait_receipts_never_reach_the_repeat_guard(wait):
    guard = ToolLoopProgress()
    terminal = {"tool": "read", "arguments": {"path": "FX"}, "result": {"status": "done"}}
    guard.record(**terminal)
    for _ in range(8):
        assert not guard.record(tool="read", arguments={"path": "FX"}, **wait)
    guard.record(**terminal)
    assert guard.signal == "settled"


def test_static_outfit_case_is_available_from_the_public_directory():
    topics = {item["id"] for item in read_avatar_reference("index")["topics"]}
    assert "static_outfit_animation" in topics
    case = read_avatar_reference("static_outfit_animation")["text"]
    assert "1.000" in case and "Add Property" in case
    assert "片长" in case and "录制" in case and "不自动删键" in case


@pytest.mark.parametrize(("query", "reference"), [
    ("衣物体型变形帧不匹配", "body_shapes"),
    ("换短袖却缺了一截手臂", "body_coverage"),
    ("Modular Avatar Shape Changer", "shape_changer"),
    ("AAO Remove Mesh By Box", "mesh_removal"),
    ("FX Write Defaults matchAvatarWriteDefaults", "fx_animation"),
    ("眨眼时口型和面捕互相干扰", "expression_drivers"),
    ("袖口接缝近看有缺口 lilToon Cutoff", "occlusion"),
    ("另一套衣服跟着变 VRCFury Toggle", "outfit_scope"),
    ("静态换装动画 1.000s 回跳 Add Property", "static_outfit_animation"),
])
def test_symptom_lookup_ranks_the_mechanism_and_its_own_check(query, reference):
    service = KnowledgeContext(lambda: ())
    note = read_avatar_reference(reference)
    assert note["text"].startswith(note["title"])
    checks = [service.stalled(level, query, "", None, {})["items"][0] for level in (1, 2, 3)]
    assert all(item["reference"] == reference and item["text"] in note["text"] for item in checks)
    assert len({item["text"] for item in checks}) == 3


def test_real_blocked_receipts_read_a_declared_reference_only_at_l4_and_restore_prefix(tmp_path):
    tool = "vrcforge_read_text_file"
    gateway, model, _ = setup_gateway(tmp_path, [
        *(call(f"read-{i}", tool, {"path": "clip.txt"}) for i in range(5)), finish,
    ])
    reads = iter([{"ok": False, "error": "Add Property 静态换装动画回跳"}] * 4 + [{"ok": True, "text": "observed"}])
    gateway._tools[tool].handler = lambda _: next(reads)
    path = "references/clip.md"
    passage = "Add Property 例程，比较末键与首帧的显隐值。"
    fetches = []

    def sources():
        fetches.append(len(model.requests))
        return [{"name": "clip-guide", "version": "3", "supportFiles": [path],
                 "contents": {path: passage, "references/undeclared.md": "Add Property 回跳 不可见"}}]

    gateway.turns.project_knowledge = lambda _: KnowledgeContext(sources)
    reviews = []
    gateway.turns.review_guidance = lambda *args: reviews.extend(args[-1])
    try:
        result = run(gateway, tmp_path, message="复查静态换装动画回跳", maxAgenticTurns=8)
        snapshot = next(iter(gateway._runtime_session_state._native_conversations.values()))
        assert "stallGuidance" not in str(snapshot["messages"])
    finally:
        gateway.continuations.shutdown_runtime_continuations(0)
    assert result["plan"]["nextStep"] == "done"
    hints = [delivered(request) for request in model.requests]
    assert [hint and hint["level"] for hint in hints] == [None, "L1", "L2", "L3", "L4", None]
    assert fetches == [4]
    assert hints[4]["items"][0] == {"name": "clip-guide", "version": "3", "file": path,
                                     "excerpt": passage, "truncated": False}
    assert "不可见" not in str(hints)
    assert all(len(hint["items"]) <= 3 and len(json.dumps(hint, ensure_ascii=False).encode()) <= 1500
               for hint in hints if hint)
    previous = []
    for request, hint in zip(model.requests, hints):
        current = wire(request)
        assert current[:len(previous)] == previous
        previous = current[:-1] if hint else current
    assert [reflection.guidance_outcome(use) for use in reviews[:3]] == ["no_effect"] * 3
    assert [use["level"] for use in reviews] == ["L1", "L2", "L3", "L4"]


def test_reference_budget_counts_wire_bytes_and_omits_unmatched_tool_prefixes():
    path = "references/clip.md"
    rows = [{"name": f"guide-{i}", "supportFiles": [path], "contents": {path: "无" * 201 + "回跳" * 100}}
            for i in range(4)]
    service = KnowledgeContext(lambda: rows)
    hint = service.stalled(4, "回跳", "vrcforge_read_text_file", None, {})
    assert 0 < len(hint["items"]) <= 3
    assert len(transient_guidance({"stallGuidance": hint}).encode()) <= 1500
    assert all("回跳" in item["excerpt"] and item["truncated"] for item in hint["items"] if "file" in item)
    rows[0]["contents"][path] = "vrcforge_read_text_file"
    unrelated = service.stalled(4, "unrelated", "vrcforge_read_text_file", None, {})
    assert "guide-0" not in str(unrelated)


@pytest.mark.parametrize("tool,status,verification,expected", [
    ("other", "done", "passed", "resolved_via_alternate_tool"),
    ("other", "ok", "passed", "resolved_via_alternate_tool"),
    ("original", "done", "passed", "confounded"),
    ("other", "ok", "not_required", "confounded"),
    ("other", "failed", "passed", "confounded"),
    (None, "done", "passed", "confounded"),
])
def test_settled_guidance_distinguishes_verified_tool_switch(tool, status, verification, expected):
    use = {"actionId": "a1", "tool": "original", "trigger": "blocked", "verification": "not_required",
           "effect": {"actionId": "a2", "tool": tool, "status": status, "verification": verification,
                      "signal": "settled", "corrects": None, "mutationStarted": False}}
    assert reflection.guidance_outcome(use) == expected


def test_post_turn_review_is_async_and_uses_evidence_not_the_final_reply():
    async def check():
        loop = asyncio.get_running_loop()
        caller = threading.get_ident()
        event = loop.create_future()

        def append(row):
            loop.call_soon_threadsafe(event.set_result, (threading.get_ident(), row))

        effect = {"actionId": "a2", "status": "ok", "verification": "passed", "signal": "changed",
                  "mutationStarted": False, "corrects": None}
        uses = [{"level": "L2", "actionId": "a1", "trigger": "blocked", "verification": "unknown",
                 "effect": observed} for observed in (
            effect, {**effect, "status": "failed", "mutationStarted": True, "verification": "failed"},
            {**effect, "signal": "unchanged"}, {**effect, "signal": "settled"}, {},
        )]
        submit = partial(reflection.queue_guidance_review, lambda: loop, append)
        submit("session", "turn", "project", uses)
        assert not event.done()
        worker, row = await asyncio.wait_for(event, timeout=5)
        assert worker != caller
        assert (row["sessionId"], row["turnId"], row["projectRoot"]) == ("session", "turn", "project")
        assert [item["outcome"] for item in row["uses"]] == [
            "helpful", "harmful", "no_effect", "confounded", "confounded",
        ]

    asyncio.run(check())
