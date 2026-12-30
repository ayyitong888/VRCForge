from tests.compaction_fixture import make_compactor
from backend.agent.contracts import PlannerModelResult
from backend.providers.errors import RuntimePlannerProviderTimeoutError
from hashlib import sha256
import json
from types import SimpleNamespace

from backend.host import composition as dashboard
import pytest

from backend.host.gateway import AgentGateway
from backend.sessions.history_format import normalize_compaction_recovery


WARNING = "恢复日志读取异常，待确认写入记录可能不完整"
SUMMARY = "The current task is ready to continue."


@pytest.fixture
def compaction(tmp_path, monkeypatch):
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    monkeypatch.setattr(dashboard, "AGENT_GATEWAY", gateway)
    config = SimpleNamespace(provider="openai", model="fixture", base_url="", api_type=None, api_key="fixture")
    project = str(tmp_path / "project")
    prompts = []

    def run(responses=(SUMMARY,)):
        replies = iter(responses)

        def plan(prompt, *, _purpose, **kwargs):
            assert _purpose == "summary"
            prompts.append(prompt)
            reply = next(replies)
            if isinstance(reply, Exception):
                raise reply
            return PlannerModelResult(text=reply, finish_reason="stop")

        compactor = make_compactor(SimpleNamespace(current_config=lambda: config),
                                                        SimpleNamespace(plan=plan), gateway)
        result = compactor.compact(({"role": "assistant", "text": "First step complete."},), {
            "handoff": True,
            "_nativeNarrative": True,
            "_handoffOwnerScope": {"sessionId": "owner", "projectRoot": project},
        })
        assert result["ok"] and result["handoffNarrative"]
        assert len(prompts) == result["providerAttempts"] == len(responses)
        normalize_compaction_recovery(result["recovery"])
        assert result["summaryDigest"] == sha256(result["summary"].encode()).hexdigest()
        records = json.loads(prompts[0].split("\nPENDING_WRITES=", 1)[1].split("\n", 1)[0])
        return result, [record["id"] for record in records]

    return gateway, project, run


def test_recovery_log_skips_corrupt_json_and_invalid_utf8_lines(compaction):
    gateway, project, run = compaction
    record = {"sessionId": "owner", "projectRoot": project, "status": "applying", "targetTool": "create_fx"}
    recovery = gateway.checkpoint_recovery
    before = recovery._append_apply_recovery_entry({**record, "id": "before-corruption"})
    with gateway.checkpoint_recovery.apply_recovery_log_path.open("ab") as handle:
        handle.write(b"{broken-json\n\xff\xfe\n")
        handle.write((json.dumps({**before, "status": {}}) + "\n").encode())
    recovery._append_apply_recovery_entry({**record, "id": "after-corruption"})
    recovery._append_apply_recovery_entry({**record, "id": "done", "status": "done"})
    recovery._append_apply_recovery_entry({**record, "id": "other-owner", "sessionId": "other"})
    result, pending = run()
    assert set(pending) == {"before-corruption", "after-corruption"}
    assert result["summary"].count(WARNING) == 1 and SUMMARY in result["summary"]
    assert result["recovery"]["summary"] == result["summary"]


@pytest.mark.parametrize("damage", ["unreadable", "invalid-encoding"])
def test_unreadable_recovery_log_does_not_block_native_compaction(compaction, damage):
    gateway, _, run = compaction
    path = gateway.checkpoint_recovery.apply_recovery_log_path
    if damage == "unreadable":
        path.mkdir(parents=True)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\xff\xfe\n")
    result, pending = run()
    assert pending == []
    assert result["summary"].count(WARNING) == 1 and SUMMARY in result["summary"]
    assert result["recovery"]["summary"] == result["summary"]


def test_missing_recovery_log_keeps_native_compaction_quiet(compaction):
    _, _, run = compaction
    result, pending = run()
    assert (result["summary"], pending) == (SUMMARY, [])


def test_dashboard_deadline_on_optional_rewrite_preserves_the_first_summary(compaction):
    _, _, run = compaction
    original = SUMMARY + "\n" + "A " * 16_000
    result, _ = run((original, RuntimePlannerProviderTimeoutError("compaction", 300)))

    assert result["summary"].startswith(SUMMARY)
    assert result["recovery"]["summary"] == original.strip()
    assert result["completeness"]["summarizerInputComplete"] is True
    assert "fallbackReason" not in result
