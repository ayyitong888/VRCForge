from __future__ import annotations
from backend.context import assembly as context_assembly

from backend.host import lifecycle as host_lifecycle
from backend.host.settings import configure_paths
import asyncio
import json
import threading
from types import SimpleNamespace
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.sessions import transcripts
from backend.transport.http import chats as chat_routes
from backend.transport.http.reflection import build_reflection_router
from backend.host import composition as dashboard_host
from dashboard_api_models import ChatTranscriptsRequest
from background_goal_runtime import ProviderPreflightCache, RuntimeLaneBudget
from memory_consolidation_sources import MemoryScope, admit_memory_source, project_scope_key
from memory_review_composition import MemoryReviewComposition, MemoryReviewCompositionPorts, build_memory_review_composition
from memory_review_dashboard_adapter import (
    MEMORY_REVIEW_AUDIT_SCAN_MAX_BYTES,
    MemoryReviewDashboardAdapter,
)
from memory_review_host import (
    MemoryReviewCancelRequest,
    MemoryReviewConfigRequest,
    MemoryReviewSourceInventory,
    MemoryReviewProviderContext,
)
from memory_consolidation_sources import resolve_memory_scope
from memory_review_runtime import MemoryReviewIdleGate, MemoryReviewRuntimeCoordinator
from vrchat_blendshape_agent import Settings


@dataclass
class DashboardMemoryReviewHarness:
    root: Path
    project: Path
    other_project: Path
    unauthorized_project: Path
    settings: dict[str, Settings]
    sources: list[Any]
    provider: dict[str, Callable[..., dict[str, Any]]]
    provider_calls: list[dict[str, Any]]
    events: list[tuple[str, Any]]
    client: TestClient
    composition: MemoryReviewComposition
    ports: MemoryReviewCompositionPorts
    host: Any | None = None

    def configure(
        self,
        mode: str,
        *,
        revision: int = 0,
        scope: str = "user",
        project_root: str = "",
        cost_cap_usd: float = 0.0,
        input_cost_per_million_usd: float = 0.0,
        output_cost_per_million_usd: float = 0.0,
    ) -> dict[str, Any]:
        response = self.client.post(
            "/api/app/agent/memory/review/config",
            json={
                "mode": mode,
                "scope": scope,
                "projectRoot": project_root,
                "costCapUsd": cost_cap_usd,
                "inputCostPerMillionUsd": input_cost_per_million_usd,
                "outputCostPerMillionUsd": output_cost_per_million_usd,
                "expectedRevision": revision,
            },
        )
        assert response.status_code == 200, response.text
        return response.json()

    def run(
        self,
        *,
        revision: int,
        scope: str = "user",
        project_root: str = "",
    ) -> Any:
        return self.client.post(
            "/api/app/agent/memory/review/run",
            json={
                "scope": scope,
                "projectRoot": project_root,
                "expectedRevision": revision,
            },
        )

    def review_files_text(self) -> str:
        audit_root = self.root / "gateway-audit"
        chunks: list[str] = []
        if audit_root.exists():
            for path in audit_root.rglob("*"):
                if path.is_file():
                    chunks.append(path.read_text(encoding="utf-8", errors="replace"))
        return "\n".join(chunks)


def test_production_memory_review_activity_signal_is_constructor_bound() -> None:
    gateway = dashboard_host.AGENT_GATEWAY
    gate = dashboard_host.MEMORY_REVIEW.idle_gate

    assert not hasattr(gateway, "background_activity_started_fn")
    callback, = gateway.signal_background_activity.args
    assert callback.__self__ is gate
    assert callback.__func__ is gate.signal_activity.__func__
    lane_callback = dashboard_host.RUNTIME_LANE_BUDGET._interactive_acquire_callback  # noqa: SLF001
    assert lane_callback.__self__ is gate
    assert lane_callback.__func__ is gate.signal_activity.__func__

    revoked: list[str] = []
    assert gate.try_acquire(lambda: "", lambda: revoked.append("runtime")) is not None
    gateway.signal_background_activity("runtime_message")
    assert revoked == ["runtime"]

    assert gate.try_acquire(lambda: "", lambda: revoked.append("desktop")) is not None
    gateway.desktop._ports.signal_background_activity("desktop_action")  # noqa: SLF001
    assert revoked == ["runtime", "desktop"]


def _settings(
    *,
    provider: str = "openai",
    model: str = "review-model",
    api_key: str = "credential-must-not-persist",
    base_url: str = "https://provider.invalid/v1",
) -> Settings:
    return Settings(
        llm_provider=provider,
        llm_api_key=api_key,
        llm_base_url=base_url,
        llm_model=model,
        llm_api_key_env="",
        gemini_thinking_level="",
        unity_mcp_command=[],
        unity_mcp_host="127.0.0.1",
        unity_mcp_port=8080,
        unity_mcp_instance="",
        unity_mcp_retries=0,
        unity_mcp_retry_backoff_seconds=0,
        unity_mcp_timeout_seconds=1,
        export_tool_name="",
        execute_tool_name="",
        export_path=Path("unused.json"),
        min_confidence=0,
    )


def _source(
    scope: MemoryScope,
    *,
    source_id: str = "chat-1",
    revision: str = "1",
    text: str = "Please remember that I prefer concise answers.",
    chat_id: str = "",
) -> Any:
    payload: dict[str, Any] = {
        "sourceType": "user_chat",
        "sourceId": source_id,
        "sourceRevision": revision,
        "role": "user",
        "status": "completed",
        "signalKind": "preference",
        "text": text,
        **({"chatId": chat_id} if chat_id else {}),
    }
    if scope.kind == "project":
        payload["projectRoot"] = scope.project_root
    else:
        payload["memoryScope"] = "user"
    admitted = admit_memory_source(payload, scope=scope)
    assert admitted is not None
    return admitted


def _candidate_result(payload: dict[str, Any], *, text: str = "I prefer concise answers.") -> dict[str, Any]:
    source_ids = [str(item["sourceId"]) for item in payload.get("sources", [])]
    return {
        "candidates": [
            {
                "kind": "preference",
                "text": text,
                "sourceIds": source_ids,
                "confidenceFactors": ["explicit_user_intent"],
            }
        ],
        "usage": {"inputTokens": 17, "outputTokens": 5, "totalTokens": 22},
    }


def test_source_inventory_marks_only_authoritative_source_types_complete(
    tmp_path: Path,
) -> None:
    user_scope = MemoryScope(kind="user", scope_key="user")
    source_status = {"value": "missing"}
    adapter = MemoryReviewDashboardAdapter(
        project_snapshot=lambda: {"projects": []}, selected_project_path=lambda: "",
        indexed_project_paths=lambda: [], requested_project_paths=lambda: [],
        resolve_project_root=lambda _value: None, chat_lock=threading.RLock(),
        chat_transcripts_path=lambda: tmp_path / "chats.json",
        project_chat_transcripts_path=lambda _root: None, chat_store_target=lambda *args, **kwargs: None,
        load_chat_transcript_file=lambda *args, **kwargs: ([], {"status": source_status["value"]}, None),
        list_tasks=lambda: {"tasks": []}, audit_log_path=lambda: tmp_path / "audit.jsonl",
        load_provider_settings=lambda: _settings(), normalize_provider=lambda value: value,
        provider_display_name=lambda value: value, provider_requires_api_key=lambda _value: False,
    )
    user_inventory = adapter.collect_sources(user_scope)
    assert user_inventory.complete_source_types == frozenset({"user_chat"})

    source_status["value"] = "needs_repair"
    unavailable_inventory = adapter.collect_sources(user_scope)
    assert unavailable_inventory.complete_source_types == frozenset()
    assert unavailable_inventory.reason_counts["chat_inventory_unavailable"] == 1


def test_project_source_inventory_never_treats_truncation_or_damage_as_deletion(
    tmp_path: Path,
) -> None:
    project = tmp_path / "Project"
    project.mkdir()
    project_scope = MemoryScope(
        kind="project",
        scope_key=project_scope_key(str(project)),
        project_root=str(project.resolve()),
    )
    audit = tmp_path / "gateway-audit.jsonl"
    audit.write_text("{malformed\n", encoding="utf-8")
    adapter = MemoryReviewDashboardAdapter(
        project_snapshot=lambda: {"projects": []}, selected_project_path=lambda: "",
        indexed_project_paths=lambda: [], requested_project_paths=lambda: [],
        resolve_project_root=lambda value: Path(value) if value else None, chat_lock=threading.RLock(),
        chat_transcripts_path=lambda: tmp_path / "chats.json",
        project_chat_transcripts_path=lambda _root: tmp_path / "project-chats.json",
        chat_store_target=lambda *args, **kwargs: None,
        load_chat_transcript_file=lambda *args, **kwargs: ([], {"status": "missing"}, None),
        list_tasks=lambda: {"tasks": [{} for _ in range(200)]}, audit_log_path=lambda: audit,
        load_provider_settings=lambda: _settings(), normalize_provider=lambda value: value,
        provider_display_name=lambda value: value, provider_requires_api_key=lambda _value: False,
    )
    inventory = adapter.collect_sources(project_scope, str(project.resolve()))
    assert inventory.complete_source_types == frozenset({"user_chat", "project_chat"})
    assert inventory.reason_counts["task_inventory_truncated"] == 1
    assert inventory.reason_counts["audit_inventory_incomplete"] == 1


def test_large_audit_tail_scan_is_bounded_and_does_not_take_gateway_state_lock(
    tmp_path: Path,
) -> None:
    gateway = dashboard_host.AGENT_GATEWAY
    original_paths = (gateway.external_config.path, gateway.audit_dir)
    configure_paths(gateway, tmp_path / "gateway.json", tmp_path / "gateway-audit")
    gateway.audit_dir.mkdir(parents=True, exist_ok=True)
    gateway.audit.path.write_bytes(
        b'{"oversized":"' + (b"x" * (MEMORY_REVIEW_AUDIT_SCAN_MAX_BYTES + 1024)) + b'"}\n'
    )
    completed = threading.Event()
    result: dict[str, Any] = {}
    adapter = MemoryReviewDashboardAdapter(
        project_snapshot=lambda: {"projects": []}, selected_project_path=lambda: "",
        indexed_project_paths=lambda: [], requested_project_paths=lambda: [],
        resolve_project_root=lambda _value: None, chat_lock=threading.RLock(),
        chat_transcripts_path=lambda: tmp_path / "chats.json",
        project_chat_transcripts_path=lambda _root: None, chat_store_target=lambda *args, **kwargs: None,
        load_chat_transcript_file=lambda *args, **kwargs: ([], {"status": "missing"}, None),
        list_tasks=lambda: {"tasks": []}, audit_log_path=lambda: gateway.audit.path,
        load_provider_settings=lambda: _settings(), normalize_provider=lambda value: value,
        provider_display_name=lambda value: value, provider_requires_api_key=lambda _value: False,
    )

    def scan() -> None:
        result["value"] = adapter.read_audit_inventory()
        completed.set()

    try:
        with gateway._lock:
            worker = threading.Thread(target=scan, daemon=True)
            worker.start()
            assert completed.wait(timeout=0.5)
        worker.join(timeout=1)
    finally:
        configure_paths(gateway, *original_paths)
    events, complete, reason = result["value"]
    assert events == []
    assert complete is False
    assert reason == "audit_inventory_incomplete"


