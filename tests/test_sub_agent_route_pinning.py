from sub_agent_roles import SubAgentRole
from sub_agent_tasks import SubAgentTaskRegistry


def test_worker_route_is_persisted_and_reused_for_payload(tmp_path):
    role = SubAgentRole("worker", "Worker", "Run a bounded worker.", handler="llm_worker")
    calls = []

    def handler(payload, _cancel):
        calls.append(payload)
        return {
            "ok": True,
            "finalReport": "done",
            "providerRoute": {
                "provider": payload["provider"],
                "model": payload["model"],
                "thinkingLevel": payload["thinkingLevel"],
            },
        }

    registry = SubAgentTaskRegistry(
        tmp_path, [role], {"worker": handler}, resolve_model_route=lambda p, m, t, inherited: (p or "p", m or "m", t),
    )
    created = registry.create_task(
        role="worker", task="inspect", params={
            "provider": "p", "model": "m", "thinkingLevel": "default",
        },
    )
    task_id = created["task"]["id"]
    registry._threads[task_id].join(timeout=2)  # noqa: SLF001 - deterministic local worker.
    task = registry._tasks[task_id]  # noqa: SLF001
    assert task.provider_route == {"provider": "p", "model": "m", "thinkingLevel": "default"}
    assert {key: calls[0][key] for key in task.provider_route} == task.provider_route
    restored = registry._task_from_snapshot(registry._task_snapshot(task))  # noqa: SLF001
    assert restored is not None
    assert restored.thinking_level == "default"

def test_partial_child_route_precedence_and_retry_resume_keep_dispatch_route(tmp_path):
    global_config = {"provider": "saved", "model": "saved-model", "thinkingLevel": "low"}
    captures = []

    def resolve(provider, model, level, inherited):
        captures.append((provider, model, level))
        return provider or global_config["provider"], model or global_config["model"], (
            level if level is not None else global_config["thinkingLevel"])

    def finish(_payload, _cancel):
        return {"ok": True, "finalReport": "done", "resumable": True}

    roles = [SubAgentRole("executor", "Executor", "Execute.", handler="llm_worker", model="role-model"),
             SubAgentRole("reader", "Reader", "Read.", handler="llm_readonly")]
    registry = SubAgentTaskRegistry(tmp_path, roles, {r.id: finish for r in roles}, resolve_model_route=resolve)
    main = {"provider": "main", "model": "main-model", "thinkingLevel": "medium"}
    for role, session, override, expected in [
        ("reader", {}, {}, ("main", "main-model", "medium")),
        ("executor", {}, {}, ("main", "role-model", "medium")),
        ("executor", {"provider": "session", "model": "session-model"}, {}, ("session", "session-model", "medium")),
        ("executor", {"provider": "session", "model": "session-model"}, {"model": "explicit", "thinkingLevel": "high"},
         ("session", "explicit", "high")),
    ]:
        task = registry.create_task(role=role, task="inspect", params={
            "_taskSeed": {**main, "subAgentRoute": session}, **override,
        })["task"]
        registry._threads[task["id"]].join(5)
        assert task["providerRoute"] == dict(zip(("provider", "model", "thinkingLevel"), expected))

    global_config.update(provider="changed", model="changed-model", thinkingLevel="low")
    prior_calls = list(captures)
    for launch in (lambda: registry.retry_task(task["id"]), lambda: registry.resume_task(
        task["id"], task="verify", task_seed={"agentMode": "execute", "subAgentRoute": global_config},
    )):
        next_task = launch()["task"]
        registry._threads[next_task["id"]].join(5)
        assert next_task["providerRoute"] == task["providerRoute"]
    assert captures == prior_calls


def test_orchestrator_preserves_explicit_choices_for_both_delegated_roles(tmp_path):
    roles = [SubAgentRole(name, name, "Delegate.", handler=name) for name in ("llm_worker", "llm_readonly")]
    registry = SubAgentTaskRegistry(tmp_path, roles, {r.id: lambda *_: {"ok": True, "resumable": True} for r in roles})
    parent = {"agentMode": "orchestrator", "provider": "main", "model": "planner", "thinkingLevel": "high"}
    for role in roles:
        for route in ({"model": "executor"}, {"thinkingLevel": "low"}, {}):
            task = registry.create_task(role=role.id, task="inspect", params={
                "_taskSeed": {**parent, "subAgentRoute": route},
                "provider": "other", "model": "other-model", "thinkingLevel": "medium",
            })["task"]
            registry._threads[task["id"]].join(5)
            assert task["providerRoute"] == ({
                "provider": "main", "model": "planner", "thinkingLevel": "high", **route,
            } if route else {"provider": "other", "model": "other-model", "thinkingLevel": "medium"})
            if route:
                resumed = registry.resume_task(task["id"], task="Continue", thinking_level="medium",
                    task_seed={**parent, "subAgentRoute": route})["task"]
                registry._threads[resumed["id"]].join(5)
                assert resumed["providerRoute"] == task["providerRoute"]


def test_child_effort_is_per_turn_unless_user_configured(tmp_path):
    role = SubAgentRole("reader", "Reader", "Inspect.", handler="llm_readonly")
    registry = SubAgentTaskRegistry(tmp_path, [role], {role.id: lambda *_: {"ok": True, "resumable": True}})
    for configured in ("", "medium"):
        seed = {"thinkingLevel": "high", "subAgentRoute": {"thinkingLevel": configured},
                "_backgroundRead": True, "keepAlive": True}
        task = registry.create_task(role=role.id, task="Find package ID", params={
            "_taskSeed": seed, "thinkingLevel": "low",
        })["task"]
        registry._threads[task["id"]].join(5)
        assert task["thinkingLevel"] == (configured or "low")
        for requested, parent in [("high", "low"), (None, "medium"), ("low", "high")]:
            resumed = registry.resume_task(
                task["id"], task="Continue", task_seed={"thinkingLevel": parent,
                                                          "_backgroundRead": True, "keepAlive": True},
                thinking_level=requested,
            )["task"]
            registry._threads[resumed["id"]].join(5)
            assert resumed["childSessionId"] == task["childSessionId"]
            assert resumed["thinkingLevel"] == (configured or requested or parent)
            task = resumed
