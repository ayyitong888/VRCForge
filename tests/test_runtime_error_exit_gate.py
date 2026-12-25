"""Gate: raw exception text may never enter response paths.

The exit audit found machine prose reaching the chat UI through HTTP details
and event payloads. All response-surface errors must go through the unified
schema constructors; debug retention (emit_log, audit appends, debug
interaction records) keeps raw text by design and is exempt.
"""
from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

# Response-surface files whose non-retention lines must stay schema-only.
GATED_FILES = (
    REPO / "backend/host/composition.py",
    *sorted((REPO / "backend" / "transport").rglob("*.py")),
    REPO / "backend" / "application" / "workspace.py",
    REPO / "backend" / "application" / "approvals.py",
    REPO / "backend" / "application" / "turns.py",
    REPO / "backend" / "application" / "compaction.py",
    REPO / "backend" / "application" / "goals.py",
    REPO / "backend" / "application" / "questions.py",
    REPO / "backend" / "application" / "turn_completion.py",
    REPO / "backend" / "application" / "telegram.py",
    REPO / "backend" / "application" / "handoff.py",
    REPO / "backend" / "application" / "subagents.py",
    REPO / "backend" / "application" / "mcp_selection.py",
    REPO / "backend" / "workspace" / "readiness.py",
)

RAW_PATTERNS = (
    re.compile(r'HTTPException\([^)]*detail\s*=\s*str\('),
    re.compile(r'HTTPException\([^)]*detail\s*=\s*exc\s*[,)]'),
)


def _retention_line(line: str) -> bool:
    return "emit_log" in line or "append_audit" in line or "record_debug_interaction" in line


def test_http_details_never_carry_raw_exception_text() -> None:
    for source in GATED_FILES:
        for index, line in enumerate(source.read_text(encoding="utf-8").splitlines(), 1):
            if _retention_line(line):
                continue
            for pattern in RAW_PATTERNS:
                assert not pattern.search(line), f"{source.name}:{index} leaks raw exception text into an HTTP detail"


def test_broadcast_payloads_never_carry_raw_exception_text() -> None:
    for source in GATED_FILES:
        for index, line in enumerate(source.read_text(encoding="utf-8").splitlines(), 1):
            if _retention_line(line):
                continue
            if "broadcast" not in line and "health_component" not in line:
                continue
            assert '"error": str(' not in line, f"{source.name}:{index} broadcasts raw str(exc)"


def test_unified_constructors_are_used_for_http_errors() -> None:
    source = "\n".join(path.read_text(encoding="utf-8") for path in GATED_FILES)
    assert "runtime_http_error(" in source, "the schema HTTP constructor must exist"
    schema_sites = len(re.findall(r"raise (?:runtime_http_error|ApprovalDecisionError\.from_error)\(", source))
    # Literal-detail raises remain allowed; raw exception details do not (test 1).
    assert schema_sites >= 80, "migrated raises must go through the schema constructor"


def test_approval_error_keeps_domain_detail_and_scrubs_credential_text(monkeypatch):
    import asyncio

    import pytest
    from fastapi import HTTPException
    from backend.transport.http.approvals import build_decisions_router
    from backend.tools.contracts import AgentGatewayError
    from backend.host import composition as server

    def refuse(*_args, **_kwargs):
        raise AgentGatewayError(
            "The selected project does not own this approval. Authorization: Bearer fake-fixture-secret",
            status_code=403,
        )

    decisions = server.APPROVAL_DECISIONS
    monkeypatch.setattr(decisions, "owns_external", lambda _aid: True)
    monkeypatch.setattr(decisions, "decide_external", refuse)
    reject = next(route.endpoint for route in build_decisions_router(decisions).routes if route.name == "app_agent_reject")
    with pytest.raises(HTTPException) as caught:
        asyncio.run(reject("fixture", None))
    assert caught.value.status_code == 403
    assert caught.value.detail["code"] == "approval_request_failed"
    assert "The selected project does not own this approval." in caught.value.detail["message"]
    assert "fake-fixture-secret" not in str(caught.value.detail)
