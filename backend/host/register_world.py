"""World editing and local test registrations for the shared Agent and MCP catalogs."""
from __future__ import annotations

from functools import partial

from backend.unity import diagnostics, build as unity_build, job_status as unity_job_status, observation as unity_observation, udon


def register_world_reads(registry) -> None:
    for key, (use, avoid) in diagnostics.READS.items():
        registry.register_tool("vrcforge_" + key, f"When to use: {use}. When NOT to use: never {avoid} Negative example: no asset writes.",
                               "read/debug", partial(diagnostics.invoke, key), write=False)
    for preview, writer in udon.PREVIEWS.items():
        registry.register_tool(
            preview, f"When to use: inspect scope without writing. {udon.WRITES[writer]} "
            "When NOT to use: do not mutate or infer compilation success. Negative example: inspecting a binding does not attach it.",
            "plan/preview", partial(udon.preview, writer), write=False, preview_for=writer,
        )
    for name in udon.READS:
        registry.register_tool(name, udon.description(name), "read/debug", partial(udon.read, name), write=False)
    registry.register_tool(
        "vrcforge_get_clientsim_state",
        "When to use: inspect World ClientSim configuration, scene and local player readiness. When NOT to use: do not infer remote synchronization. Negative example: Play alone proves no player joined.",
        "read/debug", lambda params: unity_observation.world_observation_sync(params, "vrc_get_clientsim_state"),
        write=False,
    )
    registry.register_tool(
        "vrcforge_get_world_runtime_state",
        "When to use: inspect lights and named Udon fields on one exact object in a playing World scene. When NOT to use: do not edit or infer remote state. Negative example: local intensity cannot confirm another client's view.",
        "read/debug", lambda params: unity_observation.world_observation_sync(params, "vrc_get_world_runtime_state"),
        write=False,
    )


def register_world_writes(registry, register_write_handler) -> None:
    register_write_handler(
        "vrcforge_observe_world_batch",
        "When to use: run an approved ordered local ClientSim batch from idle Edit Mode, observe named Udon fields (views=[] for fields only) or camera images, then exit owned Play. Check fieldCoverage and visualCoverage separately. When NOT to use: no remote test or persistent edits. Negative example: never take over another Play session.",
        "medium", partial(diagnostics.invoke, "observe_world_batch"), request_preparer=diagnostics.prepare,
        requires_approved_execution_context=True, approved_execution_plan_builder=diagnostics.plan,
        verification_finalize_handler=diagnostics.finalize, pre_write_checkpoint_required=False,
    )
    for name in udon.WRITES:
        register_write_handler(
            name, udon.description(name), "high", partial(udon.execute, name),
            unity_undo_tool=udon.CORE[name] if name in ("vrcforge_bind_udonsharp", "vrcforge_set_udonsharp_variable") else "",
            request_preparer=partial(udon.prepare, name),
            approved_execution_plan_builder=partial(udon.plan, name),
        )
    register_write_handler(
        "vrcforge_build_test_world",
        "When to use: run local World Build & Test through approval on a saved scene for 1–8 clients. Poll vrcforge_get_build_test_status with buildTool=vrc_build_test_world and the returned jobId. For desktop checks use vrcforge_agent_desktop_action only with separate VRChat authorization and verify new process candidates against the test windows. When NOT to use: never upload or publish. Negative example: do not treat a bundle as proof of successful joins.",
        "medium",
        unity_job_status.AsyncJobWriter(unity_build.build_test_world_sync,
            registry.external_catalog.tool_by_name(unity_build.BUILD_TEST_STATUS_TOOL), unity_build.WORLD_BUILD,
            read_once=unity_build.get_build_test_status_sync),
        requires_approved_execution_context=True,
        approved_execution_plan_builder=unity_build.build_test_world_execution_plan,
    )