@pytest.fixture
def memory_review_dashboard(tmp_path: Path):
    gateway = dashboard_host.AGENT_GATEWAY
    original_paths = (gateway.external_config.path, gateway.audit_dir)
    project = tmp_path / "AuthorizedProject"
    other_project = tmp_path / "OtherProject"
    unauthorized_project = tmp_path / "UnauthorizedProject"
    project.mkdir()
    other_project.mkdir()
    unauthorized_project.mkdir()
    configure_paths(gateway, tmp_path / "gateway.json", tmp_path / "gateway-audit")
    gateway.external_config.ensure_config()

    settings = {"value": _settings()}
    sources: list[Any] = []
    provider_calls: list[dict[str, Any]] = []
    events: list[tuple[str, Any]] = []
    provider: dict[str, Callable[..., dict[str, Any]]] = {
        "call": lambda _settings, payload, **_kwargs: _candidate_result(payload)
    }

    def source_inventory(scope: MemoryScope, _project_root: str = "") -> MemoryReviewSourceInventory:
        complete_types = {"user_chat"}
        if scope.kind == "project":
            complete_types.update({"adopted_task", "project_chat", "validated_project_result"})
        return MemoryReviewSourceInventory(
            sources=tuple(sources),
            complete_source_types=frozenset(complete_types),
            reason_counts={"admitted": len(sources)},
        )

    def call_provider(
        current_settings: Settings,
        payload: dict[str, Any],
        token_cap: int | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        provider_calls.append(
            {
                "provider": current_settings.llm_provider,
                "model": current_settings.llm_model,
                "payload": payload,
                "tokenCap": token_cap if token_cap is not None else kwargs.get("token_cap"),
            }
        )
        return provider["call"](
            current_settings,
            payload,
            token_cap=token_cap if token_cap is not None else kwargs.get("token_cap"),
        )

    async def capture_event(event_type: str, payload: Any) -> None:
        events.append((event_type, payload))

    async def no_wait(_seconds: float) -> None:
        return None

    lane_budget = RuntimeLaneBudget()
    idle_gate = MemoryReviewIdleGate()
    class TestAdapter:
        # Chat ownership lives with the dashboard adapter; the composition
        # ports only provide the shared state lock and suffix writers.
        chat_lock = transcripts.CHAT_TRANSCRIPTS_LOCK

        def authorized_project_roots(self) -> list[str]:
            return [str(project), str(other_project)]

        def resolve_scope(self, scope: str = "", project_root: str = "", **_kwargs: Any):
            resolved = resolve_memory_scope(
                scope or ("project" if project_root else "user"),
                project_root,
                authorized_project_roots=self.authorized_project_roots() if project_root else None,
            )
            root = ""
            if resolved.kind == "project":
                root = next(
                    item for item in self.authorized_project_roots()
                    if project_scope_key(item) == resolved.scope_key
                )
            return resolved, root

        def collect_sources(self, scope: MemoryScope, project_root: str = "") -> MemoryReviewSourceInventory:
            return source_inventory(scope, project_root)

        def load_provider_context(self) -> MemoryReviewProviderContext:
            current = settings["value"]
            provider_name = dashboard_host.normalize_provider_name(current.llm_provider)
            return MemoryReviewProviderContext(
                settings=current,
                provider=provider_name,
                provider_label=dashboard_host.provider_display_name(provider_name),
                model=current.llm_model,
                base_url=current.llm_base_url,
                credential_ready=(
                    not dashboard_host.provider_requires_api_key(provider_name)
                    or bool(str(current.llm_api_key or "").strip())
                ),
            )

        def project_root_for_scope_key(self, scope_key: str, **_kwargs: Any) -> str:
            return next((item for item in self.authorized_project_roots() if project_scope_key(item) == scope_key), "")

    ports = MemoryReviewCompositionPorts(
            accepted_memory_store=gateway.memory.store,
            review_root=lambda: gateway.audit_dir / "memory-review",
            shared_state_lock=gateway._lock,
            audit_append_lock=gateway._audit_append_lock,
            list_memory=lambda limit, project_root: gateway.memory.list(
                limit=limit,
                project_root=project_root,
            ),
            acquire_background_project_read=gateway.approval_transactions.try_acquire_background_project_read,
            release_background_project_read=gateway.approval_transactions.release_background_project_read,
            diagnostic_blocker=lambda _project: "",
            idle_gate=idle_gate,
            lane_budget=lane_budget,
            preflight=ProviderPreflightCache(lambda _provider, _url: True),
            build_runtime=lambda budget, preflight, on_state: MemoryReviewRuntimeCoordinator(
                lane_budget=budget, preflight=preflight, on_state=on_state,
                sleep=no_wait, provider_timeout_seconds=0.25,
            ),
            adapter=TestAdapter(), broadcast=capture_event, emit_warning=lambda _failure: None,
            provider_call=call_provider,
            sub_agent_source_commit_lock=dashboard_host.SUB_AGENT_COLLABORATION.source_commit_lock,
    )
    composition = build_memory_review_composition(ports)
    test_app = FastAPI()
    test_app.include_router(build_reflection_router(composition))

    @test_app.get("/api/app/agent/memory")
    def read_memory(limit: int = 50, projectRoot: str = "", scope: str = "") -> dict[str, Any]:
        return gateway.memory.list(limit=limit, project_root=projectRoot, scope=scope)

    @test_app.post("/api/app/agent/memory")
    async def create_memory(payload: dict[str, Any]) -> dict[str, Any]:
        created = gateway.memory_access.create(payload)
        await capture_event("agentMemory", gateway.memory.list(limit=30, project_root=str(payload.get("projectRoot") or "")))
        return created

    @test_app.delete("/api/app/agent/memory/{memory_id}")
    async def delete_memory(memory_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        deleted = gateway.memory.delete(memory_id, {"reason": str((payload or {}).get("reason") or "")})
        await asyncio.to_thread(composition.service.reconcile_external_memory_deletions, [memory_id])
        await capture_event("agentMemory", gateway.memory.list(limit=30))
        await composition.notify_review_changed()
        return deleted

    @test_app.post("/api/app/agent/memory/clear")
    async def clear_memory(payload: dict[str, Any]) -> dict[str, Any]:
        cleared = gateway.memory.clear(payload)
        await asyncio.to_thread(composition.service.reconcile_external_memory_deletions)
        await capture_event("agentMemory", gateway.memory.list(limit=30, project_root=str(payload.get("projectRoot") or "")))
        await composition.notify_review_changed()
        return cleared

    @test_app.get("/api/app/runtime/snapshot")
    def runtime_snapshot(projectRoot: str = "") -> dict[str, Any]:
        return {"memoryReview": composition.runtime_summary(projectRoot)}

    client = TestClient(test_app)
    harness = DashboardMemoryReviewHarness(
        root=tmp_path,
        project=project,
        other_project=other_project,
        unauthorized_project=unauthorized_project,
        settings=settings,
        sources=sources,
        provider=provider,
        provider_calls=provider_calls,
        events=events,
        client=client,
        composition=composition,
        ports=ports,
        host=composition.host,
    )
    try:
        yield harness
    finally:
        client.close()
        configure_paths(gateway, *original_paths)


def test_get_is_authoritative_flat_schema_without_candidate_internals(
    memory_review_dashboard: DashboardMemoryReviewHarness,
) -> None:
    env = memory_review_dashboard
    response = env.client.get("/api/app/agent/memory/review", params={"scope": "user"})
    assert response.status_code == 200
    payload = response.json()
    assert payload["schema"] == "vrcforge.memory_review_snapshot.v1"
    assert payload["mode"] == "off"
    assert payload["revision"] == 0
    assert payload["scope"] == "user"
    assert payload["projectRoot"] == ""
    assert payload["journal"] == []
    assert "config" not in payload
    serialized = json.dumps(payload, ensure_ascii=False)
    for internal in (
        "sourceReferences",
        "scopeKey",
        "acceptedText",
        "promotionId",
        "confidenceFactors",
        "conflicts",
        "supersedes",
    ):
        assert internal not in serialized


def test_unauthorized_project_fails_before_provider_or_store(
    memory_review_dashboard: DashboardMemoryReviewHarness,
) -> None:
    env = memory_review_dashboard
    response = env.client.post(
        "/api/app/agent/memory/review/run",
        json={
            "scope": "project",
            "projectRoot": str(env.unauthorized_project),
            "expectedRevision": 0,
        },
    )
    assert response.status_code == 400
    assert env.provider_calls == []
    assert not (env.root / "gateway-audit" / "memory-review" / "memory-review.json").exists()


def test_config_revision_cas_and_auto_safe_configuration(
    memory_review_dashboard: DashboardMemoryReviewHarness,
) -> None:
    env = memory_review_dashboard
    configured = env.configure("shadow")
    assert configured["revision"] == 1

    stale = env.client.post(
        "/api/app/agent/memory/review/config",
        json={"mode": "suggest_only", "scope": "user", "expectedRevision": 0},
    )
    assert stale.status_code == 409

    planned = env.client.post(
        "/api/app/agent/memory/review/config",
        json={"mode": "auto_safe", "scope": "user", "expectedRevision": 1},
    )
    assert planned.status_code == 200, planned.text
    current = env.client.get("/api/app/agent/memory/review", params={"scope": "user"}).json()
    assert current["mode"] == "auto_safe"
    assert current["revision"] == 2


@pytest.mark.parametrize("scope_name", ["user", "project"])
def test_explicit_review_from_default_preferences_only_proposes_candidates(memory_review_dashboard, scope_name):
    env = memory_review_dashboard
    project_root = str(env.project) if scope_name == "project" else ""
    scope, _root = env.composition.resolve_scope(scope_name, project_root)
    env.sources.append(_source(scope))
    before = env.host.snapshot(requested_project_root=project_root)
    assert before["mode"] == "off"
    assert before["providerDisclosure"]["paidRun"] is True
    assert before["providerDisclosure"]["provider"] == env.settings["value"].llm_provider
    assert before["providerDisclosure"]["model"] == env.settings["value"].llm_model
    assert before["providerDisclosure"]["providerLabel"]
    assert env.provider_calls == []
    response = env.run(revision=before["revision"], scope=scope_name, project_root=project_root)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["mode"] == "off"
    assert result["automaticCaptureEnabled"] is True
    assert len(env.provider_calls) == 1
    assert result["candidates"][0]["state"] == "proposed"
    assert env.host.service.accepted_store.list_active() == []


def test_simple_cross_session_enable_selects_auto_safe_and_binds_active_provider(
    memory_review_dashboard: DashboardMemoryReviewHarness,
) -> None:
    env = memory_review_dashboard
    before = env.host.snapshot()
    enabled = asyncio.run(env.host.update_config(MemoryReviewConfigRequest(
        memoryEnabled=True,
        crossSessionEnabled=True,
        expectedRevision=before["revision"],
    )))
    assert enabled["mode"] == "auto_safe"
    assert enabled["provider"] == env.settings["value"].llm_provider
    assert enabled["model"] == env.settings["value"].llm_model
    assert enabled["providerDisclosure"]["activeConfigMatches"] is True


def test_simple_memory_preferences_preserve_suggest_mode_and_project_scope(
    memory_review_dashboard: DashboardMemoryReviewHarness,
) -> None:
    env = memory_review_dashboard
    configured = env.configure(
        "suggest_only",
        scope="project",
        project_root=str(env.project),
    )
    updated = asyncio.run(env.host.update_config(MemoryReviewConfigRequest(
        memoryEnabled=True,
        crossSessionEnabled=True,
        expectedRevision=configured["revision"],
    )))
    assert updated["mode"] == "suggest_only"

    disabled = asyncio.run(env.host.update_config(MemoryReviewConfigRequest(
        memoryEnabled=False,
        expectedRevision=updated["revision"],
    )))
    persisted = env.host.service.review_store.snapshot(include_internal=True)["config"]
    assert disabled["mode"] == "off"
    assert persisted["scopeKind"] == "project"
    assert persisted["projectScopeKey"] == project_scope_key(str(env.project))


@pytest.mark.parametrize(
    ("scope_name", "source_type"),
    [("user", "user_chat"), ("project", "project_chat")],
)
def test_auto_safe_run_stores_derived_summary_without_accepting_memories(
    memory_review_dashboard: DashboardMemoryReviewHarness,
    scope_name: str,
    source_type: str,
) -> None:
    env = memory_review_dashboard
    project_root = str(env.project) if scope_name == "project" else ""
    scope, project_root = env.composition.resolve_scope(scope_name, project_root)
    source_id = "project_chat_source" if source_type == "project_chat" else "chat-1"
    expected_phases = ["extract"] if scope_name == "project" else ["extract", "consolidate"]
    if source_type == "project_chat":
        source = admit_memory_source(
            {
                "sourceType": "project_chat",
                "sourceId": "project_chat_source",
                "sourceRevision": "rev2",
                "status": "completed",
                "text": json.dumps([{"role": "user", "text": "Do not use blue accent."}]),
                "projectRoot": project_root,
            },
            scope=scope,
        )
        assert source is not None
        env.sources.append(source)
    else:
        env.sources.append(_source(scope, text="Do not use blue accent."))

    phases: list[str] = []
    extracted = "User requested a calm blue-free wardrobe."
    overview = "Preserve the user's no-blue wardrobe constraint."

    def provider(_settings: Settings, payload: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        phases.append(str(payload.get("phase") or ""))
        if payload.get("phase") == "extract":
            assert payload["input"]["sourceId"] == source_id
            return {"summary": extracted,
                    "usage": {"inputTokens": 17, "outputTokens": 5, "totalTokens": 22}}
        return {
            "summary": overview,
            "sourceIds": [str(source["sourceId"]) for source in payload["input"]["sources"]],
            "usage": {"inputTokens": 13, "outputTokens": 4, "totalTokens": 17},
        }

    env.provider["call"] = provider
    env.host.service.accepted_store.create(
        {
            "scope": scope_name,
            "projectRoot": project_root,
            "kind": "preference",
            "text": "Keep the existing accepted memory unchanged.",
        }
    )
    before_active = env.host.service.accepted_store.list_active()

    configured = env.configure("auto_safe", scope=scope_name, project_root=project_root)
    response = env.run(
        revision=configured["revision"],
        scope=scope_name,
        project_root=project_root,
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["lastRun"]["status"] == "completed"
    assert phases == expected_phases
    assert result["lastRun"]["usage"]["inputTokens"] == (17 if scope_name == "project" else 30)
    assert result["lastRun"]["usage"]["outputTokens"] == (5 if scope_name == "project" else 9)
    assert result["lastRun"]["usage"]["totalTokens"] == (22 if scope_name == "project" else 39)
    assert env.host.service.accepted_store.list_active() == before_active
    assert result["candidates"] == []
    saved = env.host._automatic_pipeline.read(scope)  # noqa: SLF001 - host/pipeline integration contract.
    assert saved["sources"][0]["sourceId"] == source_id
    if scope_name == "project":
        assert saved["summary"] == "" and "summary" not in saved["sources"][0]
        assert env.host._automatic_pipeline.read(scope, source_chat_id=source_id)["sourceSummary"] == {  # noqa: SLF001
            "sourceChatId": source_id, "summary": extracted,
        }
    else:
        assert saved["summary"] == "Preserve the user's no-blue wardrobe constraint."

    unchanged = env.run(
        revision=result["revision"],
        scope=scope_name,
        project_root=project_root,
    )
    assert unchanged.status_code == 200, unchanged.text
    assert unchanged.json()["lastRun"]["status"] == "completed"
    assert phases == expected_phases
    assert env.host._automatic_pipeline.read(scope)["revision"] == saved["revision"]  # noqa: SLF001

    rebuild_request = {"scope": scope_name, "projectRoot": project_root,
                       "expectedRevision": unchanged.json()["revision"]}
    wrong_source = env.client.post("/api/app/agent/memory/review/run", json={
        **rebuild_request, "rebuildSourceIds": ["not-in-this-scope"],
    })
    assert wrong_source.status_code == 200, wrong_source.text
    assert wrong_source.json()["sourceLimits"] == [
        {"sourceId": "not-in-this-scope", "reason": "source_unavailable"},
    ]
    assert phases == expected_phases
    rebuild_request["expectedRevision"] = wrong_source.json()["revision"]

    extracted = "During this task the user requested an outfit without blue accent."
    overview = extracted
    rebuilt = env.client.post("/api/app/agent/memory/review/run", json={
        **rebuild_request, "rebuildSourceIds": [source_id],
    })
    assert rebuilt.status_code == 200, rebuilt.text
    assert rebuilt.json()["lastRun"]["status"] == "completed"
    assert phases == expected_phases * 2
    new_snapshot = env.host._automatic_pipeline.read(scope)  # noqa: SLF001
    if scope_name == "project":
        assert new_snapshot["summary"] == "" and new_snapshot["sources"] == saved["sources"]
        assert env.host._automatic_pipeline.read(scope, source_chat_id=source_id)["sourceSummary"] == {  # noqa: SLF001
            "sourceChatId": source_id, "summary": extracted,
        }
    else:
        assert new_snapshot["summary"] == overview and new_snapshot["sourceIds"] == [source_id]
        assert new_snapshot["sources"] == [{**saved["sources"][0], "summary": extracted}]
    assert env.host.service.accepted_store.list_active() == before_active

    env.sources.clear()
    deleted = env.run(
        revision=rebuilt.json()["revision"],
        scope=scope_name,
        project_root=project_root,
    )
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["lastRun"]["status"] == "completed"
    assert phases == expected_phases * 2
    after_deletion = env.host._automatic_pipeline.read(scope)  # noqa: SLF001
    assert after_deletion["summary"] == ""
    assert after_deletion["sources"] == []


def test_auto_safe_reports_oversized_source_without_aborting_batch(memory_review_dashboard):
    env = memory_review_dashboard
    scope, _ = env.composition.resolve_scope("user", "")
    tail = "\nRetain the latest explicit choice."
    original = "x" * (14_896 - len(tail)) + tail
    oversized = _source(scope, source_id="oversized", text=original, chat_id="long-chat")
    env.sources.extend([oversized, _source(scope, source_id="normal-one"), _source(scope, source_id="normal-two")])
    calls = []

    def provider(_settings, payload, **_kwargs):
        calls.append((payload["phase"], payload["input"].get("sourceId")))
        assert len(json.dumps(payload, ensure_ascii=False)) <= 12_000
        if payload["phase"] == "extract":
            return {"summary": "A scoped user request."}
        return {"summary": "Retained normal evidence.",
                "sourceIds": [row["sourceId"] for row in payload["input"]["sources"]]}

    env.provider["call"] = provider
    env.host.service.accepted_store.create({"scope": "user", "kind": "preference", "text": "An accepted fact."})
    accepted = env.host.service.accepted_store.list_active()
    config = env.configure("auto_safe")
    response = env.run(revision=config["revision"])
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["lastRun"]["status"] == "completed"
    assert calls == [("extract", "normal-two"), ("extract", "normal-one"), ("consolidate", None)]
    limit, = result["sourceLimits"]
    assert (limit["sourceId"], limit["chatId"], limit["reason"], limit["inputCharCap"]) == (
        "oversized", "long-chat", "input_oversized", 12_000)
    assert limit["requiredInputChars"] > 14_896 and oversized.text == original
    stored = env.host._automatic_pipeline.read(scope)
    assert stored["sourceIds"] == ["normal-one", "normal-two"]
    assert env.host.service.accepted_store.list_active() == accepted

    # Recording a second limitation does not needlessly invoke the model again.
    env.sources.append(_source(scope, source_id="another-oversized", text=original))
    again = env.run(revision=result["revision"])
    assert again.status_code == 200, again.text
    assert again.json()["lastRun"]["status"] == "completed"
    assert {row["sourceId"] for row in again.json()["sourceLimits"]} == {"oversized", "another-oversized"}
    assert len(calls) == 3
    after = env.host._automatic_pipeline.read(scope)
    assert after["summary"] == stored["summary"] and after["sourceIds"] == stored["sourceIds"]


def test_default_off_disclosure_tracks_active_model_without_enabling_background(memory_review_dashboard):
    env = memory_review_dashboard
    before = env.host.service.review_store.snapshot(include_internal=True)
    env.settings["value"] = _settings(model="active-manual-review-model")
    shown = env.client.get("/api/app/agent/memory/review", params={"scope": "user"}).json()
    assert shown["mode"] == "off"
    assert shown["providerDisclosure"]["paidRun"] is True
    assert shown["providerDisclosure"]["model"] == "active-manual-review-model"
    assert shown["providerDisclosure"]["activeConfigMatches"] is True
    assert env.host.service.review_store.snapshot(include_internal=True) == before
    assert asyncio.run(env.host.schedule_due_background(lambda: "")) is False
    assert env.provider_calls == []


def test_explicit_review_is_rejected_when_memory_disabled(memory_review_dashboard):
    env = memory_review_dashboard
    disabled = asyncio.run(env.host.update_config(MemoryReviewConfigRequest(
        memoryEnabled=False, expectedRevision=0,
    )))
    response = env.run(revision=disabled["revision"])
    assert response.status_code == 400
    assert env.provider_calls == []


def test_saved_scope_and_provider_must_match_before_a_paid_run(
    memory_review_dashboard: DashboardMemoryReviewHarness,
) -> None:
    env = memory_review_dashboard
    scope, _root = env.composition.resolve_scope("user", "")
    env.sources.append(_source(scope))
    configured = env.configure("suggest_only")

    scope_drift = env.run(
        revision=configured["revision"],
        scope="project",
        project_root=str(env.project),
    )
    assert scope_drift.status_code == 400
    assert env.provider_calls == []
    unchanged = env.client.get("/api/app/agent/memory/review", params={"scope": "user"}).json()
    assert unchanged["revision"] == configured["revision"]

    env.settings["value"] = _settings(model="different-active-model")
    drifted = env.client.get("/api/app/agent/memory/review", params={"scope": "user"}).json()
    assert drifted["providerDisclosure"]["activeConfigMatches"] is False
    assert drifted["model"] == "review-model"
    provider_drift = env.run(revision=configured["revision"])
    assert provider_drift.status_code == 200
    assert env.provider_calls == []
    deferred = provider_drift.json()["lastRun"]
    assert deferred["status"] == "skipped"
    assert deferred["nonConsuming"] is True
    assert deferred["deferredReason"] == "config_changed"
    assert deferred["eligibleCount"] == 1
    assert deferred["candidateCount"] == 0
    final = env.client.get("/api/app/agent/memory/review", params={"scope": "user"}).json()
    assert final["revision"] == provider_drift.json()["revision"]
    assert final["candidates"] == []


def test_switching_projects_does_not_masquerade_as_the_saved_binding(
    memory_review_dashboard: DashboardMemoryReviewHarness,
) -> None:
    env = memory_review_dashboard
    configured = env.configure(
        "suggest_only",
        scope="project",
        project_root=str(env.project),
    )
    assert Path(configured["projectRoot"]) == env.project.resolve()
    assert configured["configuredProjectMatches"] is True
    scope, _root = env.composition.resolve_scope(
        "project",
        str(env.project),
    )
    env.sources[:] = [_source(scope, text="Project A candidate must not cross scopes.")]
    generated = env.run(
        revision=configured["revision"],
        scope="project",
        project_root=str(env.project),
    )
    assert generated.status_code == 200, generated.text
    candidate_id = generated.json()["candidates"][0]["candidateId"]

    switched = env.client.get(
        "/api/app/agent/memory/review",
        params={"scope": "project", "projectRoot": str(env.other_project)},
    ).json()
    assert switched["scope"] == "project"
    assert switched["projectRoot"] == ""
    assert Path(switched["requestedProjectRoot"]) == env.other_project.resolve()
    assert switched["configuredProjectMatches"] is False
    assert switched["revision"] == generated.json()["revision"]
    assert switched["candidates"] == []
    assert switched["journal"] == []
    returned = env.client.get(
        "/api/app/agent/memory/review",
        params={"scope": "project", "projectRoot": str(env.project)},
    ).json()
    assert [candidate["candidateId"] for candidate in returned["candidates"]] == [candidate_id]
    assert any(entry["candidateId"] == candidate_id for entry in returned["journal"])
    assert "scopeKey" not in json.dumps(returned["journal"], ensure_ascii=False)


def test_empty_manual_review_and_shadow_make_no_provider_call_or_candidate_prose_persistence(
    memory_review_dashboard: DashboardMemoryReviewHarness,
) -> None:
    env = memory_review_dashboard
    off = env.run(revision=0)
    assert off.status_code == 200
    assert off.json()["mode"] == "off"
    assert env.provider_calls == []

    scope, _root = env.composition.resolve_scope("user", "")
    secret_source_text = "Please remember concise replies with credential-never-persist at C:\\Users\\Private\\notes.txt"
    env.sources.append(_source(scope, text=secret_source_text))
    configured = env.configure("shadow", revision=off.json()["revision"])
    shadow = env.run(revision=configured["revision"])
    assert shadow.status_code == 200, shadow.text
    assert env.provider_calls == []
    assert shadow.json()["candidates"] == []
    persisted = env.review_files_text()
    assert secret_source_text not in persisted
    assert "credential-never-persist" not in persisted
    assert "C:\\Users\\Private\\notes.txt" not in persisted


def test_off_and_shadow_configuration_do_not_depend_on_provider_metadata(
    memory_review_dashboard: DashboardMemoryReviewHarness,
) -> None:
    env = memory_review_dashboard
    env.settings["value"] = _settings(
        model="C:\\Users\\Private\\unsafe-model",
        api_key="",
    )
    off = env.configure("off")
    assert off["mode"] == "off"
    assert off["provider"] == ""
    assert off["model"] == ""
    shadow = env.configure("shadow", revision=off["revision"])
    assert shadow["mode"] == "shadow"
    run = env.run(revision=shadow["revision"])
    assert run.status_code == 200, run.text
    assert env.provider_calls == []


def test_background_mode_requires_ready_provider_credential(
    memory_review_dashboard: DashboardMemoryReviewHarness,
) -> None:
    env = memory_review_dashboard
    env.settings["value"] = _settings(api_key="")
    response = env.client.post(
        "/api/app/agent/memory/review/config",
        json={"mode": "bounded_background", "scope": "user", "expectedRevision": 0},
    )
    assert response.status_code == 400
    readback = env.client.get("/api/app/agent/memory/review", params={"scope": "user"}).json()
    assert readback["mode"] == "off"
    assert readback["lastRun"] is None


def test_provider_pricing_is_paired_and_persisted_with_actual_usage(
    memory_review_dashboard: DashboardMemoryReviewHarness,
) -> None:
    env = memory_review_dashboard
    scope, _root = env.composition.resolve_scope("user", "")
    env.sources.append(_source(scope))

    unpaired = env.client.post(
        "/api/app/agent/memory/review/config",
        json={
            "mode": "suggest_only",
            "scope": "user",
            "inputCostPerMillionUsd": 2.0,
            "outputCostPerMillionUsd": 0.0,
            "expectedRevision": 0,
        },
    )
    assert unpaired.status_code == 400
    assert env.provider_calls == []

    below_worst_case = env.client.post(
        "/api/app/agent/memory/review/config",
        json={
            "mode": "suggest_only",
            "scope": "user",
            "costCapUsd": 0.1,
            "inputCostPerMillionUsd": 2.0,
            "outputCostPerMillionUsd": 8.0,
            "expectedRevision": 0,
        },
    )
    assert below_worst_case.status_code == 400
    assert env.provider_calls == []

    configured = env.configure(
        "suggest_only",
        cost_cap_usd=0.4,
        input_cost_per_million_usd=2.0,
        output_cost_per_million_usd=8.0,
    )
    assert configured["inputCostPerMillionUsd"] == 2.0
    assert configured["outputCostPerMillionUsd"] == 8.0
    result = env.run(revision=configured["revision"])
    assert result.status_code == 200, result.text
    snapshot = result.json()
    assert snapshot["lastRun"]["budget"]["inputCostPerMillionUsd"] == 2.0
    assert snapshot["lastRun"]["budget"]["outputCostPerMillionUsd"] == 8.0
    assert snapshot["lastRun"]["usage"]["costUsd"] == pytest.approx(0.000074)
    assert snapshot["candidates"][0]["usage"]["costUsd"] == pytest.approx(0.000074)


def test_retry_usage_is_bounded_by_the_run_cap_and_records_attempt_evidence(
    memory_review_dashboard: DashboardMemoryReviewHarness,
) -> None:
    env = memory_review_dashboard
    scope, _root = env.composition.resolve_scope("user", "")
    env.sources.append(_source(scope))
    calls = {"count": 0}

    class RetryableProviderError(RuntimeError):
        status_code = 500

    def retry_then_succeed(
        _settings: Settings,
        payload: dict[str, Any],
        **_kwargs: Any,
    ) -> dict[str, Any]:
        calls["count"] += 1
        if calls["count"] < 3:
            raise RetryableProviderError("bounded provider failure")
        return _candidate_result(payload)

    env.provider["call"] = retry_then_succeed
    configured = env.configure(
        "suggest_only",
        cost_cap_usd=0.4,
        input_cost_per_million_usd=2.0,
        output_cost_per_million_usd=8.0,
    )
    result = env.run(revision=configured["revision"])
    assert result.status_code == 200, result.text
    usage = result.json()["lastRun"]["usage"]
    assert calls["count"] == 3
    assert usage["attempts"] == 3
    assert usage["costAccounting"] == "bounded_retry"
    assert usage["costUpperBoundUsd"] <= 0.4
    assert result.json()["lastRun"]["attempt"] == 3


def test_monetary_cap_fails_closed_when_provider_usage_is_incomplete(
    memory_review_dashboard: DashboardMemoryReviewHarness,
) -> None:
    env = memory_review_dashboard
    scope, _root = env.composition.resolve_scope("user", "")
    env.sources.append(_source(scope))
    env.provider["call"] = lambda _settings, payload, **_kwargs: {
        **_candidate_result(payload),
        "usage": {},
    }
    configured = env.configure(
        "suggest_only",
        cost_cap_usd=0.5,
        input_cost_per_million_usd=2.0,
        output_cost_per_million_usd=8.0,
    )
    result = env.run(revision=configured["revision"])
    assert result.status_code in {502, 503}
    assert len(env.provider_calls) == 1
    readback = env.client.get("/api/app/agent/memory/review", params={"scope": "user"}).json()
    assert readback["candidates"] == []
    assert readback["lastRun"]["status"] == "failed"


def test_suggest_accept_is_the_only_path_into_memory_and_runtime_prompt(
    memory_review_dashboard: DashboardMemoryReviewHarness,
) -> None:
    env = memory_review_dashboard
    scope, _root = env.composition.resolve_scope("user", "")
    env.sources.append(_source(scope))
    configured = env.configure("suggest_only")
    result = env.run(revision=configured["revision"])
    assert result.status_code == 200, result.text
    snapshot = result.json()
    assert len(env.provider_calls) == 1
    assert len(snapshot["candidates"]) == 1
    candidate = snapshot["candidates"][0]
    assert "sourceReferences" not in candidate
    assert "scopeKey" not in candidate

    before = env.client.get("/api/app/agent/memory", params={"scope": "user"}).json()
    before_observe = dashboard_host.AGENT_GATEWAY.turns.runtime_observe()
    before_prompt = context_assembly.message_with_runtime_context(dashboard_host.AGENT_GATEWAY.turns.runtime_planner.projection,   # noqa: SLF001
        "continue",
        before_observe,
    )
    assert before["count"] == 0
    assert candidate["proposedText"] not in before_prompt

    accepted = env.client.post(
        f"/api/app/agent/memory/review/candidates/{candidate['candidateId']}/accept",
        json={"expectedRevision": snapshot["revision"]},
    )
    assert accepted.status_code == 200, accepted.text
    listed = env.client.get("/api/app/agent/memory", params={"scope": "user"}).json()
    assert listed["count"] == 1
    assert listed["memories"][0]["source"] == "consolidation_review"
    assert listed["memories"][0]["text"] == candidate["proposedText"]
    observe = dashboard_host.AGENT_GATEWAY.turns.runtime_observe()
    prompt = context_assembly.message_with_runtime_context(dashboard_host.AGENT_GATEWAY.turns.runtime_planner.projection,   # noqa: SLF001
        "continue",
        observe,
    )
    assert candidate["proposedText"] in prompt


def test_accept_duplicate_projects_only_a_boolean_and_reuses_foreign_user_memory(
    memory_review_dashboard: DashboardMemoryReviewHarness,
) -> None:
    env = memory_review_dashboard
    scope, _root = env.composition.resolve_scope("user", "")
    env.sources.append(_source(scope))
    configured = env.configure("suggest_only")
    proposed = env.run(revision=configured["revision"]).json()
    candidate = proposed["candidates"][0]
    created = env.client.post(
        "/api/app/agent/memory",
        json={"scope": "user", "kind": candidate["kind"], "text": candidate["proposedText"]},
    )
    assert created.status_code == 200, created.text
    accepted = env.client.post(
        f"/api/app/agent/memory/review/candidates/{candidate['candidateId']}/accept",
        json={"expectedRevision": proposed["revision"]},
    )
    assert accepted.status_code == 200, accepted.text
    card = accepted.json()["candidates"][0]
    assert card["acceptedAsDuplicate"] is True
    assert "memoryId" not in card
    assert "acceptedText" not in card
    memories = env.client.get("/api/app/agent/memory", params={"scope": "user"}).json()["memories"]
    assert len(memories) == 1
    assert memories[0]["memoryId"] == created.json()["memory"]["memoryId"]


@pytest.mark.parametrize("legacy_action", ["delete", "clear"])
def test_legacy_memory_removal_immediately_reconciles_review_state(
    legacy_action: str,
    memory_review_dashboard: DashboardMemoryReviewHarness,
) -> None:
    env = memory_review_dashboard
    scope, _root = env.composition.resolve_scope("user", "")
    env.sources[:] = [_source(scope)]
    configured = env.configure("suggest_only")
    proposed = env.run(revision=configured["revision"]).json()
    candidate = proposed["candidates"][0]
    accepted_response = env.client.post(
        f"/api/app/agent/memory/review/candidates/{candidate['candidateId']}/accept",
        json={"expectedRevision": proposed["revision"]},
    )
    assert accepted_response.status_code == 200, accepted_response.text
    accepted = accepted_response.json()
    assert accepted["candidates"][0]["state"] == "accepted"
    memories = env.client.get("/api/app/agent/memory", params={"scope": "user"}).json()["memories"]
    assert len(memories) == 1

    if legacy_action == "delete":
        response = env.client.request(
            "DELETE",
            f"/api/app/agent/memory/{memories[0]['memoryId']}",
            json={"reason": "explicit user removal"},
        )
    else:
        response = env.client.post(
            "/api/app/agent/memory/clear",
            json={"scope": "user", "reason": "explicit user clear"},
        )
    assert response.status_code == 200, response.text
    readback = env.client.get("/api/app/agent/memory/review", params={"scope": "user"}).json()
    assert readback["candidates"][0]["state"] != "accepted"
    assert any(event_type == "agentMemoryReview" for event_type, _payload in env.events)


@pytest.mark.parametrize("action", ["reject", "defer"])
def test_reject_and_defer_never_enter_memory(
    action: str,
    memory_review_dashboard: DashboardMemoryReviewHarness,
) -> None:
    env = memory_review_dashboard
    scope, _root = env.composition.resolve_scope("user", "")
    env.sources.append(_source(scope))
    configured = env.configure("suggest_only")
    snapshot = env.run(revision=configured["revision"]).json()
    candidate = snapshot["candidates"][0]
    response = env.client.post(
        f"/api/app/agent/memory/review/candidates/{candidate['candidateId']}/{action}",
        json={"expectedRevision": snapshot["revision"]},
    )
    assert response.status_code == 200, response.text
    assert env.client.get("/api/app/agent/memory", params={"scope": "user"}).json()["count"] == 0
    prompt = context_assembly.message_with_runtime_context(dashboard_host.AGENT_GATEWAY.turns.runtime_planner.projection,   # noqa: SLF001
        "continue",
        dashboard_host.AGENT_GATEWAY.turns.runtime_observe(),
    )
    assert candidate["proposedText"] not in prompt


def _make_project_candidate(env: DashboardMemoryReviewHarness) -> tuple[dict[str, Any], dict[str, Any]]:
    scope, canonical = env.composition.resolve_scope("project", str(env.project))
    env.sources[:] = [_source(scope, source_id="project-chat")]
    configured = env.configure(
        "suggest_only",
        scope="project",
        project_root=canonical,
    )
    result = env.run(
        revision=configured["revision"],
        scope="project",
        project_root=canonical,
    )
    assert result.status_code == 200, result.text
    snapshot = result.json()
    return snapshot, snapshot["candidates"][0]


@pytest.mark.parametrize("action", ["accept", "reject", "defer", "erase"])
def test_every_project_candidate_action_requires_exact_root(
    action: str,
    memory_review_dashboard: DashboardMemoryReviewHarness,
) -> None:
    env = memory_review_dashboard
    snapshot, candidate = _make_project_candidate(env)
    route = f"/api/app/agent/memory/review/candidates/{candidate['candidateId']}/{action}"

    missing = env.client.post(route, json={"expectedRevision": snapshot["revision"]})
    assert missing.status_code == 400
    wrong = env.client.post(
        route,
        json={
            "expectedRevision": snapshot["revision"],
            "projectRoot": str(env.other_project),
        },
    )
    assert wrong.status_code == 400
    unchanged = env.client.get(
        "/api/app/agent/memory/review",
        params={"scope": "project", "projectRoot": str(env.project)},
    ).json()
    assert unchanged["revision"] == snapshot["revision"]

    accepted = env.client.post(
        route,
        json={
            "expectedRevision": snapshot["revision"],
            "projectRoot": str(env.project),
        },
    )
    assert accepted.status_code == 200, accepted.text


def test_project_erase_retry_after_candidate_rewrite_keeps_exact_scope(
    memory_review_dashboard: DashboardMemoryReviewHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = memory_review_dashboard
    assert env.host is not None
    proposed, candidate = _make_project_candidate(env)
    route = f"/api/app/agent/memory/review/candidates/{candidate['candidateId']}"
    accepted_response = env.client.post(
        route + "/accept",
        json={
            "expectedRevision": proposed["revision"],
            "projectRoot": str(env.project),
        },
    )
    assert accepted_response.status_code == 200, accepted_response.text
    accepted = accepted_response.json()
    original_finish = env.host.service.review_store.finish_erase
    failed_once = False

    def fail_after_candidate_rewrite(candidate_id: str) -> dict[str, Any]:
        nonlocal failed_once
        if not failed_once:
            failed_once = True
            raise OSError("simulated finish marker failure")
        return original_finish(candidate_id)

    monkeypatch.setattr(
        env.host.service.review_store,
        "finish_erase",
        fail_after_candidate_rewrite,
    )
    first = env.client.post(
        route + "/erase",
        json={
            "expectedRevision": accepted["revision"],
            "projectRoot": str(env.project),
        },
    )
    assert first.status_code == 500
    assert env.host.service.review_store.get(candidate["candidateId"]) is None
    assert env.host.service.review_store.get_erase_intent(candidate["candidateId"]) is not None

    wrong_scope = env.client.post(
        route + "/erase",
        json={
            "expectedRevision": accepted["revision"],
            "projectRoot": str(env.other_project),
        },
    )
    assert wrong_scope.status_code == 400
    retried = env.client.post(
        route + "/erase",
        json={
            "expectedRevision": accepted["revision"],
            "projectRoot": str(env.project),
        },
    )
    assert retried.status_code == 200, retried.text
    assert retried.json()["candidates"] == []
    wrong_after_completion = env.client.post(
        route + "/erase",
        json={
            "expectedRevision": retried.json()["revision"],
            "projectRoot": str(env.other_project),
        },
    )
    assert wrong_after_completion.status_code == 400
    idempotent_retry = env.client.post(
        route + "/erase",
        json={
            "expectedRevision": retried.json()["revision"],
            "projectRoot": str(env.project),
        },
    )
    assert idempotent_retry.status_code == 200, idempotent_retry.text
    assert idempotent_retry.json()["revision"] == retried.json()["revision"]
    memories = env.client.get(
        "/api/app/agent/memory",
        params={"projectRoot": str(env.project)},
    ).json()
    assert memories["count"] == 0


def test_project_undo_also_requires_exact_root(
    memory_review_dashboard: DashboardMemoryReviewHarness,
) -> None:
    env = memory_review_dashboard
    snapshot, candidate = _make_project_candidate(env)
    route = f"/api/app/agent/memory/review/candidates/{candidate['candidateId']}"
    accepted = env.client.post(
        route + "/accept",
        json={"expectedRevision": snapshot["revision"], "projectRoot": str(env.project)},
    )
    assert accepted.status_code == 200, accepted.text
    accepted_snapshot = accepted.json()

    missing = env.client.post(
        route + "/undo",
        json={"expectedRevision": accepted_snapshot["revision"]},
    )
    assert missing.status_code == 400
    wrong = env.client.post(
        route + "/undo",
        json={
            "expectedRevision": accepted_snapshot["revision"],
            "projectRoot": str(env.other_project),
        },
    )
    assert wrong.status_code == 400
    undone = env.client.post(
        route + "/undo",
        json={
            "expectedRevision": accepted_snapshot["revision"],
            "projectRoot": str(env.project),
        },
    )
    assert undone.status_code == 200, undone.text


def test_memory_review_events_are_signal_only(
    memory_review_dashboard: DashboardMemoryReviewHarness,
) -> None:
    env = memory_review_dashboard
    scope, _root = env.composition.resolve_scope("user", "")
    env.sources.append(_source(scope))
    configured = env.configure("suggest_only")
    env.run(revision=configured["revision"])
    review_events = [payload for event_type, payload in env.events if event_type == "agentMemoryReview"]
    assert review_events
    assert all(payload == {"changed": True} for payload in review_events)
    serialized = json.dumps(review_events, ensure_ascii=False)
    for private_key in ("candidate", "source", "revision", "proposedText"):
        assert private_key not in serialized


def test_provider_secret_and_machine_path_never_reach_snapshot_or_audit(
    memory_review_dashboard: DashboardMemoryReviewHarness,
) -> None:
    env = memory_review_dashboard
    unsafe_path = "C:\\Users\\Private\\hidden-model"
    env.settings["value"] = _settings(model=unsafe_path, api_key="credential-must-not-persist")
    rejected = env.client.post(
        "/api/app/agent/memory/review/config",
        json={"mode": "suggest_only", "scope": "user", "expectedRevision": 0},
    )
    assert rejected.status_code == 400
    snapshot = env.client.get("/api/app/agent/memory/review", params={"scope": "user"}).json()
    serialized = json.dumps(snapshot, ensure_ascii=False) + env.review_files_text()
    assert "credential-must-not-persist" not in serialized
    assert unsafe_path not in serialized
    assert snapshot["model"] == ""
    assert snapshot["provider"] == ""

    env.settings["value"] = _settings(api_key="credential-must-not-persist")
    scope, _root = env.composition.resolve_scope("user", "")
    raw_token = "token=dashboard-private-token-114514"
    raw_source_path = "C:\\Users\\Private\\source.txt"
    env.sources.append(
        _source(
            scope,
            text=f"Please remember concise answers; {raw_token} is stored at {raw_source_path}",
        )
    )
    configured = env.configure("suggest_only")
    completed = env.run(revision=configured["revision"])
    assert completed.status_code == 200, completed.text
    provider_payload = json.dumps(env.provider_calls[0]["payload"], ensure_ascii=False)
    durable_and_api = (
        json.dumps(completed.json(), ensure_ascii=False)
        + env.review_files_text()
    )
    for private_value in ("dashboard-private-token-114514", raw_source_path, "credential-must-not-persist"):
        assert private_value not in provider_payload
        assert private_value not in durable_and_api


def test_unreachable_preflight_and_timeout_never_commit_candidates(
    memory_review_dashboard: DashboardMemoryReviewHarness,
) -> None:
    env = memory_review_dashboard
    scope, _root = env.composition.resolve_scope("user", "")
    env.sources.append(_source(scope))

    async def no_wait(_seconds: float) -> None:
        return None

    env.settings["value"] = _settings(
        provider="ollama",
        model="local-review",
        api_key="",
        base_url="http://127.0.0.1:11434/v1",
    )
    budget = RuntimeLaneBudget()
    unreachable_runtime = MemoryReviewRuntimeCoordinator(
        lane_budget=budget,
        preflight=ProviderPreflightCache(lambda _provider, _url: False),
        sleep=no_wait,
        provider_timeout_seconds=0.1,
    )
    env.client.close()
    env.composition = build_memory_review_composition(
        replace(env.ports, lane_budget=budget, build_runtime=lambda *_args: unreachable_runtime)
    )
    env.host = env.composition.host
    assert env.host.runtime is unreachable_runtime
    isolated_app = FastAPI()
    isolated_app.include_router(build_reflection_router(env.composition))
    env.client = TestClient(isolated_app)
    configured = env.configure("suggest_only")
    unreachable = env.run(revision=configured["revision"])
    assert unreachable.status_code == 503
    assert env.provider_calls == []
    snapshot = env.client.get("/api/app/agent/memory/review", params={"scope": "user"}).json()
    assert snapshot["candidates"] == []

    # Reset the isolated store and exercise the watchdog/late-result boundary.
    configure_paths(dashboard_host.AGENT_GATEWAY,
        env.root / "gateway-timeout.json",
        env.root / "gateway-timeout-audit",
    )
    env.settings["value"] = _settings()
    slow_budget = RuntimeLaneBudget()
    timeout_runtime = MemoryReviewRuntimeCoordinator(
        lane_budget=slow_budget,
        preflight=ProviderPreflightCache(lambda _provider, _url: True),
        sleep=no_wait,
        provider_timeout_seconds=0.01,
    )
    env.client.close()
    env.composition = build_memory_review_composition(
        replace(env.ports, lane_budget=slow_budget, build_runtime=lambda *_args: timeout_runtime)
    )
    env.host = env.composition.host
    assert env.host.runtime is timeout_runtime
    isolated_app = FastAPI()
    isolated_app.include_router(build_reflection_router(env.composition))
    env.client = TestClient(isolated_app)

    def slow_provider(_settings: Settings, payload: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        time.sleep(0.05)
        return _candidate_result(payload, text="A late candidate must not commit.")

    env.provider["call"] = slow_provider
    configured = env.configure("suggest_only")
    timed_out = env.run(revision=configured["revision"])
    assert timed_out.status_code == 503
    time.sleep(0.08)
    snapshot = env.client.get("/api/app/agent/memory/review", params={"scope": "user"}).json()
    assert snapshot["candidates"] == []


def test_schema_failure_is_non_consuming_and_cannot_hot_loop(
    memory_review_dashboard: DashboardMemoryReviewHarness,
) -> None:
    env = memory_review_dashboard
    scope, _root = env.composition.resolve_scope("user", "")
    env.sources.append(_source(scope))

    def invalid_schema(
        _settings: Settings,
        payload: dict[str, Any],
        **_kwargs: Any,
    ) -> dict[str, Any]:
        result = _candidate_result(payload)
        result["candidates"][0]["providerOwnedConflict"] = "not-authoritative"
        return result

    env.provider["call"] = invalid_schema
    configured = env.configure("bounded_background")
    response = env.run(revision=configured["revision"])
    assert response.status_code == 502
    snapshot = env.client.get("/api/app/agent/memory/review", params={"scope": "user"}).json()
    assert snapshot["candidates"] == []
    assert snapshot["lastRun"]["status"] == "skipped"
    assert snapshot["lastRun"]["nonConsuming"] is True
    assert snapshot["lastRun"]["deferredReason"] == "schema"
    assert snapshot["lastRun"]["nextRetryAt"]
    due = env.host.service.due_background() if env.host is not None else {}
    assert due["due"] is False
    assert due["reason"] == "deferred_pending"


def test_source_edit_during_provider_call_rejects_stale_output(
    memory_review_dashboard: DashboardMemoryReviewHarness,
) -> None:
    env = memory_review_dashboard
    scope, _root = env.composition.resolve_scope("user", "")
    env.sources[:] = [_source(scope, revision="1", text="Please remember concise replies.")]

    def edit_source_before_return(
        _settings: Settings,
        payload: dict[str, Any],
        **_kwargs: Any,
    ) -> dict[str, Any]:
        result = _candidate_result(payload, text="I prefer concise replies.")
        env.sources[:] = [_source(scope, revision="2", text="Please remember detailed replies.")]
        return result

    env.provider["call"] = edit_source_before_return
    configured = env.configure("suggest_only")
    response = env.run(revision=configured["revision"])
    assert response.status_code == 503
    snapshot = env.client.get("/api/app/agent/memory/review", params={"scope": "user"}).json()
    assert snapshot["candidates"] == []
    assert snapshot["runStatus"]["state"] == "failed"


def test_source_commit_critical_section_blocks_every_source_writer_until_commit(
    memory_review_dashboard: DashboardMemoryReviewHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = memory_review_dashboard
    assert env.host is not None
    scope, _root = env.composition.resolve_scope("user", "")
    env.sources[:] = [_source(scope)]
    configured = env.configure("suggest_only")
    commit_entered = threading.Event()
    release_commit = threading.Event()
    original_finish = env.host.service.finish_provider_run
    acquired: set[str] = set()
    writer_threads: list[threading.Thread] = []

    def blocked_finish(*args: Any, **kwargs: Any) -> dict[str, Any]:
        commit_entered.set()
        release_commit.wait(timeout=2)
        return original_finish(*args, **kwargs)

    monkeypatch.setattr(env.host.service, "finish_provider_run", blocked_finish)

    def source_writer(name: str, lock: Any) -> None:
        with lock:
            acquired.add(name)

    async def scenario() -> None:
        task = asyncio.create_task(
            env.host.execute(
                scope_name="user",
                project_root="",
                expected_revision=configured["revision"],
                lane="interactive",
            )
        )
        assert await asyncio.to_thread(commit_entered.wait, 1)
        for name, lock in (
            ("gateway", dashboard_host.AGENT_GATEWAY._lock),
            ("chat", transcripts.CHAT_TRANSCRIPTS_LOCK),
            ("task", dashboard_host.SUB_AGENT_COLLABORATION.source_commit_lock()),
            ("audit", dashboard_host.AGENT_GATEWAY._audit_append_lock),
        ):
            writer = threading.Thread(target=source_writer, args=(name, lock), daemon=True)
            writer_threads.append(writer)
            writer.start()
        await asyncio.sleep(0.05)
        assert acquired == set()
        release_commit.set()
        result = await asyncio.wait_for(task, timeout=2)
        assert result["runStatus"]["state"] == "completed"
        for writer in writer_threads:
            writer.join(timeout=1)
        assert acquired == {"gateway", "chat", "task", "audit"}

    asyncio.run(scenario())


@pytest.mark.parametrize("lane", ["provider", "local", "accept"])
def test_chat_delete_contends_with_each_real_review_commit(memory_review_dashboard, monkeypatch, lane):
    env = memory_review_dashboard
    gateway = dashboard_host.AGENT_GATEWAY
    monkeypatch.setenv("VRCFORGE_USER_DATA_DIR", str(env.root))
    scope, _ = env.composition.resolve_scope("user", "")
    chat_lock = transcripts.CHAT_TRANSCRIPTS_LOCK
    store = gateway.runtime_sessions._ports.native_history_store
    store.save("discarded", {"binding": "fixture", "messages": []}, {})
    chat = {"id": "review-source", "items": [
        {"id": "u", "type": "user", "text": "Please remember that I prefer concise answers."},
        {"id": "a", "type": "agent", "response": {"plan": {"summary": "Understood.", "planner": "runtime", "shellNeeded": False}}},
    ]}
    receipt, _, _ = transcripts.write_chat_transcripts_storage(ChatTranscriptsRequest(chats=[chat]))
    collect = dashboard_host.MEMORY_REVIEW.adapter.collect_sources
    monkeypatch.setattr(env.host, "_collect_sources", collect)
    assert len(collect(scope, "").sources) == 1

    def provider(_settings, payload, **_kwargs):
        assert not chat_lock._is_owned() and not gateway._lock._is_owned()
        if lane != "local":
            return _candidate_result(payload)
        if payload["phase"] == "extract":
            return {"summary": "User prefers concise answers."}
        return {"summary": "Concise answers.", "sourceIds": [row["sourceId"] for row in payload["input"]["sources"]]}

    env.provider["call"] = provider
    state = env.configure("auto_safe" if lane == "local" else "suggest_only")
    if lane != "provider":
        seed = env.run(revision=state["revision"])
        assert seed.status_code == 200, seed.text
        state = seed.json()
    if lane == "local":
        assert env.host._automatic_pipeline.read(scope)["sources"]
        transcripts.write_chat_transcripts_storage(ChatTranscriptsRequest(chats=[], sourceRevisions=receipt["sourceRevisions"]))

    fresh = threading.Event()
    contended = threading.Event()
    deleted = []
    # Only the deletion path looks up this lock dynamically. The composition
    # and source adapter already own the same underlying chat mutex.
    class DeleteLock:
        def __enter__(self):
            if not chat_lock.acquire(blocking=False):
                contended.set()
                assert chat_lock.acquire(timeout=3)

        def __exit__(self, *_exc):
            chat_lock.release()

    def inventory(current_scope, root):
        result = collect(current_scope, root)
        if gateway._lock._is_owned():
            assert chat_lock._is_owned()
            assert len(result.sources) == (0 if lane == "local" else 1)
            fresh.set()
            assert contended.wait(3)
        return result

    def discard():
        if fresh.wait(3):
            deleted.append(asyncio.run(chat_routes.app_delete_agent_chat("discarded")))

    monkeypatch.setattr(env.host, "_collect_sources", inventory)
    monkeypatch.setattr(transcripts, "CHAT_TRANSCRIPTS_LOCK", DeleteLock())
    remover = threading.Thread(target=discard, daemon=True)
    remover.start()
    if lane == "accept":
        candidate = state["candidates"][0]
        response = env.client.post(f"/api/app/agent/memory/review/candidates/{candidate['candidateId']}/accept",
                                   json={"expectedRevision": state["revision"]})
    else:
        response = env.run(revision=state["revision"])
    remover.join(5)
    assert not remover.is_alive()
    assert response.status_code == 200, response.text
    assert deleted == [{"ok": True, "removed": True}] and store.load("discarded") is None
    if lane == "provider":
        assert len(env.host.service.review_store.snapshot()["candidates"]) == 1
    elif lane == "local":
        assert len(env.provider_calls) == 2 and env.host._automatic_pipeline.read(scope)["sources"] == []
    else:
        assert env.host.service.accepted_store.list_active()[0]["text"] == candidate["proposedText"]


def test_cancelled_provider_run_is_immediately_terminal(
    memory_review_dashboard: DashboardMemoryReviewHarness,
) -> None:
    env = memory_review_dashboard
    assert env.host is not None
    scope, _root = env.composition.resolve_scope("user", "")
    env.sources[:] = [_source(scope)]
    configured = env.configure("suggest_only")
    started = threading.Event()
    release = threading.Event()

    def blocked_provider(
        _settings: Settings,
        payload: dict[str, Any],
        **_kwargs: Any,
    ) -> dict[str, Any]:
        started.set()
        release.wait(timeout=2)
        return _candidate_result(payload)

    env.provider["call"] = blocked_provider

    async def scenario() -> None:
        task = asyncio.create_task(
            env.host.execute(
                scope_name="user",
                project_root="",
                expected_revision=configured["revision"],
                lane="interactive",
            )
        )
        assert await asyncio.to_thread(started.wait, 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        snapshot = env.host.snapshot(requested_project_root="")
        assert snapshot["runStatus"]["state"] == "cancelled"
        assert snapshot["candidates"] == []
        release.set()
        for _ in range(50):
            if env.host.runtime.snapshot()["drainingWorkers"] == 0:
                break
            await asyncio.sleep(0.01)

    asyncio.run(scenario())


def test_cancellation_after_durable_commit_starts_cannot_race_terminal_state(
    memory_review_dashboard: DashboardMemoryReviewHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = memory_review_dashboard
    assert env.host is not None
    scope, _root = env.composition.resolve_scope("user", "")
    env.sources[:] = [_source(scope)]
    configured = env.configure("suggest_only")
    commit_started = threading.Event()
    release_commit = threading.Event()
    original_finish = env.host.service.finish_provider_run

    def blocked_finish(*args: Any, **kwargs: Any) -> dict[str, Any]:
        commit_started.set()
        release_commit.wait(timeout=2)
        return original_finish(*args, **kwargs)

    monkeypatch.setattr(env.host.service, "finish_provider_run", blocked_finish)

    async def scenario() -> None:
        task = asyncio.create_task(
            env.host.execute(
                scope_name="user",
                project_root="",
                expected_revision=configured["revision"],
                lane="interactive",
            )
        )
        assert await asyncio.to_thread(commit_started.wait, 1)
        task.cancel()
        await asyncio.sleep(0)
        assert task.done() is False
        release_commit.set()
        result = await task
        assert result["runStatus"]["state"] == "completed"
        assert len(result["candidates"]) == 1

    asyncio.run(scenario())


def test_explicit_cancel_drains_late_provider_without_candidate_commit(
    memory_review_dashboard: DashboardMemoryReviewHarness,
) -> None:
    env = memory_review_dashboard
    assert env.host is not None
    scope, _root = env.composition.resolve_scope("user", "")
    env.sources[:] = [_source(scope)]
    configured = env.configure("suggest_only")
    started = threading.Event()
    release = threading.Event()

    def blocked_provider(
        _settings: Settings,
        payload: dict[str, Any],
        **_kwargs: Any,
    ) -> dict[str, Any]:
        started.set()
        release.wait(timeout=2)
        return _candidate_result(payload)

    env.provider["call"] = blocked_provider

    async def scenario() -> None:
        task = asyncio.create_task(
            env.host.execute(
                scope_name="user",
                project_root="",
                expected_revision=configured["revision"],
                lane="interactive",
            )
        )
        assert await asyncio.to_thread(started.wait, 1)
        running = env.host.snapshot(requested_project_root="")
        run_id = running["lastRun"]["runId"]
        cancelled = await env.host.cancel(MemoryReviewCancelRequest(runId=run_id))
        assert cancelled["lastRun"]["status"] == "cancelled"
        assert cancelled["candidates"] == []
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        await asyncio.sleep(0.05)
        final = env.host.snapshot(requested_project_root="")
        assert final["lastRun"]["status"] == "cancelled"
        assert final["candidates"] == []

    asyncio.run(scenario())


def test_config_change_while_provider_is_in_flight_cannot_commit_candidates(
    memory_review_dashboard: DashboardMemoryReviewHarness,
) -> None:
    env = memory_review_dashboard
    assert env.host is not None
    scope, _root = env.composition.resolve_scope("user", "")
    env.sources[:] = [_source(scope)]
    configured = env.configure("suggest_only")
    started = threading.Event()
    release = threading.Event()

    def blocked_provider(
        _settings: Settings,
        payload: dict[str, Any],
        **_kwargs: Any,
    ) -> dict[str, Any]:
        started.set()
        release.wait(timeout=2)
        return _candidate_result(payload)

    env.provider["call"] = blocked_provider

    async def scenario() -> None:
        task = asyncio.create_task(
            env.host.execute(
                scope_name="user",
                project_root="",
                expected_revision=configured["revision"],
                lane="interactive",
            )
        )
        assert await asyncio.to_thread(started.wait, 1)
        current = env.host.snapshot(requested_project_root="")
        disabled = await env.host.update_config(
            MemoryReviewConfigRequest(
                mode="off",
                scope="user",
                expectedRevision=current["revision"],
            )
        )
        assert disabled["mode"] == "off"
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        final = env.host.snapshot(requested_project_root="")
        assert final["mode"] == "off"
        assert final["candidates"] == []
        assert final["lastRun"]["status"] == "cancelled"

    asyncio.run(scenario())


def test_switching_to_off_during_retry_prevents_every_later_provider_call(
    memory_review_dashboard: DashboardMemoryReviewHarness,
) -> None:
    env = memory_review_dashboard
    assert env.host is not None
    scope, _root = env.composition.resolve_scope("user", "")
    env.sources[:] = [_source(scope)]
    configured = env.configure("suggest_only")
    retry_waiting = threading.Event()
    release_retry = threading.Event()
    calls = {"count": 0}

    class RetryableProviderError(RuntimeError):
        status_code = 500

    def fail_first_attempt(
        _settings: Settings,
        _payload: dict[str, Any],
        **_kwargs: Any,
    ) -> dict[str, Any]:
        calls["count"] += 1
        raise RetryableProviderError("bounded provider failure")

    async def blocked_retry(_seconds: float) -> None:
        retry_waiting.set()
        await asyncio.to_thread(release_retry.wait, 2)

    env.provider["call"] = fail_first_attempt
    env.host.runtime._sleep = blocked_retry  # noqa: SLF001

    async def scenario() -> None:
        task = asyncio.create_task(
            env.host.execute(
                scope_name="user",
                project_root="",
                expected_revision=configured["revision"],
                lane="interactive",
            )
        )
        assert await asyncio.to_thread(retry_waiting.wait, 1)
        current = env.host.snapshot(requested_project_root="")
        disabled = await env.host.update_config(
            MemoryReviewConfigRequest(
                mode="off",
                scope="user",
                expectedRevision=current["revision"],
            )
        )
        assert disabled["mode"] == "off"
        release_retry.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert calls["count"] == 1
        final = env.host.snapshot(requested_project_root="")
        assert final["mode"] == "off"
        assert final["candidates"] == []

    asyncio.run(scenario())


def test_project_read_lease_wraps_only_scan_and_commit_not_provider_wait(
    memory_review_dashboard: DashboardMemoryReviewHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = memory_review_dashboard
    assert env.host is not None
    scope, _root = env.composition.resolve_scope(
        "project",
        str(env.project),
    )
    env.sources[:] = [_source(scope)]
    configured = env.configure(
        "bounded_background",
        scope="project",
        project_root=str(env.project),
    )
    provider_started = threading.Event()
    provider_release = threading.Event()
    events: list[tuple[str, str]] = []
    acquire = dashboard_host.AGENT_GATEWAY.approval_transactions.try_acquire_background_project_read
    release = dashboard_host.AGENT_GATEWAY.approval_transactions.release_background_project_read

    def tracked_acquire(token: str) -> bool:
        events.append(("acquire", token))
        return acquire(token)

    def tracked_release(token: str) -> bool:
        events.append(("release", token))
        return release(token)

    monkeypatch.setattr(env.host, "_acquire_background_lease", tracked_acquire)
    monkeypatch.setattr(env.host, "_release_background_lease", tracked_release)

    def blocked_provider(
        _settings: Settings,
        payload: dict[str, Any],
        **_kwargs: Any,
    ) -> dict[str, Any]:
        provider_started.set()
        provider_release.wait(timeout=2)
        return _candidate_result(payload)

    env.provider["call"] = blocked_provider

    async def scenario() -> None:
        generation = env.host._idle_gate.try_acquire(lambda: "", lambda: None)  # noqa: SLF001
        assert generation is not None
        try:
            task = asyncio.create_task(
                env.host.execute(
                    scope_name="project",
                    project_root=str(env.project),
                    expected_revision=configured["revision"],
                    lane="background",
                    background_generation=generation,
                )
            )
            assert await asyncio.to_thread(provider_started.wait, 1)
            assert [event for event, _token in events] == ["acquire", "release"]
            assert dashboard_host.AGENT_GATEWAY._background_project_read_leases == set()
            provider_release.set()
            result = await task
            assert result["runStatus"]["state"] == "completed"
            assert [event for event, _token in events] == ["acquire", "release", "acquire", "release"]
            assert events[0][1].startswith("memory-review-scan:")
            assert events[2][1].startswith("memory-review-commit:")
            assert dashboard_host.AGENT_GATEWAY._background_project_read_leases == set()
        finally:
            env.host._idle_gate.release(generation)  # noqa: SLF001

    asyncio.run(scenario())


def test_paid_project_commit_lease_failure_preserves_usage_and_persists_no_candidate(
    memory_review_dashboard: DashboardMemoryReviewHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = memory_review_dashboard
    assert env.host is not None
    scope, _root = env.composition.resolve_scope(
        "project",
        str(env.project),
    )
    env.sources[:] = [_source(scope)]
    configured = env.configure(
        "bounded_background",
        scope="project",
        project_root=str(env.project),
    )
    calls = {"acquire": 0}

    def acquire_once(_token: str) -> bool:
        calls["acquire"] += 1
        return calls["acquire"] == 1

    monkeypatch.setattr(env.host, "_acquire_background_lease", acquire_once)
    monkeypatch.setattr(env.host, "_release_background_lease", lambda _token: True)

    async def scenario() -> None:
        generation = env.host._idle_gate.try_acquire(lambda: "", lambda: None)  # noqa: SLF001
        assert generation is not None
        try:
            with pytest.raises(Exception) as failure:
                await env.host.execute(
                    scope_name="project",
                    project_root=str(env.project),
                    expected_revision=configured["revision"],
                    lane="background",
                    background_generation=generation,
                )
            assert getattr(failure.value, "status_code", 0) == 409
            final = env.host.snapshot(requested_project_root=str(env.project))
            assert final["candidates"] == []
            assert final["lastRun"]["status"] == "failed"
            assert final["lastRun"]["nonConsuming"] is False
            assert final["lastRun"]["deferredReason"] == ""
            assert final["lastRun"]["failureClass"] == "capacity"
            assert final["lastRun"]["usage"]["inputTokens"] == 17
            assert final["lastRun"]["usage"]["outputTokens"] == 5
            assert final["lastRun"]["usage"]["attempts"] == 1
            audit_rows = [
                json.loads(line)
                for line in (
                    env.root / "gateway-audit" / "memory-review" / "memory-review-audit.jsonl"
                ).read_text(encoding="utf-8").splitlines()
            ]
            finished = [row for row in audit_rows if row.get("event") == "review_run_finished"][-1]
            assert finished["failureClass"] == "capacity"
            assert finished["usage"]["inputTokens"] == 17
            assert finished["usage"]["outputTokens"] == 5
        finally:
            env.host._idle_gate.release(generation)  # noqa: SLF001

    asyncio.run(scenario())


def test_missing_project_exposes_only_erase_handle_and_permanent_erase_still_works(
    memory_review_dashboard: DashboardMemoryReviewHarness,
) -> None:
    env = memory_review_dashboard
    scope, _root = env.composition.resolve_scope(
        "project",
        str(env.project),
    )
    env.sources[:] = [_source(scope, text="Project-only candidate prose must stay hidden.")]
    configured = env.configure(
        "suggest_only",
        scope="project",
        project_root=str(env.project),
    )
    generated = env.run(
        revision=configured["revision"],
        scope="project",
        project_root=str(env.project),
    )
    assert generated.status_code == 200, generated.text
    candidate_id = generated.json()["candidates"][0]["candidateId"]
    missing_live_root = env.client.get(
        "/api/app/agent/memory/review",
        params={"scope": "project"},
    )
    assert missing_live_root.status_code == 400
    live_erase_without_root = env.client.post(
        f"/api/app/agent/memory/review/candidates/{candidate_id}/erase",
        json={"expectedRevision": generated.json()["revision"]},
    )
    assert live_erase_without_root.status_code == 400
    env.project.rmdir()

    wrong_missing = env.client.get(
        "/api/app/agent/memory/review",
        params={
            "scope": "project",
            "projectRoot": str(env.unauthorized_project / "different-missing-root"),
        },
    )
    assert wrong_missing.status_code == 400
    wrong_live = env.client.get(
        "/api/app/agent/memory/review",
        params={"scope": "project", "projectRoot": str(env.unauthorized_project)},
    )
    assert wrong_live.status_code == 400

    unavailable = env.client.get(
        "/api/app/agent/memory/review",
        params={"scope": "project", "projectRoot": str(env.project)},
    )
    assert unavailable.status_code == 200, unavailable.text
    snapshot = unavailable.json()
    assert snapshot["configuredProjectMatches"] is False
    assert snapshot["unreadCount"] == 0
    assert snapshot["candidates"] == [
        {
            "candidateId": candidate_id,
            "scope": "project",
            "kind": "unavailable",
            "proposedText": "",
            "state": "proposed",
            "policyVersion": snapshot["policyVersion"],
            "evidenceCount": 0,
            "unread": False,
            "eraseOnly": True,
            "conflictCount": 0,
            "conflictExplanation": "none",
        }
    ]
    assert "Project-only candidate prose" not in unavailable.text
    implicit_recovery = env.client.get(
        "/api/app/agent/memory/review",
        params={"scope": "project"},
    )
    assert implicit_recovery.status_code == 200
    assert implicit_recovery.json()["candidates"] == snapshot["candidates"]

    reject = env.client.post(
        f"/api/app/agent/memory/review/candidates/{candidate_id}/reject",
        json={"expectedRevision": snapshot["revision"]},
    )
    assert reject.status_code == 400
    erased = env.client.post(
        f"/api/app/agent/memory/review/candidates/{candidate_id}/erase",
        json={
            "expectedRevision": snapshot["revision"],
            "projectRoot": str(env.project),
        },
    )
    assert erased.status_code == 200, erased.text
    assert erased.json()["candidates"] == []
    assert "Project-only candidate prose" not in env.review_files_text()


@pytest.mark.parametrize("review_mode", ["bounded_background", "auto_safe"])
def test_background_due_scope_and_blocker_are_backend_authoritative(
    memory_review_dashboard: DashboardMemoryReviewHarness,
    monkeypatch: pytest.MonkeyPatch,
    review_mode: str,
) -> None:
    env = memory_review_dashboard
    assert env.host is not None
    host = env.host
    configured = env.configure(
        review_mode,
        scope="project",
        project_root=str(env.project),
    )
    assert configured["mode"] == review_mode
    due = host.service.due_background(
        authorized_project_roots=[str(env.project)]
    )
    assert due["due"] is True
    assert due["scope"] == "project"
    assert Path(due["projectRoot"]) == env.project.resolve()
    persisted_scope = host.configured_background_scope()
    assert persisted_scope == ("project", str(env.project.resolve()), configured["revision"])

    assert asyncio.run(host.schedule_due_background(lambda: "pending_approval")) is False

    calls: list[dict[str, Any]] = []

    async def fake_execute(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return {"ok": True}

    monkeypatch.setattr(host, "execute", fake_execute)

    async def schedule() -> bool:
        scheduled = await host.schedule_due_background(lambda: "")
        await asyncio.sleep(0)
        if host._background_task is not None:  # noqa: SLF001 - focused scheduler contract.
            await host._background_task  # noqa: SLF001
        return scheduled

    assert asyncio.run(schedule()) is True
    assert len(calls) == 1
    assert calls[0]["scope_name"] == "project"
    assert calls[0]["project_root"] == str(env.project.resolve())
    assert calls[0]["expected_revision"] == configured["revision"]
    assert calls[0]["lane"] == "background"
    assert isinstance(calls[0]["background_generation"], int)
    assert calls[0]["background_generation"] > 0
    assert dashboard_host.AGENT_GATEWAY._background_project_read_leases == set()


def test_background_project_scope_follows_current_active_project_not_saved_scope_key(
    memory_review_dashboard: DashboardMemoryReviewHarness,
) -> None:
    env = memory_review_dashboard
    assert env.host is not None
    configured = env.configure(
        "bounded_background",
        scope="project",
        project_root=str(env.project),
    )
    # Simulate selecting another authorized Unity project after preferences
    # were saved. Scheduled work must resolve the live project, not the old
    # durable projectScopeKey.
    env.host._active_project_root = lambda: str(env.other_project)  # noqa: SLF001
    assert env.host.configured_background_scope() == (
        "project",
        str(env.other_project.resolve()),
        configured["revision"],
    )
    env.host._active_project_root = lambda: str(env.unauthorized_project)  # noqa: SLF001
    assert env.host.configured_background_scope() is None


def test_project_memory_deduplication_defers_during_unfinished_work_without_calling_provider(
    memory_review_dashboard: DashboardMemoryReviewHarness, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = memory_review_dashboard
    project = str(env.project.resolve())
    env.configure("bounded_background", scope="project", project_root=project)
    for i in range(5):
        env.host.service.accepted_store.create({
            "scope": "project", "projectRoot": project, "text": f"Preference {i}.",
        })
    inspected = []

    def pending(root):
        inspected.append(root)
        return "pending_question"

    monkeypatch.setattr(env.host, "_diagnostic_blocker", pending)
    assert not asyncio.run(env.host.schedule_due_background(lambda: ""))
    assert inspected == [project]
    assert not env.provider_calls


def test_scheduled_background_review_executes_against_current_active_project(
    memory_review_dashboard: DashboardMemoryReviewHarness,
) -> None:
    env = memory_review_dashboard
    assert env.host is not None
    configured = env.configure(
        "bounded_background",
        scope="project",
        project_root=str(env.project),
    )
    env.host._active_project_root = lambda: str(env.other_project)  # noqa: SLF001
    scope, _ = env.composition.resolve_scope("project", str(env.other_project))
    env.sources.append(_source(scope, text="Please remember that I prefer named material folders."))
    env.provider["call"] = lambda _, payload, **unused: _candidate_result(payload, text="I prefer named material folders.")
    env.settings["value"] = _settings(model="active-mini")

    async def run_once() -> bool:
        scheduled = await env.host.schedule_due_background(lambda: "")
        task = env.host._background_task  # noqa: SLF001
        if task is not None:
            await task
        return scheduled

    assert asyncio.run(run_once()) is True
    state = env.host.service.review_store.snapshot(include_internal=True)
    completed = [
        item for item in state["runs"]
        if item.get("status") == "completed"
    ]
    assert completed
    assert completed[-1]["scopeKind"] == "project"
    assert completed[-1]["scopeKey"] == project_scope_key(str(env.other_project))
    assert [call["model"] for call in env.provider_calls] == ["active-mini"]
    assert state["revision"] > configured["revision"]


def test_simple_memory_preferences_are_global_and_ignore_stale_project_scope(
    memory_review_dashboard: DashboardMemoryReviewHarness,
    tmp_path: Path,
) -> None:
    env = memory_review_dashboard
    assert env.host is not None
    before = env.host.snapshot(requested_project_root="")
    missing_project = tmp_path / "not-a-registered-project"

    updated = asyncio.run(env.host.update_config(
        MemoryReviewConfigRequest(
            memoryEnabled=True,
            crossSessionEnabled=False,
            mode="off",
            scope="project",
            projectRoot=str(missing_project),
            expectedRevision=before["revision"],
        )
    ))

    assert updated["memoryEnabled"] is True
    assert updated["crossSessionEnabled"] is False
    assert updated["automaticCaptureEnabled"] is False
    assert updated["mode"] == "off"


@pytest.mark.parametrize("scenario", ["fresh", "old_proposal", "unrelated_change", "target_change"])
def test_dreaming_rechecks_the_same_memory_batch_before_any_merge(
    memory_review_dashboard: DashboardMemoryReviewHarness,
    tmp_path: Path,
    scenario: str,
) -> None:
    env = memory_review_dashboard
    assert env.host is not None
    service = env.host.service
    project_root = tmp_path / "project"
    project_root.mkdir()
    other_root = tmp_path / "other-project"
    other_root.mkdir()
    memories = [
        service.accepted_store.create({
            "scope": "project" if index >= 8 else "user",
            "projectRoot": str(project_root) if index == 8 else str(other_root) if index == 9 else "",
            "kind": kind,
            "text": text,
        })
        for index, (kind, text) in enumerate((
            ("preference", "Keep status updates compact."),
            ("preference", "Status updates should stay compact."),
            ("preference", "I prefer the Unity editor in Japanese."),
            ("preference", "The preferred editor language is English."),
            ("workflow", "Status reports include validation results."),
            ("workflow", "Include validation results in status reports."),
            ("preference", "Use my short branch names."),
            ("preference", "Use concise release notes."),
            ("preference", "Use English for the first project."),
            ("preference", "Use Japanese for the second project."),
        ))
    ]
    ids = [str(memory["memoryId"]) for memory in memories]
    active_before = set(ids)
    if scenario == "old_proposal":
        prepared = service.prepare_dreaming()
        service.review_store.set_dreaming_proposal({
            "proposalId": prepared["runId"],
            "snapshotDigest": service._dreaming_snapshot_digest(service.accepted_store.list(scope="user")),
            "scope": "user", "projectRoot": "", "createdAt": memories[0]["createdAt"],
            "duplicateGroups": [{"keepId": ids[2], "removeIds": [ids[3]]}],
        }, expected_revision=prepared["revision"])
        assert service.dreaming_proposal() is not None
        assert not asyncio.run(env.host.schedule_due_background(lambda: ""))
        assert service.dreaming_proposal()["proposalId"] == prepared["runId"]
        assert not env.provider_calls
        return

    def dreaming_provider(
        _settings: Settings,
        payload: dict[str, Any],
        **_kwargs: Any,
    ) -> dict[str, Any]:
        # Both paid passes receive the same complete bounded Memory batch, and
        # no deletion is allowed while either pass is still inspecting it.
        assert {str(item["memoryId"]) for item in payload["memories"]} == set(ids[:8])
        assert {
            str(item["memoryId"])
            for item in service.accepted_store.list_active()
        } == active_before
        if payload["schema"] == "vrcforge.memory_dreaming_plan_request.v1":
            return {
                "duplicateGroups": [
                    {"keepId": ids[0], "removeIds": [ids[1]]},
                    {"keepId": ids[2], "removeIds": [ids[3]]},
                ]
            }
        assert payload["schema"] == "vrcforge.memory_dreaming_review_request.v1"
        assert payload["proposal"] == [
            {"keepId": ids[0], "removeIds": [ids[1]]},
            {"keepId": ids[2], "removeIds": [ids[3]]},
        ]
        if scenario == "unrelated_change":
            service.accepted_store.delete(ids[9])
        elif scenario == "target_change":
            service.accepted_store.delete(ids[4])
        # The review removes the false positive and adds a missed duplicate.
        return {
            "duplicateGroups": [
                {"keepId": ids[0], "removeIds": [ids[1]]},
                {"keepId": ids[4], "removeIds": [ids[5]]},
            ]
        }

    env.provider["call"] = dreaming_provider

    async def schedule() -> dict[str, Any]:
        assert await env.host.schedule_due_background(lambda: "") is True
        task = env.host._background_task  # noqa: SLF001 - exact two-pass scheduler contract.
        assert task is not None
        return await task

    result = asyncio.run(schedule())

    assert [
        call["payload"]["schema"] for call in env.provider_calls
    ] == [
        "vrcforge.memory_dreaming_plan_request.v1",
        "vrcforge.memory_dreaming_review_request.v1",
    ]
    active_after = {
        str(memory["memoryId"])
        for memory in service.accepted_store.list_active()
    }
    if scenario == "target_change":
        assert env.host.snapshot()["dreamingProposal"] is None
        assert result["reason"] == "failed"
        assert result["deduplicatedCount"] == 0
        assert active_after == active_before - {ids[4]}
    else:
        assert result["reason"] == "proposed"
        assert result["deduplicatedCount"] == 0
        assert active_after == (active_before - {ids[9]} if scenario == "unrelated_change" else active_before)
        proposal = env.host.snapshot()["dreamingProposal"]
        asyncio.run(env.host.decide_dreaming(proposal["proposalId"], "accept", expected_revision=proposal["revision"]))
        active_after = {item["memoryId"] for item in service.accepted_store.list_active()}
        removed = {ids[1], ids[5]}
        if scenario == "unrelated_change":
            removed.add(ids[9])
        assert active_after == active_before - removed


def test_disabling_memory_cancels_dreaming_before_second_provider_pass(
    memory_review_dashboard,
    monkeypatch: pytest.MonkeyPatch,
):
    env = memory_review_dashboard
    env.host.runtime._provider_timeout_seconds = 5
    original_snapshot = env.host.service.snapshot

    def stale_terminal_snapshot(*args: Any, **kwargs: Any) -> dict[str, Any]:
        value = original_snapshot(*args, **kwargs)
        value["runStatus"] = {
            "state": "completed",
            "phase": "completed",
            "completedAt": "old-terminal-run",
            "failureClass": "old-failure",
        }
        return value

    monkeypatch.setattr(env.host.service, "snapshot", stale_terminal_snapshot)
    for index in range(5):
        env.host.service.accepted_store.create({"scope": "user", "text": f"Saved fact {index}."})
    started, release = threading.Event(), threading.Event()
    phases = []

    def provider(_settings, payload, **_kwargs):
        phases.append(payload["phase"])
        started.set()
        assert release.wait(5)
        return {"duplicateGroups": []}

    env.provider["call"] = provider

    async def run():
        assert await env.host.schedule_due_background(lambda: "")
        task = env.host._background_task
        assert await asyncio.to_thread(started.wait, 3)
        in_flight = env.host.snapshot()
        assert in_flight["runStatus"]["phase"] == "provider_call"
        assert str(in_flight["runStatus"]["runId"])
        assert "completedAt" not in in_flight["runStatus"]
        assert "failureClass" not in in_flight["runStatus"]
        try:
            await env.host.update_config(MemoryReviewConfigRequest(
                memoryEnabled=False, crossSessionEnabled=False,
                expectedRevision=env.host.snapshot()["revision"],
            ))
            assert task.done()
        finally:
            release.set()
        await asyncio.gather(task, return_exceptions=True)
        monkeypatch.undo()
        settled = env.host.snapshot()
        assert settled["runStatus"]["state"] == "idle"
        assert settled["dreamingProposal"] is None

    asyncio.run(run())
    assert phases == ["organize"]
    assert env.host.service.dreaming_proposal() is None
    assert len(env.host.service.accepted_store.list_active()) == 5


def test_project_experience_requires_exact_desktop_confirmation_before_global_use(memory_review_dashboard):
    env = memory_review_dashboard
    store = env.host.service.accepted_store
    project = str(env.project)
    source = store.create({"scope": "project", "kind": "experience", "projectRoot": project,
                           "text": "静态换装回跳时，我会先对照原作者的时间轴。"})
    path = "/api/app/agent/memory/review"
    response = env.client.get(path, params={"scope": "project", "projectRoot": project})
    assert response.status_code == 200, response.text
    candidate, = response.json()["crossProjectExperiences"]
    assert candidate["memoryId"] == source["memoryId"] and candidate["targetScope"] == "user"
    assert candidate["proposedText"] == source["text"] and candidate["shared"] is False
    assert response.json()["requestedProjectRoot"] == project
    assert "crossProjectExperiences" not in env.client.get(
        path, params={"scope": "project", "projectRoot": str(env.other_project)},
    ).json()
    endpoint = f"{path}/candidates/{candidate['candidateId']}"
    data = {"projectRoot": project, "editedText": source["text"]}
    assert env.client.post(endpoint + "/accept", json=data).status_code == 400
    commit = endpoint + "/" + candidate["action"]
    assert env.client.post(commit, json={**data, "projectRoot": str(env.unauthorized_project)}).status_code == 400
    assert env.client.post(commit, json={**data, "projectRoot": str(env.other_project)}).status_code == 404
    assert env.client.post(commit, json={**data, "editedText": "Model rewrite."}).status_code == 409
    assert store.list(scope="user") == []
    saved = env.client.post(commit, json=data)
    assert saved.status_code == 200, saved.text
    copied, = store.list(scope="user")
    assert saved.json()["memoryId"] == copied["memoryId"]
    assert copied["derivedFrom"]["memoryId"] == source["memoryId"] and copied["text"] == source["text"]
    assert store.get(source["memoryId"]) == source
    shared, = env.client.get(path, params={"projectRoot": project}).json()["crossProjectExperiences"]
    assert shared == {**candidate, "shared": True}
    store.delete(copied["memoryId"])
    assert "crossProjectExperiences" not in env.client.get(path, params={"projectRoot": project}).json()
    assert env.client.post(commit, json=data).status_code == 409
    assert store.list(scope="user") == []


@pytest.mark.parametrize("action", ["accept", "reject"])
def test_dreaming_candidate_prefix_routes_old_explicit_user_decision(memory_review_dashboard, action):
    env = memory_review_dashboard
    service = env.host.service
    rows = [service.accepted_store.create({"scope": "user", "text": f"Preference {index}."}) for index in range(5)]
    prepared = service.prepare_dreaming()
    run_id = prepared["runId"]
    proposed = service.review_store.set_dreaming_proposal({
        "proposalId": run_id,
        "snapshotDigest": service._dreaming_snapshot_digest(service.accepted_store.list_active()),
        "scope": "user", "projectRoot": "", "createdAt": rows[0]["createdAt"],
        "duplicateGroups": [{"keepId": rows[0]["memoryId"], "removeIds": [rows[1]["memoryId"]]}],
    }, expected_revision=prepared["revision"])
    url = f"/api/app/agent/memory/review/candidates/dreaming:{run_id}/{action}"
    stale = env.client.post(url, json={"expectedRevision": proposed["revision"] - 1})
    assert stale.status_code == 409
    assert len(service.accepted_store.list_active()) == 5
    decided = env.client.post(url, json={"expectedRevision": proposed["revision"]})
    assert decided.status_code == 200, decided.text
    assert decided.json()["dreamingProposal"] is None
    assert len(service.accepted_store.list_active()) == (4 if action == "accept" else 5)


def test_background_schedule_epoch_closes_blocker_to_task_race(
    memory_review_dashboard: DashboardMemoryReviewHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = memory_review_dashboard
    assert env.host is not None
    env.configure("bounded_background", scope="user")
    execute_calls = 0

    async def fake_execute(**_kwargs: Any) -> dict[str, Any]:
        nonlocal execute_calls
        execute_calls += 1
        return {"ok": True}

    monkeypatch.setattr(env.host, "execute", fake_execute)
    blocker_entered = threading.Event()
    activity_signalled = threading.Event()

    def enter_interactive() -> None:
        assert blocker_entered.wait(timeout=5)
        assert env.host is not None
        budget = env.host.runtime._lane_budget  # noqa: SLF001 - exact shared-lane race contract.
        assert budget.acquire("interactive", "scheduler-race") is True
        activity_signalled.set()

    worker = threading.Thread(target=enter_interactive)
    worker.start()

    def blocker() -> str:
        blocker_entered.set()
        assert activity_signalled.wait(timeout=5)
        return ""

    try:
        assert asyncio.run(env.host.schedule_due_background(blocker)) is False
    finally:
        worker.join(timeout=5)
        env.host.runtime._lane_budget.release("scheduler-race")  # noqa: SLF001
    assert not worker.is_alive()
    assert execute_calls == 0
    assert env.provider_calls == []


@pytest.mark.parametrize("dreaming_due", [False, True])
def test_background_schedule_can_be_cancelled_while_blocker_is_running(
    memory_review_dashboard: DashboardMemoryReviewHarness,
    monkeypatch: pytest.MonkeyPatch,
    dreaming_due: bool,
) -> None:
    env = memory_review_dashboard
    host = env.host
    assert host is not None
    env.configure("bounded_background", scope="user")
    monkeypatch.setattr(host.service, "due_dreaming", lambda **_: {"due": dreaming_due})

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        finished = asyncio.Event()
        release = threading.Event()

        def blocker() -> str:
            loop.call_soon_threadsafe(entered.set)
            try:
                # Bound the fixture if the scheduler calls the blocker on the event loop.
                return "" if release.wait(timeout=2) else "blocker_deadline"
            finally:
                loop.call_soon_threadsafe(finished.set)

        schedule = asyncio.create_task(host.schedule_due_background(blocker))
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            assert not finished.is_set()
            assert schedule.cancel() is True
            with pytest.raises(asyncio.CancelledError):
                await schedule
        finally:
            release.set()
            await asyncio.gather(schedule, return_exceptions=True)
        await asyncio.wait_for(finished.wait(), timeout=5)
        assert host._idle_gate.snapshot()["active"] is False  # noqa: SLF001
        assert not host.background_active

    asyncio.run(scenario())
    assert env.provider_calls == []


def test_interactive_start_revokes_paid_background_before_late_commit(
    memory_review_dashboard: DashboardMemoryReviewHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = memory_review_dashboard
    assert env.host is not None
    scope, _root = env.composition.resolve_scope("user", "")
    env.sources.append(_source(scope))
    configured = env.configure("bounded_background", scope="user")
    before = env.host.service.review_store.snapshot(include_internal=True)
    provider_started = threading.Event()
    provider_release = threading.Event()
    provider_calls = 0

    def late_provider(
        _settings: Settings,
        payload: dict[str, Any],
        _token_cap: int,
    ) -> dict[str, Any]:
        nonlocal provider_calls
        provider_calls += 1
        provider_started.set()
        assert provider_release.wait(timeout=10)
        source = payload["sources"][0]
        return {
            "candidates": [
                {
                    "kind": "preference",
                    "text": "Prefer blue accents.",
                    "sourceIds": [source["sourceId"]],
                    "confidenceFactors": ["explicit_user_intent"],
                }
            ],
            "usage": {"inputTokens": 7, "outputTokens": 3, "costUsd": 0.001},
        }

    monkeypatch.setattr(env.host, "_provider_call", late_provider)

    async def scenario() -> None:
        scheduled = await env.host.schedule_due_background(lambda: "")
        assert scheduled is True
        task = env.host._background_task  # noqa: SLF001
        assert task is not None
        assert await asyncio.to_thread(provider_started.wait, 5)
        budget = env.host.runtime._lane_budget  # noqa: SLF001
        assert budget.acquire("interactive", "foreground-turn") is True
        for _ in range(100):
            if env.host.runtime.snapshot()["drainingWorkers"] == 1:
                break
            await asyncio.sleep(0.01)
        assert env.host.runtime.snapshot()["drainingWorkers"] == 1
        provider_release.set()
        await asyncio.gather(task, return_exceptions=True)
        for _ in range(100):
            if env.host.runtime.snapshot()["drainingWorkers"] == 0:
                break
            await asyncio.sleep(0.01)
        assert env.host.runtime.snapshot()["drainingWorkers"] == 0
        assert budget.release("foreground-turn") is True

    try:
        asyncio.run(scenario())
    finally:
        provider_release.set()

    after = env.host.service.review_store.snapshot(include_internal=True)
    assert provider_calls == 1
    assert after["candidates"] == []
    assert after.get("sourceCursors", {}) == before.get("sourceCursors", {})
    run = after["runs"][-1]
    assert run["status"] == "cancelled"
    assert run["candidateCount"] == 0
    assert run["attempt"] == 1
    assert int(after["revision"]) > int(configured["revision"])


def test_activity_during_durable_run_begin_leaves_no_stuck_running_record(
    memory_review_dashboard: DashboardMemoryReviewHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = memory_review_dashboard
    assert env.host is not None
    scope, _root = env.composition.resolve_scope("user", "")
    env.sources.append(_source(scope))
    env.configure("bounded_background", scope="user")
    begin_committed = threading.Event()
    release_begin = threading.Event()
    original_begin = env.host.service.begin_provider_run

    def blocked_begin(*args: Any, **kwargs: Any) -> dict[str, Any]:
        result = original_begin(*args, **kwargs)
        begin_committed.set()
        assert release_begin.wait(timeout=10)
        return result

    monkeypatch.setattr(env.host.service, "begin_provider_run", blocked_begin)

    async def cancel_during_begin() -> None:
        assert await env.host.schedule_due_background(lambda: "") is True
        task = env.host._background_task  # noqa: SLF001
        assert task is not None
        assert await asyncio.to_thread(begin_committed.wait, 5)
        budget = env.host.runtime._lane_budget  # noqa: SLF001
        assert budget.acquire("interactive", "begin-race") is True
        release_begin.set()
        await asyncio.gather(task, return_exceptions=True)
        assert budget.release("begin-race") is True

    try:
        asyncio.run(cancel_during_begin())
    finally:
        release_begin.set()

    state = env.host.service.review_store.snapshot(include_internal=True)
    assert state["runs"]
    assert all(run["status"] != "running" for run in state["runs"])
    assert state["runs"][-1]["status"] == "cancelled"
    assert state["runs"][-1]["nonConsuming"] is True
    assert state["runs"][-1]["deferredReason"] == "interactive_activity"
    assert env.provider_calls == []

    monkeypatch.setattr(
        env.host.service,
        "due_background",
        lambda **_kwargs: {"due": True},
    )
    rescheduled = threading.Event()

    async def fake_execute(**_kwargs: Any) -> dict[str, Any]:
        rescheduled.set()
        return {"ok": True}

    monkeypatch.setattr(env.host, "execute", fake_execute)

    async def schedule_again() -> None:
        assert await env.host.schedule_due_background(lambda: "") is True
        task = env.host._background_task  # noqa: SLF001
        assert task is not None
        await task

    asyncio.run(schedule_again())
    assert rescheduled.is_set()


def test_background_schedule_is_blocked_while_project_write_is_applying(
    memory_review_dashboard: DashboardMemoryReviewHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = memory_review_dashboard
    assert env.host is not None
    configured = env.configure("bounded_background", scope="user")
    assert configured["mode"] == "bounded_background"

    monkeypatch.setattr(type(host_lifecycle.BACKEND_OWNER_LEASE), "owned", property(lambda _lease: True))
    monkeypatch.setattr(
        type(dashboard_host.AGENT_GATEWAY.approval_transactions),
        "has_in_flight_project_write",
        lambda _owner: True,
    )
    assert dashboard_host.MEMORY_REVIEW_BACKGROUND_BLOCKER() == "active_project_write"
    assert asyncio.run(
        env.host.schedule_due_background(dashboard_host.MEMORY_REVIEW_BACKGROUND_BLOCKER)
    ) is False


def test_background_blocker_uses_live_turn_ownership_not_approval_history(
    memory_review_dashboard: DashboardMemoryReviewHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway = dashboard_host.AGENT_GATEWAY
    monkeypatch.setattr(type(host_lifecycle.BACKEND_OWNER_LEASE), "owned", property(lambda _lease: True))
    monkeypatch.setattr(type(gateway.approval_transactions), "list_approvals", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(type(gateway.checkpoint_recovery), "_active_apply_recoveries", lambda _service: [])
    monkeypatch.setattr(type(gateway.runtime_runs), "list_runs", lambda *_args, **_kwargs: {"runs": [{"status": "applying"}]})

    assert dashboard_host.MEMORY_REVIEW_BACKGROUND_BLOCKER() == ""

    session = gateway.runtime_sessions
    turn = {"session_id": "startup-live", "turn_id": "turn-1", "client_turn_id": "client-1"}
    assert session.begin_turn(**turn)
    try:
        assert dashboard_host.MEMORY_REVIEW_BACKGROUND_BLOCKER() == "interactive_run_active"
    finally:
        session.finish_turn(**turn)
        session.clear_finalizing_turn(session_id=turn["session_id"], client_turn_id=turn["client_turn_id"])


def test_runtime_snapshot_exposes_only_review_unread_summary(
    memory_review_dashboard: DashboardMemoryReviewHarness,
) -> None:
    env = memory_review_dashboard
    scope, _root = env.composition.resolve_scope("user", "")
    env.sources.append(_source(scope))
    configured = env.configure("suggest_only")
    candidate_snapshot = env.run(revision=configured["revision"]).json()
    assert candidate_snapshot["unreadCount"] == 1
    candidate_text = candidate_snapshot["candidates"][0]["proposedText"]

    runtime = env.client.get("/api/app/runtime/snapshot").json()
    assert runtime["memoryReview"] == {
        "revision": candidate_snapshot["revision"],
        "unreadCount": 1,
        "runStatus": "completed",
        "needsAttention": False,
        "failureClass": "",
    }
    serialized = json.dumps(runtime["memoryReview"], ensure_ascii=False)
    assert candidate_text not in serialized
    assert "candidates" not in runtime["memoryReview"]
    assert "sourceReferences" not in serialized


def test_open_inbox_read_mutation_clears_unread_without_changing_candidate_state(
    memory_review_dashboard: DashboardMemoryReviewHarness,
) -> None:
    env = memory_review_dashboard
    scope, _root = env.composition.resolve_scope("user", "")
    env.sources.append(_source(scope))
    configured = env.configure("suggest_only")
    proposed = env.run(revision=configured["revision"]).json()
    candidate = proposed["candidates"][0]
    assert candidate["unread"] is True

    read = env.client.post(
        f"/api/app/agent/memory/review/candidates/{candidate['candidateId']}/read",
        json={"expectedRevision": proposed["revision"]},
    )
    assert read.status_code == 200, read.text
    snapshot = read.json()
    assert snapshot["unreadCount"] == 0
    assert snapshot["candidates"][0]["state"] == "proposed"
    assert snapshot["candidates"][0]["unread"] is False

    runtime = env.client.get("/api/app/runtime/snapshot").json()
    assert runtime["memoryReview"]["unreadCount"] == 0
