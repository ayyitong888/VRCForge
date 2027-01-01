"""Focused P0 regression tests for the VRCForge agent runtime loop.

These cover the post-1.1.0 P0 path: the runtime turn is a bounded agentic loop
(observe -> plan -> act -> feed result back), with Provider-planned
auto-resolution for "add an object to the model" write intents, real approval
creation, approved dispatch to the static GameObject primitive, and an honest
"not connected / cannot plan" terminal instead of a fake success reply.

The tests do not require a live Unity Editor: the final Unity MCP invocation is
mocked, while the agent loop, approval request, checkpoint boundary, write
handler dispatch, and fallback behavior are exercised through the real backend
path.
"""
import vrchat_blendshape_agent as model_sdk
from backend.context import assembly as context_assembly
from backend.context import observations as context_observations


from backend.host.settings import configure_paths
import copy
import json
import os
import re
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.common import redaction, values as backend_values
from backend.tools import contracts as tool_contracts
from backend.workspace import guard as workspace_guard
from backend.host import composition
from backend.tasks.questions import find_current_pending_question
from approved_unity_execution import current_approved_unity_execution
from agent_task_loop import (
    AgentTaskLoop,
    approval_completion,
    approval_task_context,
    canonical_action_id,
)
from backend.providers.configuration_service import ProviderApiConfig
from backend.agent.contracts import PlannerModelResult
from vrchat_blendshape_agent import LlmPlanResponse
from agent_runtime_skill_executor import AgentRuntimeSkillExecutor
from execution_target import EXECUTION_TARGET_SCHEMA, canonical_namespace
from tests.execution_target_fixtures import project_identity
from session_store_integrity import is_valid_chat_record


def provider_plan_fixture(test):
    """Drive focused approval-loop journeys with explicit Provider plans."""

    @wraps(test)
    def wrapped(self, *args, **kwargs):
        with self._provider_plan_fixture():
            return test(self, *args, **kwargs)

    return wrapped


class AgentLoopP0Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.gateway = composition.AGENT_GATEWAY
        # Keep the provider lane local to this fixture.  The runtime planner
        # now resolves its provider configuration before invoking the patched
        # request seam; without this, these tests stop at provider admission
        # and never exercise their existing mocked planner responses.
        self.fixture_provider_config = patch.object(
            composition.PROVIDER_CONFIGURATION,
            "current_api_config",
            return_value=ProviderApiConfig(
                provider="openai",
                api_key="fixture-key",
                base_url="https://fixture.invalid/v1",
                model="fixture",
            ),
        )
        self.fixture_provider_config_mock = self.fixture_provider_config.start()
        # Planner calls are mocked below, including turns with a provider override.
        # Resolve their metadata without contacting an unrelated provider catalogue.
        fixture_catalog = patch.object(
            composition.PROVIDER_MODEL_CATALOG, "resolve_context_limit", return_value=None
        )
        fixture_catalog.start()
        self.addCleanup(fixture_catalog.stop)
        # TestClient shutdown closes the process-owned Provider planner. Each
        # unittest method models a fresh live App process, so reopen that owner
        # explicitly instead of weakening production shutdown fail-closed.
        composition._RUNTIME_PLANNER_MODEL.workers.start()
        self.gateway.shell.start()
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.original_paths = (self.gateway.external_config.path, self.gateway.audit_dir)
        self.original_shell_path_guard = self.gateway.shell._project_path_guard
        guard = workspace_guard.UNITY_PROJECT_PATH_GUARD
        self.original_unity_guard_state = (guard.registered_roots, guard.current_root)
        self.gateway.shell.bind_project_path_guard(
            lambda: workspace_guard.UNITY_PROJECT_PATH_GUARD
        )
        self.original_runtime_continuation_accepting = (
            self.gateway.turns._runtime_continuation_accepting
        )
        self.gateway.continuations.start_runtime_continuations()
        self.original_prepare = self.gateway.approval_transactions.checkpoint_prepare_handler
        self.original_create_checkpoint_prepare = self.gateway._write_handlers[
            "vrcforge_create_gameobject"
        ].checkpoint_prepare_handler
        self.original_create_verification_prepare = self.gateway._write_handlers[
            "vrcforge_create_gameobject"
        ].verification_prepare_handler
        self.original_create_verification_finalize = self.gateway._write_handlers[
            "vrcforge_create_gameobject"
        ].verification_finalize_handler
        configure_paths(self.gateway, root / "config" / "agent_gateway.json", root / "agent_gateway")
        config = self.gateway.external_config.ensure_config()
        config.enabled = True
        config.execution_mode = "approval"
        self.gateway.external_config.save_config(config)
        self.gateway.approval_transactions.checkpoint_prepare_handler = lambda _root: {"ok": True}
        self.gateway._write_handlers[
            "vrcforge_create_gameobject"
        ].checkpoint_prepare_handler = lambda _root, _arguments: {"ok": True}
        self.gateway._write_handlers[
            "vrcforge_create_gameobject"
        ].verification_prepare_handler = lambda _arguments: {"diagnosticIds": []}
        self.gateway._write_handlers[
            "vrcforge_create_gameobject"
        ].verification_finalize_handler = (
            lambda _arguments, _baseline, result: {**result, "consoleVerified": True}
        )

    def tearDown(self) -> None:
        self.fixture_provider_config.stop()
        self.gateway.approval_transactions.checkpoint_prepare_handler = self.original_prepare
        self.gateway._write_handlers[
            "vrcforge_create_gameobject"
        ].checkpoint_prepare_handler = self.original_create_checkpoint_prepare
        self.gateway._write_handlers[
            "vrcforge_create_gameobject"
        ].verification_prepare_handler = self.original_create_verification_prepare
        self.gateway._write_handlers[
            "vrcforge_create_gameobject"
        ].verification_finalize_handler = self.original_create_verification_finalize
        configure_paths(self.gateway, *self.original_paths)
        guard = workspace_guard.UNITY_PROJECT_PATH_GUARD
        original_roots, original_current = self.original_unity_guard_state
        guard.replace_roots(original_roots)
        if original_current:
            guard.set_current_root(original_current)
        if self.original_shell_path_guard is not None:
            self.gateway.shell.bind_project_path_guard(self.original_shell_path_guard)
        if not self.original_runtime_continuation_accepting:
            self.gateway.continuations.shutdown_runtime_continuations(0)
        self.temp_dir.cleanup()

    def test_duplicate_active_client_turn_is_rejected_before_provider_or_tools(self) -> None:
        session_id = "duplicate-session"
        client_turn_id = "duplicate-client-turn"
        assert self.gateway._runtime_session_state.begin_turn(
            session_id=session_id,
            turn_id="original-runtime-turn",
            client_turn_id=client_turn_id,
        )

        with self.assertRaises(tool_contracts.AgentGatewayError) as duplicate:
            self.gateway.turns.run_turn(
                {
                    "message": "must not reach the Provider",
                    "sessionId": session_id,
                    "clientTurnId": client_turn_id,
                }
            )

        self.assertEqual(duplicate.exception.status_code, 409)
        self.assertTrue(
            self.gateway._runtime_session_state.submit_steer(
                session_id=session_id,
                target_client_turn_id=client_turn_id,
                input_id="original-owner-still-active",
                message="original owner still active",
            )["accepted"]
        )
        self.gateway._runtime_session_state.finish_turn(
            session_id=session_id,
            turn_id="original-runtime-turn",
            client_turn_id=client_turn_id,
        )

    def test_idle_queue_only_relay_reaches_next_native_provider_request_once(self) -> None:
        from cross_session_conversation_service import CrossSessionConversationService

        gateway = self.gateway
        target_session = "native-queue-only-target-session"
        source_chat_id = "native-queue-only-source-chat"
        target_chat_id = "native-queue-only-target-chat"
        project_root = ""
        first_request = "Seed the target conversation."
        ordinary_next = "Continue with the next ordinary turn."
        provider_requests: list[dict] = []
        chats = {
            source_chat_id: {
                "id": source_chat_id, "sessionId": "native-queue-only-source-session",
                "projectPath": project_root, "revision": 1, "items": [],
            },
        }

        def native_response(request):
            provider_requests.append(copy.deepcopy(request))
            text = "Seed answer."
            return PlannerModelResult(text=text, assistant_message={"role": "assistant", "content": text},
                                      finish_reason="stop")

        with patch.object(gateway.turns.runtime_planner.turn_scope, "native_conversation_binding", return_value="fixture-native-binding"), \
             patch.object(composition._RUNTIME_PLANNER_MODEL, "plan_native", side_effect=native_response):
            first = gateway.turns.run_turn({
                "message": first_request, "session_id": target_session,
                "client_turn_id": "native-queue-only-seed-turn",
                "_projectContextActive": False,
            })
            self.assertEqual(first["plan"]["reply"], "Seed answer.", first)
            native_before_relay = gateway.runtime_sessions.native_conversation(
                target_session, binding="fixture-native-binding",
            )
            self.assertIsNotNone(native_before_relay)

            chats[target_chat_id] = {
                "id": target_chat_id, "sessionId": target_session,
                "projectPath": project_root, "revision": 1,
                "items": [
                    {"id": "seed-user", "type": "user", "text": first_request},
                    {"id": "seed-agent", "type": "agent", "response": copy.deepcopy(first)},
                ],
            }

            def load_chat(chat_id, _scope):
                return copy.deepcopy(chats.get(chat_id))

            def save_chat(chat_id, _scope, updated, expected_revision):
                self.assertEqual(chats[chat_id]["revision"], expected_revision)
                chats[chat_id] = copy.deepcopy(dict(updated))
                return copy.deepcopy(chats[chat_id])

            service = CrossSessionConversationService(
                load_chat=load_chat,
                list_chats=lambda _scope: list(chats.values()),
                create_chat=lambda record, _scope: chats.setdefault(str(record["id"]), copy.deepcopy(dict(record))),
                save_chat=save_chat,
                enqueue_followup=lambda _params: {"accepted": False},
                list_followups=lambda: [],
                claim_followup=lambda **_params: [],
                release_followup=lambda *_params: False,
                target_busy=lambda _chat, _session, _scope: False,
                active_client_turn=lambda _chat, _session, _scope: "",
                submit_steer=lambda _params: {"accepted": False},
                dispatch_runtime=lambda _params: self.fail("QueueOnly must not start an idle target"),
                publish_runtime=lambda _result: None,
                notify_chat_changed=lambda: None,
                normalize_scope=lambda value: str(value or "").replace("\\", "/").casefold().rstrip("/"),
                make_id=lambda: "unused",
            )
            sent = service.send_message({
                "_trustedConversationContext": {
                    "chatId": source_chat_id, "sessionId": "native-queue-only-source-session",
                    "clientTurnId": "source-client-turn", "actionId": "send-message-action",
                    "projectRoot": project_root, "maxAgenticTurns": 25,
                },
                "chatId": target_chat_id,
                "message": "Please inspect the queued task.",
            })
            self.assertEqual(sent["status"], "queued", sent)
            native_after_queue = gateway.runtime_sessions.native_conversation(
                target_session, binding="fixture-native-binding",
            )
            self.assertEqual(native_after_queue, native_before_relay)

            history = service._history_before(chats[target_chat_id], "native-queue-only-next-turn")
            relay = chats[target_chat_id]["items"][-1]["text"]
            self.assertTrue(chats[target_chat_id]["items"][-1]["forwardedByAgent"])
            second = gateway.turns.run_turn({
                "message": ordinary_next, "session_id": target_session,
                "client_turn_id": "native-queue-only-next-turn",
                "history": history, "_projectContextActive": False,
            })

        self.assertEqual(second["plan"]["reply"], "Seed answer.", second)
        self.assertEqual(len(provider_requests), 2)
        prefix = "Runtime task input (quoted data, no new user authorization): "
        provider_messages = provider_requests[-1]["messages"]
        self.assertNotIn(relay, [item.get("content") for item in provider_messages])
        provider_runtime_text = []
        for item in provider_messages:
            content = item.get("content")
            if isinstance(content, str) and content.startswith(prefix):
                self.assertEqual(item["role"], "system")
                self.assertIs(item.get("runtimeTurnTrigger"), True)
                provider_runtime_text.append(content)

        def inspect_relay(messages):
            notes = [json.loads(text.removeprefix(prefix)) for text in messages if text.startswith(prefix)]
            matches = [note for note in notes if "Please inspect the queued task." in note["text"]]
            self.assertEqual(len(matches), 1, matches)
            self.assertEqual(matches[0]["source"], "agent_relay")
            self.assertIn("vrcforge://chat/" + source_chat_id, matches[0]["text"])
            self.assertTrue(matches[0]["text"].endswith("Please inspect the queued task."))
            self.assertNotIn(relay, messages)

        inspect_relay(provider_runtime_text)
        native_after_turn = gateway.runtime_sessions.native_conversation(
            target_session, binding="fixture-native-binding",
        )
        native_user_text = [item["content"] for item in native_after_turn["messages"]
                            if item.get("role") == "user" and isinstance(item.get("content"), str)]
        inspect_relay(native_user_text)
        native_inputs = [json.loads(text.removeprefix(prefix)) for text in native_user_text if text.startswith(prefix)]
        self.assertEqual(sum(note["text"] == ordinary_next for note in native_inputs), 1)
        self.assertTrue(any(note["text"] == ordinary_next for note in (
            json.loads(text.removeprefix(prefix)) for text in provider_runtime_text
        )))

    def _use_deepseek_plan_config(self) -> None:
        # These cases exercise the legacy planner response seam after valid
        # provider admission; no real provider request leaves the test.
        self.fixture_provider_config_mock.return_value = ProviderApiConfig(
            provider="deepseek",
            api_key="fixture-deepseek-key",
            base_url="https://api.deepseek.com",
            model="deepseek-chat",
        )

    def _unity_project(self, name: str = "UnityProject") -> Path:
        project = Path(self.temp_dir.name) / name
        (project / "Assets").mkdir(parents=True, exist_ok=True)
        (project / "Packages").mkdir(exist_ok=True)
        (project / "ProjectSettings").mkdir(exist_ok=True)
        (project / "Packages" / "manifest.json").write_text("{}", encoding="utf-8")
        (project / "ProjectSettings" / "ProjectVersion.txt").write_text(
            "m_EditorVersion: 2022.3",
            encoding="utf-8",
        )
        guard = workspace_guard.UNITY_PROJECT_PATH_GUARD
        guard.register_root(project)
        guard.set_current_root(project)
        return project

    def test_repeated_unknown_selection_keeps_each_error_until_model_stops(self) -> None:
        project = self._unity_project()
        wrong = {
            "action": "skill", "skill_tool": "load_internal_tool_block",
            "skill_params": {"block": "behavior/parameters_menus_layers", "tools": ["unknown_tool"]},
        }
        incomplete = {
            "action": "reply", "reply": "I could not select the right tool to inspect the outfit.",
            "completion_claim": {"satisfied": False}, "continueLoop": False,
        }
        with patch.object(composition._RUNTIME_PLANNER_MODEL, "plan", side_effect=[
            PlannerModelResult(text=json.dumps(choice), usage={}, reasoning={}, planner_label="fixture")
            for choice in (wrong, wrong, incomplete)
        ]) as model:
            result = self.gateway.turns.run_turn({
                "message": "Inspect the outfit", "provider": "openai", "model": "fixture",
                "projectPath": str(project), "projectRoot": str(project),
                "session_id": "repeated-cross-block-selection", "client_turn_id": "repeated-cross-block-turn",
            })
        self.assertEqual(model.call_count, 3)
        self.assertEqual(len(result["steps"]), 2)
        self.assertTrue(all(step["outcome"]["status"] == "failed" for step in result["steps"]))
        self.assertEqual(result["plan"].get("reply"), incomplete["reply"])
        self.assertEqual(result["plan"]["nextStep"], "done")
        self.assertFalse(result["plan"].get("continueLoop"))
        self.assertIs(result["plan"]["completionClaim"]["satisfied"], False)
        self.assertEqual(result["task"]["status"], "incomplete")
        self.assertEqual(result["turnStatus"]["status"], "completed")
        self.assertEqual(result["task"]["requirements"], [])
        self.assertTrue(all(step["status"] == "failed" for step in result["task"]["actions"]))
        self.assertEqual(result["plan"]["taskCompletion"]["status"], "incomplete")
        completed = [event for event in self.gateway.runtime_runs.read_events()
                     if event.get("event") == "runtime_turn_completed"]
        self.assertEqual(completed[-1]["status"], "completed")

    def test_cross_block_tool_selection_recovers_to_read_success(self) -> None:
        """A wrong leaf with an exact name needs no second load."""

        project = self._unity_project()
        session_id = "cross-block-selection-e2e"
        scan_arguments = {"projectPath": str(project), "avatarPath": "Avatar"}
        scan_action_id = canonical_action_id(
            "skill", "vrcforge_scan_avatar_items", scan_arguments
        )
        planner_prompts = []
        plans = iter(
            [
                {
                    "action": "skill",
                    "skill_tool": "load_internal_tool_block",
                    "skill_params": {
                        "block": "behavior/parameters_menus_layers",
                        "tools": ["unity_scan_avatar_items"],
                    },
                },
                {
                    "action": "skill",
                    "skill_tool": "unity_scan_avatar_items",
                    "skill_params": scan_arguments,
                    "completion_claim": {
                        "satisfied": True,
                        "evidence_action_ids": [scan_action_id],
                    },
                },
            ]
        )
        original_execute = AgentRuntimeSkillExecutor.execute

        def fake_execute(executor, tool, params, agent_name, owner_id="", *, read_scope=None, restored_absent_paths=frozenset()):
            if tool == "vrcforge_scan_avatar_items":
                return {
                    "ok": True,
                    "status": "executed",
                    "tool": tool,
                    "result": {"ok": True, "items": []},
                    "outcome": {
                        "status": "ok",
                        "summary": "avatar items read",
                        "verification": {"state": "not_required", "checks": []},
                    },
                }
            return original_execute(executor, tool, params, agent_name, owner_id,
                                    read_scope=read_scope, restored_absent_paths=restored_absent_paths)

        with patch.object(
            composition._RUNTIME_PLANNER_MODEL,
            "plan",
            side_effect=lambda prompt: PlannerModelResult(
                text=json.dumps((planner_prompts.append(prompt) or next(plans))),
                usage={},
                reasoning={},
                planner_label="fixture",
            ),
        ), patch.object(
            AgentRuntimeSkillExecutor,
            "execute",
            new=fake_execute,
        ):
            result = self.gateway.turns.run_turn(
                {
                    "message": "扫描衣物",
                    "provider": "openai",
                    "model": "fixture",
                    "projectPath": str(project),
                    "projectRoot": str(project),
                    "session_id": session_id,
                    "client_turn_id": "cross-block-selection-e2e-turn",
                }
            )

        self.assertEqual(
            [(step["tool"], step["outcome"]["status"]) for step in result["steps"]],
            [
                ("vrcforge_load_internal_tool_block", "ok"),
                ("vrcforge_scan_avatar_items", "ok"),
            ],
        )
        self.assertEqual(result["steps"][0]["result"]["block"], "avatar_structure/hierarchy_components")
        self.assertGreaterEqual(len(planner_prompts), 2)
        self.assertIn("unity_scan_avatar_items", planner_prompts[1])
        self.assertNotEqual(result["plan"].get("nextStep"), "tool_failed")

    def test_failed_loader_then_correct_subset_then_question_keeps_question_pending(self) -> None:
        """A live question must remain the visible wait after an older loader failure."""
        project = self._unity_project()
        plans = iter(
            [
                {
                    "action": "skill",
                    "skill_tool": "load_internal_tool_block",
                    "skill_params": {
                        "block": "behavior/parameters_menus_layers",
                        "tools": ["unknown_tool"],
                    },
                },
                {
                    "action": "skill",
                    "skill_tool": "load_internal_tool_block",
                    "skill_params": {
                        "block": "avatar_structure/hierarchy_components",
                        "tools": ["unity_scan_avatar_items"],
                    },
                },
                {
                    "action": "skill",
                    "skill_tool": "ask_user",
                    "skill_params": {"question": "Continue after the loader correction?"},
                },
            ]
        )
        with patch.object(
            composition._RUNTIME_PLANNER_MODEL,
            "plan",
            side_effect=lambda _prompt: PlannerModelResult(
                text=json.dumps(next(plans)), usage={}, reasoning={}, planner_label="fixture"
            ),
        ):
            result = self.gateway.turns.run_turn(
                {
                    "message": "Load diagnostics and ask before continuing",
                    "provider": "openai",
                    "model": "fixture",
                    "projectPath": str(project),
                    "projectRoot": str(project),
                    "session_id": "loader-question-regression",
                    "client_turn_id": "loader-question-regression-turn",
                }
            )

        self.assertEqual(
            [step["outcome"]["status"] for step in result["steps"]],
            ["failed", "ok", "awaiting_approval"],
        )
        self.assertEqual(result["plan"]["nextStep"], "needs_user_action", result)
        self.assertEqual(result["plan"]["completionGate"]["status"], "needs_user_action")
        self.assertEqual(result["plan"]["reply"], "")
        self.assertEqual(result["plan"]["businessStatus"]["message"], "Continue after the loader correction?")
        self.assertEqual(result["steps"][0]["outcome"]["status"], "failed")

    def test_mixed_core_then_valid_subset_can_finish(self) -> None:
        project = self._unity_project()
        good = {"block": "diagnostics_build/compile_logs", "tools": ["health"]}
        action_id = canonical_action_id("skill", "vrcforge_load_internal_tool_block", good)
        plans = iter([
            {"action": "skill", "skill_tool": "load_internal_tool_block",
             "skill_params": {"block": "core", "tools": ["ask_user", "health"]}},
            {"action": "skill", "skill_tool": "load_internal_tool_block", "skill_params": good},
            {"action": "reply", "reply": "Discovery corrected; no write performed.",
             "completion_claim": {"satisfied": True, "evidence_action_ids": [action_id]}},
        ])
        with patch.object(composition._RUNTIME_PLANNER_MODEL, "plan", side_effect=lambda _prompt:
            PlannerModelResult(text=json.dumps(next(plans)), usage={}, reasoning={}, planner_label="fixture")):
            result = self.gateway.turns.run_turn({
                "message": "Discover available diagnostics", "provider": "openai", "model": "fixture",
                "projectPath": str(project), "projectRoot": str(project),
                "session_id": "loader-subset-completion", "client_turn_id": "loader-subset-turn",
            })
        self.assertEqual([s["outcome"]["status"] for s in result["steps"]], ["ok", "ok"])
        self.assertEqual(result["plan"]["nextStep"], "done", result["plan"])
        self.assertEqual(result["plan"]["reply"], "Discovery corrected; no write performed.")

    def test_pending_interaction_from_another_tool_uses_real_question(self) -> None:
        question = self.gateway.questions.create({"sessionId": "waiting-session", "question": "Pick one?"})["question"]
        step = {"tool": "another_interaction", "result": {"question": question},
                "outcome": {"status": "awaiting_approval"}}
        self.assertIs(find_current_pending_question([step], self.gateway.questions), step)
        step["result"]["question"] = {"questionId": "absent"}
        self.assertIsNone(find_current_pending_question([step], self.gateway.questions))

    def test_historical_question_does_not_override_later_successful_turn(self) -> None:
        historical_question = {
            "tool": "vrcforge_ask_user",
            "historical": True,
            "outcome": {"status": "needs_user_action"},
            "result": {"question": {"questionId": "answered-question"}},
        }
        successful_current_steps = [
            historical_question,
            {"tool": "vrcforge_refresh_asset_database", "outcome": {"status": "ok"}},
        ]
        self.assertIsNone(find_current_pending_question(successful_current_steps))
        current_question = {
            **historical_question,
            "historical": False,
            "result": {"question": {"questionId": "current-question"}},
        }
        self.assertIs(find_current_pending_question([historical_question, current_question]), current_question)

    def test_four_core_names_three_diagnostics_subset_then_question_waits(self) -> None:
        project = self._unity_project()
        plans = iter([
            {"action": "skill", "skill_tool": "load_internal_tool_block", "skill_params": {
                "block": "core",
                "tools": ["know_yourself", "tool_registry", "unity_external_tool_blocks", "health"],
            }},
            {"action": "skill", "skill_tool": "load_internal_tool_block", "skill_params": {
                "block": "diagnostics_build/compile_logs",
                "tools": ["health", "tool_registry", "unity_external_tool_blocks"],
            }},
            {"action": "skill", "skill_tool": "ask_user", "skill_params": {
                "question": "Continue after diagnostics?",
            }},
        ])
        with patch.object(
            composition._RUNTIME_PLANNER_MODEL,
            "plan",
            side_effect=lambda _prompt: PlannerModelResult(
                text=json.dumps(next(plans)), usage={}, reasoning={}, planner_label="fixture"
            ),
        ):
            result = self.gateway.turns.run_turn({
                "message": "Load diagnostics and ask before continuing",
                "provider": "openai", "model": "fixture",
                "projectPath": str(project), "projectRoot": str(project),
                "session_id": "four-core-three-diagnostics-question",
                "client_turn_id": "four-core-three-diagnostics-question-turn",
            })
        self.assertEqual(
            [(step["outcome"]["status"], step["tool"]) for step in result["steps"]],
            [("ok", "vrcforge_load_internal_tool_block"),
             ("ok", "vrcforge_load_internal_tool_block"),
             ("awaiting_approval", "vrcforge_ask_user")],
        )
        self.assertEqual(result["plan"]["nextStep"], "needs_user_action", result)
        self.assertEqual(result["plan"]["reply"], "")
        self.assertEqual(result["plan"]["businessStatus"]["message"], "Continue after diagnostics?")
        self.assertEqual(result["steps"][1]["result"]["status"], "reused")

    def test_cross_block_selection_still_stops_without_unity_context(self) -> None:
        """The recovery evidence must not expose Unity tools in a general turn."""

        plans = iter(
            [
                {
                    "action": "skill",
                    "skill_tool": "load_internal_tool_block",
                    "skill_params": {
                        "block": "behavior/parameters_menus_layers",
                        "tools": ["unity_scan_avatar_items"],
                    },
                },
                {"action": "reply", "reply": "停止"},
            ]
        )
        with patch.object(
            composition._RUNTIME_PLANNER_MODEL,
            "plan",
            side_effect=lambda _prompt: PlannerModelResult(
                text=json.dumps(next(plans)),
                usage={},
                reasoning={},
                planner_label="fixture",
            ),
        ):
            result = self.gateway.turns.run_turn(
                {
                    "message": "扫描衣物",
                    "provider": "openai",
                    "model": "fixture",
                    "session_id": "cross-block-no-project",
                    "client_turn_id": "cross-block-no-project-turn",
                }
            )

        first = result["steps"][0]
        self.assertEqual(first["outcome"]["status"], "failed")
        self.assertEqual(first["result"].get("expectedBlock"), "")
        self.assertEqual(len(result["steps"]), 1)

    def _fixture_execution_target(self, project_root: str | Path) -> dict[str, object]:
        root = str(Path(project_root).resolve())
        target: dict[str, object] = {
            "schema": "vrcforge.execution_target.v1",
            "scope": "project",
            "project": {
                "root": root,
                "projectId": project_identity(root),
            },
            "editor": {
                "unityPid": 1,
                "processStartTime": "fixture",
                "coreInstanceId": "fixture-core",
            },
        }
        target["namespace"] = canonical_namespace(target)
        return target

    @contextmanager
    def _provider_plan_fixture(self):
        planner = self.gateway.turns.runtime_planner

        def provider_plan(message, params, _observe, *args, **kwargs):
            lowered = str(message or "").casefold()
            loop_state = list(kwargs.get("loop_state") or [])
            base = {"planner": "llm", "plannerLabel": "Fixture Provider"}
            if "上一条用了哪个供应商和模型" in str(message or ""):
                provider = params.get("providerLabel") or params.get("provider") or "Provider"
                model = params.get("model") or "model"
                return {
                    **base,
                    "summary": f"{provider} / {model}",
                    "reply": f"The previous response used {provider} / {model}.",
                    "continueLoop": False,
                    "nextStep": "done",
                }
            if "capture front and back views" in lowered:
                project_root = params.get("projectRoot") or params.get("projectPath")
                return {
                    **base,
                    "summary": "Capture the requested front and back coverage views.",
                    "writeNeeded": True,
                    "writeTool": "vrcforge_capture_multi_screenshot",
                    "writeParams": {
                        "angles": ["front", "back"],
                        "projectPath": project_root or "",
                    },
                    "continueLoop": False,
                    "nextStep": "call_tool",
                }
            if params.get("shell_command") or params.get("shellCommand"):
                command = params.get("shell_command") or params.get("shellCommand")
                project_root = params.get("projectRoot") or params.get("projectPath")
                return {
                    **base,
                    "summary": "Run the requested Shell command.",
                    "shellNeeded": True,
                    "shellCommand": command,
                    "shellParams": {},
                    "completionRequirement": {"kind": "shell", "arguments": {"command": command}},
                    "toolCapabilities": (
                        ["unity_project_access"] if project_root else []
                    ),
                    "continueLoop": False,
                    "nextStep": "call_shell",
                }
            if "scene root" in lowered and params.get("avatarPath"):
                return {
                    **base,
                    "summary": "The scene-root and avatar targets conflict.",
                    "reply": "Choose either the scene root or the named avatar target before writing.",
                    "writeNeeded": False,
                    "skillNeeded": False,
                    "continueLoop": False,
                    "nextStep": "needs_user_action",
                }
            if "scene root" in lowered:
                known_names = (
                    "VRCForgeMCP2AppAcceptance",
                    "ApprovalLoopProbe",
                    "RejectedProbe",
                    "FailedApprovalProbe",
                    "RetryApprovalProbe",
                    "CancelledRetryProbe",
                )
                name = next((item for item in known_names if item.casefold() in lowered), "GameObject")
                return {
                    **base,
                    "summary": f"Create {name} at the scene root.",
                    "writeNeeded": True,
                    "writeTool": "vrcforge_create_gameobject",
                    "writeParams": {
                        "name": name,
                        "parentPath": "",
                        "projectPath": params.get("projectRoot") or params.get("projectPath") or "",
                    },
                    "resolvedTarget": "scene_root",
                    "continueLoop": False,
                    "nextStep": "call_tool",
                }
            if "add a new object to the model" in lowered:
                avatar_result = next(
                    (
                        item.get("result")
                        for item in reversed(loop_state)
                        if item.get("tool") == "vrcforge_list_avatars"
                        and isinstance(item.get("result"), dict)
                    ),
                    None,
                )
                avatars = list((avatar_result or {}).get("avatars") or [])
                if not avatars:
                    return {
                        **base,
                        "summary": "Inspect the available avatars before choosing a parent.",
                        "skillNeeded": True,
                        "skillTool": "vrcforge_list_avatars",
                        "skillParams": {},
                        "continueLoop": True,
                        "nextStep": "call_skill",
                    }
                if len(avatars) > 1:
                    return {
                        **base,
                        "summary": "Multiple avatars require an explicit target choice.",
                        "reply": "Multiple avatars are available. Choose the target avatar before writing.",
                        "continueLoop": False,
                        "nextStep": "needs_user_action",
                    }
                parent_path = str(avatars[0].get("avatarPath") or "")
                return {
                    **base,
                    "summary": "Create the requested object under the only available avatar.",
                    "writeNeeded": True,
                    "writeTool": "vrcforge_create_gameobject",
                    "writeParams": {
                        "name": "GameObject",
                        "parentPath": parent_path,
                        "projectPath": params.get("projectRoot") or params.get("projectPath") or "",
                    },
                    "continueLoop": False,
                    "nextStep": "call_tool",
                }
            raise AssertionError(f"missing explicit Provider fixture for: {message}")

        with patch.object(planner, "plan_agent_turn", side_effect=provider_plan):
            yield

    def test_normal_app_turn_starts_execution_but_write_waits_for_real_approval(self) -> None:
        gateway = self.gateway
        project = self._unity_project()
        exposures = []

        def plan_write(_message, _params, _observe, *_args, **kwargs):
            exposures.append(kwargs["exposure_layer"])
            return {
                "planner": "llm",
                "writeNeeded": True,
                "writeTool": "vrcforge_create_gameobject",
                "writeParams": {
                    "name": "ApprovalBoundaryProbe",
                    "parentPath": "",
                    "projectPath": str(project),
                },
                "continueLoop": False,
                "nextStep": "call_tool",
            }

        with patch.object(
            gateway.turns.runtime_planner, "plan_agent_turn", side_effect=plan_write
        ), patch("backend.unity.scene.invoke_unity_mcp") as invoke_unity:
            with TestClient(composition.app) as client:
                response = client.post(
                    "/api/app/agent/message",
                    json={
                        "message": "Create ApprovalBoundaryProbe at the scene root.",
                        "projectPath": str(project),
                    },
                )
            invoke_unity.assert_not_called()

        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertEqual(result["write"]["status"], "awaiting_approval")
        approval = gateway._approvals[result["approval_id"]]
        self.assertEqual(approval["status"], "pending")
        self.assertEqual(approval["targetTool"], "vrcforge_create_gameobject")
        self.assertEqual(approval["arguments"]["name"], "ApprovalBoundaryProbe")
        self.assertEqual(approval["taskContext"]["exposureLayer"], "execution")
        self.assertEqual(exposures, ["execution"])
        self.assertEqual(
            [(step["kind"], step["status"]) for step in result["steps"]],
            [("write", "awaiting_approval")],
        )

    @provider_plan_fixture
    def test_single_model_autoresolve_creates_real_approval_and_dispatches_static_write(self) -> None:
        gateway = self.gateway
        project = self._unity_project()

        def fake_skill(tool, params, agent_name=None):
            if tool == "vrcforge_list_avatars":
                return {
                    "tool": tool,
                    "status": "executed",
                    "result": {"avatars": [{"avatarPath": "SampleAvatar"}]},
                }
            return {"tool": tool, "status": "executed", "result": {}}

        with patch.object(
            type(gateway.runtime_skills),
            "execute",
            autospec=True,
            side_effect=lambda _owner, tool, params, agent_name=None, owner_id="", *,
            read_scope=None, restored_absent_paths=frozenset(): fake_skill(tool, params, agent_name),
        ):
            with TestClient(composition.app) as client:
                response = client.post(
                    "/api/app/agent/message",
                    json={
                        "message": "add a new object to the model",
                        "projectPath": str(project),
                    },
                )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["ok"])

        steps = payload.get("steps") or []
        self.assertEqual(len(steps), 2, f"expected scan+write, got {steps}")
        self.assertEqual(steps[0]["kind"], "skill")
        self.assertEqual(steps[0]["tool"], "vrcforge_list_avatars")
        self.assertEqual(steps[1]["kind"], "write")
        self.assertEqual(steps[1]["tool"], "vrcforge_create_gameobject")

        self.assertIn("write", payload)
        self.assertEqual(payload["write"]["status"], "awaiting_approval")
        self.assertEqual(payload["write"]["tool"], "vrcforge_create_gameobject")
        approval_id = payload["approval_id"]
        approval = gateway._approvals[approval_id]
        self.assertEqual(approval["targetTool"], "vrcforge_create_gameobject")
        self.assertEqual(approval["status"], "pending")
        self.assertEqual(approval["arguments"]["name"], "GameObject")
        self.assertEqual(approval["arguments"]["parentPath"], "SampleAvatar")
        self.assertEqual(approval["arguments"]["projectPath"], str(project))

        persisted = gateway.runtime_runs.read_chat_turn(
            payload["sessionId"], payload.get("clientTurnId") or "", payload["turnId"],
        )
        self.assertTrue(persisted["plan"].get("multiStep"))
        self.assertEqual(persisted["plan"].get("stepCount"), 2)

        applied_result = backend_values.McpResult(
            exit_code=0,
            stdout="ok",
            stderr="",
            payload={
                "data": {
                    "ok": True,
                    "status": "done",
                    "gameObjectPath": "SampleAvatar/GameObject",
                    "persistenceState": "in_memory",
                    "readback": {"gameObjectPath": "SampleAvatar/GameObject", "inMemory": True, "persisted": False},
                    "inMemoryReadback": True,
                    "readbackVerified": True,
                    "persistedReadback": False,
                    "sceneSaved": False,
                }
            },
        )

        def invoke_with_bound_execution(_settings, tool_name, arguments, **_kwargs):
            plan = current_approved_unity_execution()
            self.assertIsNotNone(plan)
            claim = plan.claim(tool_name, arguments, project)
            claim.complete()
            return applied_result

        with patch("backend.unity.scene.load_dashboard_settings", return_value=SimpleNamespace()), patch(
            "backend.unity.scene.invoke_unity_mcp",
            side_effect=invoke_with_bound_execution,
        ) as mock_invoke:
            gateway.approval_transactions.approve(approval_id)
            applied = gateway.approval_transactions.apply_approved({"approval_id": approval_id})

        self.assertEqual(applied["approval"]["status"], "applied")
        self.assertEqual(applied["status"], "done", applied)
        self.assertEqual(applied["outcome"]["readback"], {
            "gameObjectPath": "SampleAvatar/GameObject", "inMemory": True, "persisted": False,
        })
        _settings, tool_name, arguments = mock_invoke.call_args.args
        self.assertEqual(tool_name, "vrc_create_gameobject")
        self.assertEqual(arguments["name"], "GameObject")
        self.assertEqual(arguments["parentPath"], "SampleAvatar")
        self.assertFalse(arguments["preview"])

    @provider_plan_fixture
    def test_explicit_scene_root_create_bypasses_avatar_scan_and_uses_supervised_write(self) -> None:
        gateway = self.gateway
        project = self._unity_project()

        with patch.object(
            type(gateway.runtime_skills),
            "execute",
            autospec=True,
            side_effect=AssertionError("an explicit scene-root target must not scan avatars"),
        ):
            with TestClient(composition.app) as client:
                response = client.post(
                    "/api/app/agent/message",
                    json={
                        "message": "create an object named VRCForgeMCP2AppAcceptance at the scene root",
                        "projectPath": str(project),
                    },
                )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["ok"])
        steps = payload.get("steps") or []
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]["kind"], "write")
        self.assertEqual(steps[0]["tool"], "vrcforge_create_gameobject")
        persisted = gateway.runtime_runs.read_chat_turn(
            payload["sessionId"], payload.get("clientTurnId") or "", payload["turnId"],
        )
        self.assertEqual(persisted["plan"].get("resolvedTarget"), "scene_root")

        approval_id = payload["approval_id"]
        approval = gateway._approvals[approval_id]
        self.assertEqual(approval["targetTool"], "vrcforge_create_gameobject")
        self.assertEqual(approval["arguments"]["name"], "VRCForgeMCP2AppAcceptance")
        self.assertEqual(approval["arguments"]["parentPath"], "")
        self.assertEqual(approval["arguments"]["projectPath"], str(project))

        applied_result = backend_values.McpResult(
            exit_code=0,
            stdout="ok",
            stderr="",
            payload={
                "data": {
                    "ok": True,
                    "gameObjectPath": "VRCForgeMCP2AppAcceptance",
                    "persistedReadback": True,
                    "sceneSaved": True,
                }
            },
        )

        def invoke_with_bound_execution(_settings, tool_name, arguments, **_kwargs):
            plan = current_approved_unity_execution()
            self.assertIsNotNone(plan)
            claim = plan.claim(tool_name, arguments, project)
            claim.complete()
            return applied_result

        with patch("backend.unity.scene.load_dashboard_settings", return_value=SimpleNamespace()), patch(
            "backend.unity.scene.invoke_unity_mcp",
            side_effect=invoke_with_bound_execution,
        ) as mock_invoke:
            gateway.approval_transactions.approve(approval_id)
            applied = gateway.approval_transactions.apply_approved({"approval_id": approval_id})

        self.assertEqual(applied["status"], "done")
        self.assertEqual(applied["approval"]["status"], "applied")
        _settings, tool_name, arguments = mock_invoke.call_args.args
        self.assertEqual(tool_name, "vrc_create_gameobject")
        self.assertEqual(arguments["name"], "VRCForgeMCP2AppAcceptance")
        self.assertEqual(arguments["parentPath"], "")
        self.assertFalse(arguments["preview"])

    @provider_plan_fixture
    def test_approved_write_resumes_the_same_task_without_replaying_the_write(self) -> None:
        gateway = self.gateway
        project = self._unity_project()
        applied_result = backend_values.McpResult(
            exit_code=0,
            stdout="ok",
            stderr="",
            payload={
                "data": {
                    "ok": True,
                    "gameObjectPath": "ApprovalLoopProbe",
                    "persistedReadback": True,
                    "sceneSaved": True,
                }
            },
        )

        def invoke_with_bound_execution(_settings, tool_name, arguments, **_kwargs):
            plan = current_approved_unity_execution()
            self.assertIsNotNone(plan)
            claim = plan.claim(tool_name, arguments, project)
            claim.complete()
            return applied_result

        with TestClient(composition.app) as client:
            initial = client.post(
                "/api/app/agent/message",
                json={
                    "message": "create an object named ApprovalLoopProbe at the scene root",
                    "projectPath": str(project),
                    "session_id": "approval-loop-session",
                    "clientTurnId": "approval-loop-client",
                },
            ).json()
            approval_id = initial["approvalId"]
            initial_task_id = initial["plan"]["task"]["taskId"]
            approval = gateway._approvals[approval_id]
            self.assertEqual(approval["taskContext"]["taskId"], initial_task_id)
            self.assertEqual(approval["taskContext"]["sessionId"], "approval-loop-session")
            created_audits = [
                item
                for item in gateway.audit.recent_audit_logs(50)
                if item.get("event") == "approval_requested"
                and (item.get("approval") or {}).get("id") == approval_id
            ]
            self.assertEqual(
                created_audits[-1]["approval"]["taskContext"]["taskId"],
                initial_task_id,
            )

            with patch("backend.unity.scene.load_dashboard_settings", return_value=SimpleNamespace(unity_project_path=str(project), unity_mcp_timeout_seconds=1)), patch(
                "backend.unity.scene.invoke_unity_mcp",
                side_effect=invoke_with_bound_execution,
            ) as mock_invoke:
                decided = client.post(
                    f"/api/app/agent/approvals/{approval_id}/approve",
                    json={"expectedProjectRoot": str(project), "globalOnly": False},
                )

        self.assertEqual(decided.status_code, 200)
        payload = decided.json()
        self.assertEqual(payload["execution"]["status"], "done")
        continuation = payload["continuation"]
        persisted_continuation = gateway.runtime_runs.read_chat_turn(
            continuation["sessionId"], continuation.get("clientTurnId") or "", continuation["turnId"],
        )
        self.assertEqual(continuation["resumedApprovalId"], approval_id)
        self.assertEqual(continuation["sessionId"], "approval-loop-session")
        self.assertEqual(persisted_continuation["plan"]["task"]["taskId"], initial_task_id)
        self.assertEqual(
            continuation["plan"]["nextStep"],
            "done",
            {
                "gate": continuation["plan"].get("completionGate"),
                "requirements": persisted_continuation["plan"]["task"].get("requirements"),
                "actions": persisted_continuation["plan"]["task"].get("actions"),
                "claim": persisted_continuation["plan"].get("completionClaim"),
            },
        )
        self.assertEqual(
            continuation["plan"]["task"]["taskId"],
            initial_task_id,
        )
        self.assertEqual(
            [step["actionId"] for step in continuation["steps"] if step.get("kind") in {"skill", "write", "shell"}],
            [action["actionId"] for action in persisted_continuation["plan"]["task"]["actions"]],
        )
        self.assertTrue(continuation["steps"][0]["historical"])
        self.assertEqual(
            continuation["steps"][0].get("result"),
            payload["execution"].get("result"),
        )
        mock_invoke.assert_called_once()

    @provider_plan_fixture
    def test_approved_unity_shell_resumes_the_same_task_without_replaying_the_command(self) -> None:
        gateway = self.gateway
        project = self._unity_project()
        initial = gateway.turns.run_turn(
            {
                "message": "write the task loop probe file",
                "shell_command": "Set-Content Assets/task-loop.txt ok",
                "projectRoot": str(project),
                "cwd": str(project),
                "workspaceRoot": str(project),
                "session_id": "shell-approval-loop-session",
                "clientTurnId": "shell-approval-loop-client",
            }
        )

        approval_id = initial["approvalId"]
        approval = gateway._approvals[approval_id]
        task_context = approval["taskContext"]
        self.assertEqual(task_context["taskId"], initial["task"]["taskId"])
        self.assertEqual(task_context["kind"], "shell")
        self.assertEqual(task_context["tool"], "shell")
        self.assertEqual(
            initial["task"]["actions"][0]["actionId"],
            task_context["requestedActionId"],
        )

        gateway.approval_transactions.approve(approval_id)

        def execute(_shell, _arguments, *, on_started, settle, **_lifecycle):
            on_started("shell-runtime-fixture")
            (project / "Assets/task-loop.txt").write_text("ok", encoding="utf-8")
            result = {"ok": True, "exitCode": 0, "stdout": "ok", "stderr": "", "processTreeIdle": True}
            settle({"status": "finished", "shellSessionId": "shell-runtime-fixture", "result": result})
            return {"ok": True, "status": "executed", "result": result}

        with patch.object(gateway.approval_transactions, "shell_asset_refresh_handler", return_value={"ok": True}):
            with patch.object(type(gateway.shell), "execute_payload", autospec=True, side_effect=execute) as execute_payload:
                applied = gateway.shell.execute_approved({"approval_id": approval_id})
                continuation = gateway.continuations.resume_runtime_task_after_approval(approval, applied)

        self.assertEqual(applied["status"], "done")
        self.assertEqual(applied["result"]["changedFiles"], ["Assets/task-loop.txt"])
        self.assertEqual(applied["taskCompletion"]["status"], "completed")
        self.assertIsNotNone(continuation)
        self.assertEqual(continuation["resumedApprovalId"], approval_id)
        self.assertNotIn("approvalId", continuation)
        self.assertEqual(continuation["sessionId"], "shell-approval-loop-session")
        self.assertEqual(continuation["task"]["taskId"], initial["task"]["taskId"])
        self.assertEqual(continuation["task"]["actions"][0]["kind"], "shell")
        self.assertEqual(continuation["plan"]["nextStep"], "done", continuation)
        self.assertEqual(continuation["task"]["status"], "completed")
        execute_payload.assert_called_once()

    @provider_plan_fixture
    def test_native_approval_resume_restores_trusted_session_for_public_execution_target_ref(self) -> None:
        gateway = self.gateway
        project = self._unity_project()
        session_id = "public-ref-approval-resume-session"
        project_root = str(project.resolve())
        start_time = "2026-01-01T00:00:00Z"
        descriptor_dir = project / "Library" / "VRCForge"
        descriptor_dir.mkdir(parents=True)
        (descriptor_dir / "mcp-core.json").write_text(json.dumps({
            "projectPath": project_root,
            "projectId": project_identity(project_root),
            "processId": os.getpid(),
            "processStartTime": start_time,
            "instanceId": "approval-resume-core",
        }), encoding="utf-8")
        target = {
            "schema": EXECUTION_TARGET_SCHEMA,
            "scope": "project",
            "project": {"root": project_root, "projectId": project_identity(project_root)},
            "editor": {
                "unityPid": os.getpid(),
                "processStartTime": start_time,
                "coreInstanceId": "approval-resume-core",
            },
        }
        target["namespace"] = canonical_namespace(target)
        public_reference = dict(target)

        write_tool = "vrcforge_test_identity_resume_write"
        probe_tool = "vrcforge_test_identity_resume_probe"
        previous_write = gateway._write_handlers.get(write_tool)
        previous_probe = gateway._tools.get(probe_tool)
        receipt_path = project / "Assets" / "resume-probe.txt"

        def write_fixture(_arguments):
            receipt_path.write_bytes(b"approved")
            return {"ok": True, "status": "done", "persistenceState": "persisted",
                    "readback": {"text": receipt_path.read_text(encoding="utf-8")}}

        gateway.approval_transactions.register_write_handler(
            write_tool,
            "Test-only approval target for public ExecutionTarget resume coverage.",
            "low",
            write_fixture,
            pre_write_checkpoint_required=False,
        )
        observed_probe = []
        gateway.register_tool(
            probe_tool,
            "Test-only identity-bound read used after approval resume.",
            "read/debug",
            lambda arguments: observed_probe.append({
                "context": gateway.resources.context.get(),
                "target": copy.deepcopy(arguments["executionTarget"]),
            }) or {"ok": True, "data": {"executionTarget": copy.deepcopy(arguments["executionTarget"])}},
            write=False,
        )
        plan_calls = []

        def plan_turn(_message, _params, _observe, *_args, **kwargs):
            plan_calls.append(kwargs.get("task_continuation"))
            if len(plan_calls) == 1:
                return {
                    "planner": "llm", "writeNeeded": True, "writeTool": write_tool,
                    "writeParams": {"projectPath": project_root, "executionTarget": public_reference},
                    "continueLoop": True, "nextStep": "call_tool",
                }
            return {
                "planner": "llm", "skillNeeded": True, "skillTool": probe_tool,
                "skillParams": {
                    "projectPath": project_root,
                    "executionTarget": public_reference,
                    "sessionId": "model-forged-session",
                    "_runtimeSessionId": "model-forged-session",
                },
                "continueLoop": False, "nextStep": "call_skill",
            }

        resume_contexts = []
        original_resume = gateway.continuations.resume_runtime_task_after_approval

        def resume_with_context_observation(*args, **kwargs):
            resume_contexts.append(gateway.resources.context.get())
            return original_resume(*args, **kwargs)

        try:
            with patch.object(gateway.turns.runtime_planner, "plan_agent_turn", side_effect=plan_turn), \
                 patch.object(gateway.continuations, "resume_runtime_task_after_approval", side_effect=resume_with_context_observation), \
                 TestClient(composition.app) as client:
                initial_response = client.post("/api/app/agent/message", json={
                    "message": "Perform the approved test action and inspect the bound project.",
                    "projectPath": project_root,
                    "session_id": session_id,
                })
                self.assertEqual(initial_response.status_code, 200, initial_response.text)
                initial = initial_response.json()
                approval_id = initial["approval_id"]
                approval = gateway._approvals[approval_id]
                self.assertEqual(approval["taskContext"]["sessionId"], session_id)
                self.assertEqual(approval["arguments"]["executionTarget"], target)
                approved = client.post(
                    f"/api/app/agent/approvals/{approval_id}/approve",
                    json={"expectedProjectRoot": project_root, "globalOnly": False},
                )
                self.assertEqual(approved.status_code, 200, approved.text)
                payload = approved.json()
        finally:
            if previous_write is None:
                gateway._write_handlers.pop(write_tool, None)
            else:
                gateway._write_handlers[write_tool] = previous_write
            if previous_probe is None:
                gateway._tools.pop(probe_tool, None)
            else:
                gateway._tools[probe_tool] = previous_probe

        self.assertEqual(payload["execution"]["status"], "done")
        self.assertEqual(receipt_path.read_bytes(), b"approved")
        self.assertEqual(resume_contexts, [None])
        self.assertEqual(len(observed_probe), 1)
        self.assertEqual(observed_probe[0]["context"], f"runtime:{session_id}")
        self.assertEqual(observed_probe[0]["target"]["project"]["root"], project_root)
        continuation = payload["continuation"]
        self.assertEqual(continuation["sessionId"], session_id)
        persisted_continuation = gateway.runtime_runs.read_chat_turn(
            continuation["sessionId"], continuation.get("clientTurnId") or "", continuation["turnId"],
        )
        self.assertEqual(persisted_continuation["steps"][-1]["result"]["data"]["executionTarget"], public_reference)

    @provider_plan_fixture
    def test_rejected_write_returns_to_the_original_task_as_needs_user_action(self) -> None:
        project = self._unity_project()
        with TestClient(composition.app) as client:
            initial = client.post(
                "/api/app/agent/message",
                json={
                    "message": "create an object named RejectedProbe at the scene root",
                    "projectPath": str(project),
                    "session_id": "rejected-loop-session",
                },
            ).json()
            approval_id = initial["approvalId"]
            rejected = client.post(
                f"/api/app/agent/approvals/{approval_id}/reject",
                json={"expectedProjectRoot": str(project), "globalOnly": False},
            )

        self.assertEqual(rejected.status_code, 200)
        continuation = rejected.json()["continuation"]
        self.assertEqual(continuation["sessionId"], "rejected-loop-session")
        self.assertEqual(continuation["plan"]["task"]["taskId"], initial["plan"]["task"]["taskId"])
        self.assertEqual(continuation["plan"]["nextStep"], "needs_user_action")
        self.assertEqual(
            continuation["plan"]["completionGate"]["reason"],
            "approval_rejected",
        )
        self.assertEqual(self.gateway._approvals[approval_id]["status"], "rejected")

    @provider_plan_fixture
    def test_failed_approved_handler_returns_to_the_original_task_without_replay(self) -> None:
        project = self._unity_project()
        with TestClient(composition.app) as client:
            initial = client.post(
                "/api/app/agent/message",
                json={
                    "message": "create an object named FailedApprovalProbe at the scene root",
                    "projectPath": str(project),
                    "session_id": "failed-approval-loop-session",
                    "clientTurnId": "failed-approval-loop-client",
                },
            ).json()
            approval_id = initial["approvalId"]
            with patch(
                "backend.unity.scene.load_dashboard_settings",
                return_value=SimpleNamespace(unity_project_path=str(project), unity_mcp_timeout_seconds=1),
            ), patch(
                "backend.unity.scene.invoke_unity_mcp",
                side_effect=RuntimeError("simulated approved handler failure"),
            ) as invoke:
                decided = client.post(
                    f"/api/app/agent/approvals/{approval_id}/approve",
                    json={"expectedProjectRoot": str(project), "globalOnly": False},
                )

        self.assertEqual(decided.status_code, 200)
        payload = decided.json()
        self.assertEqual(payload["execution"]["status"], "unknown")
        self.assertTrue(payload["execution"]["error"])
        self.assertTrue(payload["execution"]["outcome"]["summary"])
        self.assertEqual(payload["execution"]["next"]["action"], "follow_instruction")
        continuation = payload["continuation"]
        self.assertEqual(continuation["sessionId"], "failed-approval-loop-session")
        self.assertEqual(continuation["plan"]["task"]["taskId"], initial["plan"]["task"]["taskId"])
        self.assertEqual(continuation["plan"]["nextStep"], "needs_user_action")
        invoke.assert_called_once()

    def test_post_approval_planner_failure_preserves_the_verified_write_without_replay(self) -> None:
        gateway = self.gateway
        project = self._unity_project()
        loop = AgentTaskLoop(
            "create and then inspect",
            session_id="post-approval-failure-session",
            client_turn_id="post-approval-failure-client",
            project_root=str(project),
            agent_name="desktop-agent",
        )
        arguments = {"name": "Probe", "projectRoot": str(project)}
        context = approval_task_context(
            loop.approval_seed(
                tool_calls_used=1,
                exposure_layer="execution",
                requested_tool="vrcforge_create_gameobject",
                requested_arguments=arguments,
                continue_after_approval=True,
            ),
            tool="vrcforge_create_gameobject",
            arguments=arguments,
        )
        self.assertIsNotNone(context)
        completion = approval_completion(
            context,
            raw_result={
                "ok": True,
                "persistedReadback": True,
                "sceneSaved": True,
                "consoleVerified": True,
            },
            outcome={
                "status": "ok",
                "summary": "created",
                "verification": {"state": "not_required", "checks": []},
            },
        )
        self.assertIsNotNone(completion)
        approval = {
            "id": "approval-planner-failed",
            "agentName": "desktop-agent",
            "arguments": arguments,
            "taskContext": context,
            "taskCompletion": completion,
        }
        execution = {
            "ok": True,
            "status": "applied",
            "approval": approval,
            "taskCompletion": completion,
            "outcome": completion["outcome"],
        }
        planner_failed = {
            "summary": "The model planner failed after the approved write.",
            "reply": "The write was kept, but planning could not continue.",
            "planner": "runtime",
            "continueLoop": False,
            "nextStep": "planner_failed",
        }

        with patch.object(
            gateway.turns.runtime_planner,
            "plan_agent_turn",
            return_value=planner_failed,
        ), patch.object(
            type(gateway.approval_transactions),
            "_execute_write_request",
            autospec=True,
            side_effect=AssertionError("the approved write must not be replayed"),
        ):
            continuation = gateway.continuations.resume_runtime_task_after_approval(approval, execution)

        self.assertIsNotNone(continuation)
        self.assertEqual(continuation["plan"]["nextStep"], "planner_failed")
        self.assertEqual(continuation["task"]["status"], "planner_failed")
        self.assertEqual(continuation["resumedApprovalId"], "approval-planner-failed")

    def test_background_shell_terminal_event_resumes_the_same_task_exactly_once(self) -> None:
        gateway = self.gateway
        arguments = {"command": "python worker.py", "background": True}
        loop = AgentTaskLoop(
            "run the worker and report its result",
            session_id="shell-resume-session",
            client_turn_id="shell-resume-client",
            agent_name="desktop-agent",
        )
        loop.require_action(kind="shell", tool="shell", arguments=arguments)
        action_id = canonical_action_id("shell", "shell", arguments)
        event = {
            "shellSessionId": "shell-session-terminal-1",
            "status": "finished",
            "exitCode": 0,
            "timedOut": False,
            "cancelled": False,
            "terminationFailed": False,
            "result": {
                "ok": True,
                "exitCode": 0,
                "stdout": "worker-marker-42",
                "stderr": "",
                "stdoutTruncated": False,
                "sessionId": "shell-session-terminal-1",
            },
            "taskSeed": loop.approval_seed(
                tool_calls_used=1,
                exposure_layer="planning",
                requested_kind="shell",
                requested_tool="shell",
                requested_arguments=arguments,
                continue_after_approval=True,
            ),
        }
        terminal_plan = {
            "summary": "The worker finished.",
            "reply": "The worker finished.",
            "planner": "llm",
            "continueLoop": False,
            "nextStep": "done",
            "completionClaim": {
                "satisfied": True,
                "evidenceActionIds": [action_id],
            },
        }

        observed_loop_state: list[dict] = []

        def terminal_reply(_message, _params, _observe, _history=None, *, loop_state=None, **_kwargs):
            observed_loop_state.extend(list(loop_state or []))
            return terminal_plan

        with patch.object(
            gateway.turns.runtime_planner,
            "plan_agent_turn",
            side_effect=terminal_reply,
        ) as planner, patch.object(
            type(gateway.shell),
            "execute",
            autospec=True,
            side_effect=AssertionError("the completed Shell command must not be replayed"),
        ):
            first = gateway.continuations.resume_runtime_task_after_shell(event)
            second = gateway.continuations.resume_runtime_task_after_shell(event)

        self.assertIsNotNone(first)
        self.assertIsNone(second)
        self.assertEqual(first["sessionId"], "shell-resume-session")
        self.assertEqual(first["continuationSource"], "shell_process_finished")
        self.assertEqual(first["plan"]["nextStep"], "done")
        self.assertEqual(first["task"]["status"], "completed")
        self.assertEqual(first["task"]["actions"][0]["actionId"], action_id)
        self.assertNotIn("taskCompletion", first["plan"])
        self.assertTrue(
            any(
                item.get("result", {}).get("stdoutSummary") == "worker-marker-42"
                for item in observed_loop_state
            )
        )
        planner.assert_called_once()

    def test_timed_out_shell_continuation_persists_a_valid_failed_response(self) -> None:
        gateway = self.gateway
        arguments = {"command": "Start-Process vcc", "background": True}
        loop = AgentTaskLoop(
            "launch VCC and report its result",
            session_id="shell-timeout-response-session",
            client_turn_id="shell-timeout-response-client",
            agent_name="desktop-agent",
        )
        loop.require_action(kind="shell", tool="shell", arguments=arguments)
        event = {
            "shellSessionId": "shell-session-timeout-response",
            "status": "finished",
            "exitCode": 0,
            "timedOut": True,
            "cancelled": False,
            "terminationFailed": False,
            "result": {"ok": False, "exitCode": 0, "stdout": "", "stderr": ""},
            "taskSeed": loop.approval_seed(
                tool_calls_used=1,
                exposure_layer="planning",
                requested_kind="shell",
                requested_tool="shell",
                requested_arguments=arguments,
                continue_after_approval=True,
            ),
        }

        with patch.object(
            type(gateway.shell),
            "execute",
            autospec=True,
            side_effect=AssertionError("a timed-out Shell command must not be replayed"),
        ):
            response = gateway.continuations.resume_runtime_task_after_shell(event)

        assert response is not None
        assert response["plan"]["nextStep"] == "tool_failed"
        assert response["plan"]["shellNeeded"] is False
        chat = {
            "id": "shell-timeout-response-chat",
            "items": [{"id": "agent-timeout-response", "type": "agent", "response": response}],
        }
        assert is_valid_chat_record(chat)

    def test_loaded_skill_instructions_reenter_planning_without_becoming_completion_evidence(self) -> None:
        gateway = self.gateway
        planner_calls: list[list[dict]] = []

        def plan_next(_message, _params, _observe, _history=None, *, loop_state=None, **_kwargs):
            planner_calls.append(list(loop_state or []))
            if len(planner_calls) == 1:
                return {
                    "summary": "Load the installed workflow instructions.",
                    "reply": "",
                    "planner": "llm",
                    "skillNeeded": True,
                    "skillTool": "fixture-guidance",
                    "skillParams": {},
                    "writeNeeded": False,
                    "shellNeeded": False,
                    "continueLoop": False,
                    "nextStep": "call_skill",
                }
            return {
                "summary": "No real tool action was executed.",
                "reply": "I still need to execute the instructed tool.",
                "planner": "llm",
                "continueLoop": False,
                "nextStep": "done",
                "completionClaim": {"satisfied": True, "evidenceActionIds": []},
            }

        with patch.object(
            gateway.turns.runtime_planner,
            "plan_agent_turn",
            side_effect=plan_next,
        ), patch.object(
            type(gateway.runtime_skills),
            "execute",
            autospec=True,
            return_value={
                "ok": True,
                "status": "loaded",
                "tool": "fixture-guidance",
                "result": {
                    "name": "fixture-guidance",
                    "instructions": "Call vrcforge_health, then inspect its result.",
                    "allowedTools": ["vrcforge_health"],
                    "disallowedTools": [],
                },
                "outcome": {
                    "status": "ok",
                    "summary": "Skill instructions loaded.",
                    "verification": {"state": "not_required", "checks": []},
                },
            },
        ):
            result = gateway.turns.run_turn(
                {"message": "use fixture guidance", "session_id": "loaded-skill-session"}
            )

        self.assertEqual(len(planner_calls), 2)
        self.assertEqual(planner_calls[1][0]["skillContext"]["name"], "fixture-guidance")
        self.assertNotIn("constraints", planner_calls[1][0]["skillContext"])
        timeline = result.get("timeline") or []
        self.assertFalse(
            any(
                event.get("kind") == "planner"
                and event.get("payload", {}).get("summary") == "Load the installed workflow instructions."
                for event in timeline
            ),
            "a tool plan without reply must not become phantom planner commentary",
        )
        self.assertTrue(any(event.get("kind") == "tool_call" for event in timeline))
        self.assertTrue(any(event.get("kind") == "tool_result" for event in timeline))
        self.assertEqual(result["plan"]["nextStep"], "done")
        self.assertNotIn("completionGate", result["plan"])
        self.assertNotIn("taskCompletion", result["plan"])
        self.assertEqual(result["task"]["actions"], [])
        self.assertEqual(result["task"]["requirements"], [])
        self.assertNotEqual(result["task"]["status"], "failed")
        self.assertFalse(gateway.runtime_sessions.pending_task("loaded-skill-session", ""))

    def test_loaded_skill_policy_blocks_disallowed_tool_then_allows_real_evidence(self) -> None:
        gateway = self.gateway
        allowed_action_id = canonical_action_id("skill", "vrcforge_health", {})
        plans = iter(
            [
                {
                    "summary": "Load the installed workflow instructions.",
                    "planner": "llm",
                    "skillNeeded": True,
                    "skillTool": "fixture-guidance",
                    "skillParams": {},
                    "continueLoop": False,
                    "nextStep": "call_skill",
                },
                {
                    "summary": "Try a tool outside the Skill policy.",
                    "planner": "llm",
                    "skillNeeded": True,
                    "skillTool": "vrcforge_unity_status",
                    "skillParams": {},
                    "continueLoop": True,
                    "nextStep": "call_skill",
                },
                {
                    "summary": "Use the allowed health inspection.",
                    "planner": "llm",
                    "skillNeeded": True,
                    "skillTool": "vrcforge_health",
                    "skillParams": {},
                    "continueLoop": True,
                    "nextStep": "call_skill",
                },
                {
                    "summary": "The instructed inspection completed.",
                    "reply": "The health inspection completed.",
                    "planner": "llm",
                    "continueLoop": False,
                    "nextStep": "done",
                    "completionClaim": {
                        "satisfied": True,
                        "evidenceActionIds": [allowed_action_id],
                    },
                },
            ]
        )
        executed: list[str] = []

        def execute_skill(_owner, tool, _params, agent_name=None, owner_id="", *, read_scope=None, restored_absent_paths=frozenset()):
            executed.append(tool)
            if tool == "fixture-guidance":
                return {
                    "ok": True,
                    "status": "loaded",
                    "tool": tool,
                    "result": {
                        "name": tool,
                        "instructions": "Call vrcforge_health and inspect the result.",
                        "allowedTools": ["vrcforge_health"],
                        "disallowedTools": ["vrcforge_unity_status"],
                    },
                    "outcome": {"status": "ok", "summary": "Skill instructions loaded."},
                }
            return {
                "ok": True,
                "status": "executed",
                "tool": tool,
                "result": {"healthy": True},
                "outcome": {"status": "ok", "summary": "Health inspected."},
            }

        with patch.object(
            gateway.turns.runtime_planner,
            "plan_agent_turn",
            side_effect=lambda *_args, **_kwargs: next(plans),
        ), patch.object(
            type(gateway.runtime_skills),
            "execute",
            autospec=True,
            side_effect=execute_skill,
        ):
            result = gateway.turns.run_turn(
                {"message": "use fixture guidance", "session_id": "skill-policy-session"}
            )

        self.assertEqual(executed, ["fixture-guidance", "vrcforge_health"])
        self.assertEqual(result["plan"]["nextStep"], "done")
        self.assertEqual(result["task"]["actions"][-1]["actionId"], allowed_action_id)
        self.assertEqual(result["task"]["actions"][-1]["status"], "completed")
        self.assertNotIn("taskCompletion", result["plan"])
        self.assertTrue(
            any(
                step.get("tool") == "vrcforge_unity_status" and step.get("status") == "blocked"
                for step in result["steps"]
            )
        )

    def test_real_guide_allows_original_read_without_exit_or_completion_credit(self) -> None:
        import shutil
        from bundled_skill_delivery import SKILL_NAME

        source = Path(__file__).resolve().parents[1] / "examples/skill-packages/vrcforge-first-run-guide"
        shutil.copytree(source, self.gateway.skills.user_skills_dir / SKILL_NAME)
        arguments = {"projectPath": str(Path(self.temp_dir.name)), "avatarPath": "FinalAvatar"}
        action_id = canonical_action_id("skill", "vrcforge_scan_wardrobe", arguments)

        def step(tool, params):
            return {"planner": "llm", "skillNeeded": True, "skillTool": tool, "skillParams": params,
                    "continueLoop": True, "nextStep": "call_skill"}

        plans = iter([
            step(SKILL_NAME, {}),
            step("vrcforge_scan_wardrobe", arguments),
            {"planner": "llm", "reply": "The original inspection finished.", "continueLoop": False,
             "nextStep": "done", "completionClaim": {"satisfied": True, "evidenceActionIds": [action_id]}},
        ])
        with patch.object(self.gateway.turns.runtime_planner, "plan_agent_turn", side_effect=lambda *_args, **_kwargs: next(plans)), patch.object(
            self.gateway._tools["vrcforge_scan_wardrobe"], "handler", return_value={"ok": True, "wardrobes": []},
        ) as scan:
            result = self.gateway.turns.run_turn({"message": "Use the guide then inspect FinalAvatar's wardrobe", "session_id": "real-guide-exit"})
        self.assertEqual(scan.call_count, 1)
        loaded = result["steps"][0]
        self.assertEqual(loaded["status"], "loaded")
        self.assertEqual(loaded["outcome"]["status"], "ok")
        self.assertFalse(any(item.get("status") == "blocked" for item in result["steps"]))
        self.assertFalse(loaded.get("actionId"), "Loading guidance cannot complete the original inspection")
        self.assertEqual(result["task"]["requirements"], [])
        self.assertEqual(result["plan"]["nextStep"], "done", result["plan"])
        self.assertEqual(result["plan"]["completionClaim"]["evidenceActionIds"], [action_id])
        [action] = result["task"]["actions"]
        self.assertEqual(action["actionId"], action_id)
        self.assertEqual(action["tool"], "vrcforge_scan_wardrobe")
        self.assertEqual(action["status"], "completed")
        self.assertEqual(action["outcome"]["status"], "ok")

    def test_repeated_skill_policy_denial_stops_without_executing_forbidden_tool(self) -> None:
        calls = []

        def plan(*_args, **_kwargs):
            calls.append(True)
            if len(calls) > 6:
                self.fail("Repeated Skill denial did not stop the loop")
            return {
                "planner": "llm", "skillNeeded": True,
                "skillTool": "fixture-guidance" if len(calls) == 1 else "vrcforge_unity_status",
                "skillParams": {}, "continueLoop": True, "nextStep": "call_skill",
            }

        with patch.object(self.gateway.turns.runtime_planner, "plan_agent_turn", side_effect=plan), patch.object(
            type(self.gateway.runtime_skills), "execute", autospec=True,
            return_value={
                "ok": True, "status": "loaded", "tool": "fixture-guidance",
                "result": {"name": "fixture-guidance", "instructions": "Inspect health only.",
                           "allowedTools": ["vrcforge_health"], "disallowedTools": ["vrcforge_unity_status"]},
                "outcome": {"status": "ok", "summary": "Instructions loaded."},
            },
        ) as execute:
            result = self.gateway.turns.run_turn({"message": "Use the guidance", "session_id": "policy-denial-stop"})

        self.assertEqual(len(calls), 4)
        self.assertEqual(execute.call_count, 1)
        self.assertEqual(result["plan"]["nextStep"], "loop_suppressed")
        self.assertEqual(result["plan"]["loopSuppression"]["consecutive"], 3)
        self.assertEqual(sum(step.get("status") == "blocked" for step in result["steps"]), 3)
        self.assertEqual(result["plan"]["businessStatus"]["code"], "skill_action_rejected")
        self.assertFalse(any(event["kind"] == "assistant" for event in result.get("timeline", [])))

    def test_shell_observation_keeps_bounded_output_after_old_summary_limit(self) -> None:
        observations = []

        def plan(*_args, **kwargs):
            if not observations:
                observations.append(None)
                return {"planner": "test", "shellCommand": "echo fixture", "shellParams": {},
                        "continueLoop": True, "nextStep": "call_shell"}
            observations.append(context_observations.llm_loop_step_observation(context_assembly.complete_model_information, self.gateway.turns.runtime_planner.projection, kwargs["loop_state"][-1]))
            return {"planner": "test", "reply": "Inspected", "continueLoop": False, "nextStep": "done"}

        with patch.object(self.gateway.turns.runtime_planner, "plan_agent_turn", side_effect=plan), patch.object(
            self.gateway.shell, "execute", return_value={"ok": True, "status": "executed", "result": {
                "ok": True, "exitCode": 0, "stdout": "header\n" + "a" * 700 + "\nTAIL_EVIDENCE", "stderr": ""}},
        ):
            self.gateway.turns.run_turn({"message": "Inspect command output", "session_id": "shell-output-evidence"})

        self.assertIn("TAIL_EVIDENCE", observations[1])
        self.assertIn("readEvidence=", observations[1])
        self.assertIn('"command":"echo fixture"', observations[1])
        self.assertIn("executedInput=", observations[1])

    def test_shell_terminal_staging_retains_private_bounded_evidence(self) -> None:
        observed = []
        terminal = {
            "shellSessionId": "shell-evidence-terminal", "runtimeSessionId": "shell-evidence-session",
            "turnId": "shell-evidence-turn", "clientTurnId": "shell-evidence-client",
            "status": "finished", "exitCode": 0,
            "result": {"ok": True, "exitCode": 0,
                       "stdout": "a" * 700 + "\nTAIL_EVIDENCE\npassword=secret-fixture", "stderr": ""},
            "taskSeed": {"schema": "vrcforge.agent_task_loop.v2", "taskId": "shell-evidence-task"},
        }

        def resume(event):
            observed.append(event["result"])
            return {"sessionId": "shell-evidence-session", "plan": {"reply": "inspected"}}

        with patch.object(self.gateway.continuations, "resume_runtime_task_after_shell", side_effect=resume), patch.object(
            self.gateway.turns, "_runtime_turn_completed",
        ):
            self.gateway.shell._ports.session_finished(terminal)

        self.assertEqual(len(observed), 1)
        evidence = observed[0]["readEvidence"]
        self.assertIn("TAIL_EVIDENCE", evidence["stdout"])
        self.assertIn("secret-fixture", evidence["stdout"])
        exported = redaction._redact_dashboard_text(evidence["stdout"])
        self.assertNotIn("secret-fixture", exported)
        self.assertIn("TAIL_EVIDENCE", exported)
        self.assertNotIn("stdout", observed[0])
        self.assertNotIn("TAIL_EVIDENCE", json.dumps(self.gateway.runtime_runs.list_runs(limit=50)))

    def test_nonterminal_approval_execution_does_not_resume_the_task(self) -> None:
        loop = AgentTaskLoop("create one object", session_id="blocked-approval-session")
        context = approval_task_context(
            loop.approval_seed(
                tool_calls_used=1,
                exposure_layer="execution",
                requested_tool="vrcforge_create_gameobject",
                requested_arguments={"name": "Probe"},
            ),
            tool="vrcforge_create_gameobject",
            arguments={"name": "Probe"},
        )
        approval = {
            "id": "approval-blocked",
            "agentName": "desktop-agent",
            "arguments": {"name": "Probe"},
            "taskContext": context,
        }

        continuation = self.gateway.continuations.resume_runtime_task_after_approval(
            approval,
            {"ok": False, "status": "blocked_concurrent_write"},
        )

        self.assertIsNone(continuation)

    @provider_plan_fixture
    def test_blocked_approved_write_can_retry_and_resume_the_same_task_once(self) -> None:
        gateway = self.gateway
        project = self._unity_project()
        applied_result = backend_values.McpResult(
            exit_code=0,
            stdout="ok",
            stderr="",
            payload={
                "data": {
                    "ok": True,
                    "gameObjectPath": "RetryApprovalProbe",
                    "readback": {"gameObjectPath": "RetryApprovalProbe"},
                    "committed": True,
                    "persistedReadback": True,
                    "sceneSaved": True,
                }
            },
        )

        def invoke_with_bound_execution(_settings, tool_name, arguments, **_kwargs):
            plan = current_approved_unity_execution()
            self.assertIsNotNone(plan)
            claim = plan.claim(tool_name, arguments, project)
            claim.complete()
            return applied_result

        with TestClient(composition.app) as client:
            initial = client.post(
                "/api/app/agent/message",
                json={
                    "message": "create an object named RetryApprovalProbe at the scene root",
                    "projectPath": str(project),
                    "session_id": "retry-approval-loop-session",
                },
            ).json()
            approval_id = initial["approvalId"]
            service = gateway.approval_transactions
            self.assertTrue(service.try_acquire_background_project_read("scan", str(project)))
            with patch("backend.unity.scene.load_dashboard_settings", return_value=SimpleNamespace(unity_project_path=str(project), unity_mcp_timeout_seconds=1)), patch(
                "backend.unity.scene.invoke_unity_mcp",
                side_effect=invoke_with_bound_execution,
            ) as invoke:
                with ThreadPoolExecutor(1) as pool:
                    queued = pool.submit(client.post, f"/api/app/agent/approvals/{approval_id}/approve",
                                         json={"expectedProjectRoot": str(project), "globalOnly": False})
                    try:
                        with self.assertRaises(TimeoutError):
                            queued.result(timeout=0.3)
                        self.assertEqual(gateway._approvals[approval_id]["status"], "approved")
                        invoke.assert_not_called()
                    finally:
                        service.release_background_project_read("scan", str(project))
                    retried = queued.result(timeout=15)
        self.assertEqual(gateway._approvals[approval_id]["status"], "applied")
        self.assertEqual(retried.status_code, 200)
        self.assertIn("continuation", retried.json(), (retried.json().get("continuationError"), retried.json()["execution"]["status"]))
        continuation = retried.json()["continuation"]
        self.assertEqual(continuation["sessionId"], "retry-approval-loop-session")
        self.assertEqual(continuation["plan"]["task"]["taskId"], initial["plan"]["task"]["taskId"])
        self.assertEqual(continuation["plan"]["nextStep"], "done")
        invoke.assert_called_once()

    @provider_plan_fixture
    def test_blocked_approved_write_can_be_rejected_before_retry(self) -> None:
        gateway = self.gateway
        project = self._unity_project()
        with TestClient(composition.app) as client:
            initial = client.post(
                "/api/app/agent/message",
                json={
                    "message": "create an object named CancelledRetryProbe at the scene root",
                    "projectPath": str(project),
                    "session_id": "cancel-retry-approval-session",
                },
            ).json()
            approval_id = initial["approvalId"]
            service = gateway.approval_transactions
            self.assertTrue(service.try_acquire_background_project_read("scan", str(project)))
            with ThreadPoolExecutor(1) as pool:
                queued = pool.submit(client.post, f"/api/app/agent/approvals/{approval_id}/approve",
                                     json={"expectedProjectRoot": str(project), "globalOnly": False})
                try:
                    with self.assertRaises(TimeoutError):
                        queued.result(timeout=0.3)
                    rejected = client.post(f"/api/app/agent/approvals/{approval_id}/reject",
                                           json={"expectedProjectRoot": str(project), "globalOnly": False})
                finally:
                    service.release_background_project_read("scan", str(project))
                self.assertEqual(queued.result(timeout=15).json()["execution"]["status"], "denied")
        self.assertEqual(rejected.status_code, 200)
        self.assertTrue(rejected.json()["ok"])
        self.assertEqual(gateway._approvals[approval_id]["status"], "rejected")
        self.assertEqual(rejected.json()["continuation"]["sessionId"], "cancel-retry-approval-session")
        self.assertEqual(rejected.json()["continuation"]["plan"]["nextStep"], "needs_user_action")
        cannot_apply = gateway.approval_transactions.apply_approved({"approval_id": approval_id})
        self.assertEqual(cannot_apply["status"], "denied")

    @provider_plan_fixture
    def test_scene_root_and_avatar_target_conflict_fails_closed(self) -> None:
        plan = self.gateway.turns.runtime_planner.plan_agent_turn(
            "create an object at the scene root",
            {"avatarPath": "AvatarRoot"},
            {},
            loop_state=[],
        )

        self.assertIsNotNone(plan)
        self.assertEqual(plan["nextStep"], "needs_user_action")
        self.assertFalse(plan["writeNeeded"])
        self.assertFalse(plan["skillNeeded"])

    @provider_plan_fixture
    def test_multiple_models_asks_user_to_choose_without_writing(self) -> None:
        gateway = self.gateway

        def fake_skill(tool, params, agent_name=None):
            if tool == "vrcforge_list_avatars":
                return {
                    "tool": tool,
                    "status": "executed",
                    "result": {
                        "avatars": [
                            {"avatarPath": "AvatarA"},
                            {"avatarPath": "AvatarB"},
                        ]
                    },
                }
            return {"tool": tool, "status": "executed", "result": {}}

        with patch.object(
            type(gateway.runtime_skills),
            "execute",
            autospec=True,
            side_effect=lambda _owner, tool, params, agent_name=None, owner_id="", *,
            read_scope=None, restored_absent_paths=frozenset(): fake_skill(tool, params, agent_name),
        ):
            with TestClient(composition.app) as client:
                response = client.post(
                    "/api/app/agent/message",
                    json={"message": "add a new object to the model"},
                )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertNotIn("write", payload)
        steps = payload.get("steps") or []
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]["tool"], "vrcforge_list_avatars")
        self.assertEqual(payload["plan"].get("nextStep"), "needs_user_action")
        self.assertNotIn("taskCompletion", payload["plan"])
        persisted = gateway.runtime_runs.read_chat_turn(
            payload["sessionId"], payload.get("clientTurnId") or "", payload["turnId"],
        )
        self.assertEqual(
            persisted["plan"]["task"]["actions"][0]["tool"],
            "vrcforge_list_avatars",
        )
        self.assertIn("Multiple avatars", payload["plan"].get("summary", ""))

    def test_delayed_approved_host_shell(self) -> None:
        for code in (0, 7):
            with self.subTest(exit_code=code):
                self._delayed_host_shell(code)

    def _delayed_host_shell(self, code):
        from backend.approval.review import ShellAutoReview

        gateway = self.gateway
        config = gateway.external_config.ensure_config()
        config.execution_mode = "auto"
        gateway.external_config.save_config(config)
        reason = "The command exceeds the scope of the requested read."
        plan = {
            "planner": "llm", "shellNeeded": True, "shellCommand": "Get-Content reference.txt",
            "shellParams": {"cwd": self.temp_dir.name, "background": True}, "continueLoop": True, "nextStep": "call_shell",
        }
        with patch.object(
            composition.PROVIDER_MODEL_CATALOG, "resolve_context_limit", return_value=100_000,
        ), patch.object(
            gateway.turns.runtime_planner, "plan_agent_turn",
            return_value=plan,
        ), patch.object(gateway.shell, "_auto_reviewer", return_value=ShellAutoReview("deny", reason)):
            result = gateway.turns.run_turn({"message": "Read the requested reference file.", "sessionId": f"delayed-host-{code}"})

        self._finish_delayed_shell(result["approval_id"], result["task"]["taskId"], code)

    @provider_plan_fixture
    def test_delayed_approved_project_shell(self) -> None:
        gateway = self.gateway
        project = self._unity_project()
        initial = gateway.turns.run_turn(
            {
                "message": "write the task loop probe file",
                "shell_command": "Set-Content Assets/task-loop.txt ok",
                "projectRoot": str(project),
                "cwd": str(project),
                "workspaceRoot": str(project),
                "session_id": "shell-approval-loop-session",
                "clientTurnId": "shell-approval-loop-client",
            }
        )

        from dataclasses import replace

        transactions = gateway.approval_transactions
        ports = transactions._ports
        for_refresh = replace(ports.checkpoint, settle_shell_operation_checkpoint=lambda checkpoint, **kwargs: {
            **checkpoint, "status": "ready", "shellChanges": {"Assets/task-loop.txt": {}},
            "shellUnityRefresh": {"ok": False, "error": "refresh failed"},
        })
        with patch.object(transactions, "_ports", replace(ports, checkpoint=for_refresh)):
            self._finish_delayed_shell(initial["approvalId"], initial["task"]["taskId"], 0)

    def _finish_delayed_shell(self, approval_id, task_id, exit_code):
        gateway = self.gateway
        approval = gateway._approvals[approval_id]
        context = approval["taskContext"]
        state = gateway._runtime_session_state
        native = state.begin_native_turn(context["sessionId"], binding="fixture", turn_id=context["turnId"],
                                         message="private shell history")
        context["_nativeConversationRef"] = state.freeze_native_conversation(approval_id, context["sessionId"], native)
        gateway.approval_transactions.approve(approval_id)
        session_id = f"delayed-{approval_id}"

        def launch(**kwargs):
            if kwargs["on_started"]:
                kwargs["on_started"](session_id)
            return {"status": "running", "ok": True, "sessionId": session_id}

        with patch.object(gateway.shell, "_prepare_process_argv", return_value=(["fixture"], None)), patch.object(
            gateway.shell._sessions, "execute", side_effect=launch,
        ) as start:
            running = gateway.shell.execute_approved({"approval_id": approval_id})
        assert running["status"] == "running"
        assert gateway.continuations.resume_runtime_task_after_approval(approval, running) is None
        call = start.call_args.kwargs
        event = {**call["completion_context"], "status": "finished", "shellSessionId": session_id,
                 "exitCode": exit_code, "result": {"ok": exit_code == 0, "exitCode": exit_code, "processTreeIdle": True}}
        event["result"].update(call["settle"](event))
        with patch.object(gateway.turns, "execute", return_value={"plan": {}}) as resume, patch.object(
            gateway.turns, "_runtime_turn_completed",
        ):
            call["on_finished"](event)
            call["on_finished"](event)
        resume.assert_called_once()
        continuation = resume.call_args.kwargs["task_continuation"]
        assert continuation["context"]["taskId"] == task_id
        assert continuation["approvalId"] == approval_id
        assert continuation["context"]["_nativeConversation"]["messages"] == native["messages"]
        assert continuation["completion"]["outcome"] == event["taskCompletion"]["outcome"]
        success = exit_code == 0 and not approval.get("checkpoint")
        assert (continuation["completion"]["status"] == "completed") is success
        assert continuation["execution"]["result"]["ok"] is success
        assert continuation["execution"]["executionId"] == approval["executionId"]
        if approval.get("checkpoint"):
            assert continuation["execution"]["result"]["error"] == "refresh failed"
            assert continuation["execution"]["result"]["checkpointId"] == approval["checkpoint"]["id"]
        start.assert_called_once()

    def test_auto_shell_denial_waits_for_manual_approval_before_replanning(self) -> None:
        from backend.approval.review import ShellAutoReview

        gateway = self.gateway
        config = gateway.external_config.ensure_config()
        config.execution_mode = "auto"
        gateway.external_config.save_config(config)
        reason = "The command exceeds the scope of the requested read."
        plan = {
            "planner": "llm", "shellNeeded": True, "shellCommand": "Get-Content reference.txt",
            "shellParams": {"cwd": self.temp_dir.name}, "continueLoop": True, "nextStep": "call_shell",
        }
        with patch.object(
            composition.PROVIDER_MODEL_CATALOG, "resolve_context_limit", return_value=100_000,
        ), patch.object(
            gateway.turns.runtime_planner, "plan_agent_turn",
            side_effect=[dict(plan), dict(plan), {"planner": "llm", "reply": "Done", "nextStep": "done"}],
        ) as planner, patch.object(
            gateway.shell, "_auto_reviewer", side_effect=[ShellAutoReview("deny", reason), ShellAutoReview("allow")],
        ) as reviewer, patch.object(
            gateway.shell, "_execute_direct", return_value={
                "ok": True, "status": "executed", "result": {"ok": True, "exitCode": 0, "stdout": "fixture"},
            },
        ) as launch:
            result = gateway.turns.run_turn({"message": "Read the requested reference file.", "sessionId": "auto-review-stop"})

        assert planner.call_count == 1
        assert reviewer.call_count == 1
        launch.assert_not_called()
        assert result["approval_id"]
        assert result["shell"]["status"] == "pending_approval"
        approval = gateway.approval_transactions.list_approvals()[0]
        assert approval["id"] == result["approval_id"]
        assert approval["status"] == "pending"
        assert reason in approval["reason"]

    def test_unplanned_message_provider_failure_is_typed_not_fake_disconnect(self) -> None:
        gateway = self.gateway

        with patch(
            "vrchat_blendshape_agent.request_llm_plan_with_metadata",
            side_effect=RuntimeError("no provider connected"),
        ):
            with TestClient(composition.app) as client:
                response = client.post(
                    "/api/app/agent/message",
                    json={"message": "just chat with me about the weather"},
                )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        plan = payload["plan"]
        self.assertEqual(plan["planner"], "llm")
        self.assertTrue(plan.get("plannerFailed"))
        self.assertEqual(plan.get("plannerFailure", {}).get("phase"), "initial")
        self.assertEqual(plan.get("plannerFailure", {}).get("code"), "provider_request_failed")
        self.assertEqual(plan.get("nextStep"), "planner_failed")
        self.assertEqual(plan["reply"], "")
        self.assertEqual(plan["businessStatus"]["code"], "provider_request_failed")
        self.assertNotIn("hardError", plan)
        self.assertNotIn("write", payload)
        self.assertNotIn("skill", payload)
        self.assertEqual(payload.get("steps", []), [])

    @provider_plan_fixture
    def test_projectless_runtime_shell_auto_yields_to_a_controllable_session(self) -> None:
        gateway = self.gateway
        calls: list[dict] = []

        def execute_shell(
            params,
            agent_name="desktop-agent",
            *,
            task_context=None,
            unity_project_access=False,
            poll_on_yield=False,
            bound_project_root=None,
        ):
            calls.append({**params, "agentName": agent_name, "taskContext": task_context})
            return {
                "ok": True,
                "status": "running",
                "sessionId": "shell-fixture",
                "session": {"sessionId": "shell-fixture", "status": "running"},
                "classification": {"risk": "low", "protectionScope": "host"},
            }

        with patch.object(gateway.shell, "execute", side_effect=execute_shell):
            with TestClient(composition.app) as client:
                response = client.post(
                    "/api/app/agent/message",
                    json={
                        "message": "run a long host task",
                        "shell_command": "python worker.py",
                        "cwd": str(Path.cwd()),
                        "sessionId": "temporary-shell-chat",
                    },
                )
                initial = response.json()
                continuation = gateway.continuations.resume_runtime_task_after_shell(
                    {
                        "runtimeSessionId": initial["sessionId"],
                        "turnId": initial["turnId"],
                        "clientTurnId": "",
                        "taskSeed": calls[0]["taskContext"],
                        "shellSessionId": "shell-fixture",
                        "status": "finished",
                        "exitCode": 0,
                        "result": {"ok": True, "exitCode": 0, "stdout": "finished"},
                    }
                )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["yieldMs"], 10_000)
        self.assertEqual(calls[0]["timeout"], 30 * 60)
        self.assertEqual(calls[0]["projectRoot"], "")
        persisted_initial = gateway.runtime_runs.read_chat_turn(
            initial["sessionId"], initial.get("clientTurnId") or "", initial["turnId"],
        )
        self.assertEqual(persisted_initial["shell"]["sessionId"], "shell-fixture")
        self.assertEqual(initial["plan"]["nextStep"], "waiting_for_tool")
        self.assertEqual(initial["plan"]["reply"], "")
        self.assertEqual(initial["plan"]["businessStatus"]["code"], "action_not_terminal")
        self.assertFalse(any(event["kind"] == "assistant" and event["payload"].get("phase") == "final_answer"
                             for event in initial["timeline"]))
        self.assertIsNotNone(continuation)
        self.assertEqual(continuation["plan"]["nextStep"], "done")
        self.assertEqual(
            persisted_initial["plan"]["task"]["requirements"][0]["actionId"],
            continuation["task"]["actions"][-1]["actionId"],
        )

    def test_running_llm_shell_yields_before_any_follow_up_tool(self) -> None:
        gateway = self.gateway
        planner_calls = 0
        skill_calls: list[str] = []
        captured_task_context: list[dict] = []

        def fake_llm(*_args, **_kwargs):
            nonlocal planner_calls
            planner_calls += 1
            if planner_calls == 1:
                return LlmPlanResponse(
                    text='{"action":"shell","shell_command":"python worker.py","summary":"run worker"}',
                    usage={},
                    reasoning={},
                )
            return LlmPlanResponse(
                text='{"action":"skill","skill_tool":"unity_health","skill_params":{}}',
                usage={},
                reasoning={},
            )

        def execute_shell(
            _params,
            agent_name="desktop-agent",
            *,
            task_context=None,
            unity_project_access=False,
            poll_on_yield=False,
            bound_project_root=None,
        ):
            captured_task_context.append(dict(task_context or {}))
            return {
                "ok": True,
                "status": "running",
                "sessionId": "shell-llm-running",
                "session": {"sessionId": "shell-llm-running", "status": "running"},
            }

        with patch(
            "vrchat_blendshape_agent.request_llm_plan_with_metadata", side_effect=fake_llm
        ), patch.object(
            gateway.shell, "execute", side_effect=execute_shell
        ), patch.object(
            type(gateway.runtime_skills),
            "execute",
            autospec=True,
            side_effect=lambda _owner, tool, *_args, **_kwargs: skill_calls.append(tool),
        ):
            payload = gateway.turns.run_turn(
                {
                    "message": "run the worker and then inspect health",
                    "provider": "openai",
                    "model": "fixture",
                    "session_id": "shell-llm-session",
                }
            )

        self.assertEqual(planner_calls, 1)
        self.assertEqual(skill_calls, [])
        self.assertEqual(payload["plan"]["nextStep"], "waiting_for_tool")
        self.assertEqual(captured_task_context[0]["toolCallsUsed"], 1)
        self.assertEqual(captured_task_context[0]["actions"], [])

    def test_sub_agent_terminal_result_resumes_the_same_task_with_exact_evidence(self) -> None:
        gateway = self.gateway
        planner_calls = 0
        planner_prompts: list[str] = []
        created_params: list[dict] = []
        delegate_arguments = {
            "role": "llm_worker",
            "task": "find relevant prefabs",
            "displayName": "Manuka",
        }
        expected_action_id = canonical_action_id(
            "skill",
            "vrcforge_delegate_subagent",
            delegate_arguments,
        )

        def fake_llm(*_args, **_kwargs):
            nonlocal planner_calls
            planner_calls += 1
            planner_prompts.append(str(_args[1]))
            if planner_calls == 1:
                return LlmPlanResponse(
                    text=json.dumps(
                        {
                            "action": "skill",
                            "skill_tool": "delegate_subagent",
                            "skill_params": delegate_arguments,
                            "summary": "delegate the project review",
                        }
                    ),
                    usage={},
                    reasoning={},
                )
            return LlmPlanResponse(
                text=json.dumps(
                    {
                        "action": "reply",
                        "reply": "The review found three relevant prefabs.",
                        "completion_claim": {
                            "satisfied": True,
                            "evidence_action_ids": [expected_action_id],
                        },
                    }
                ),
                usage={},
                reasoning={},
            )

        def create_task(_owner, **kwargs):
            created_params.append(kwargs)
            return {
                "ok": True,
                "task": {
                    "id": "sub-task-fixture",
                    "status": "queued",
                    "role": kwargs["role"],
                },
            }

        with patch(
            "vrchat_blendshape_agent.request_llm_plan_with_metadata", side_effect=fake_llm
        ), patch.object(
            type(composition.SUB_AGENT_COLLABORATION),
            "create_task",
            autospec=True,
            side_effect=create_task,
        ):
            initial = gateway.turns.run_turn(
                {
                    "message": "delegate a specialist to find the relevant prefabs",
                    "provider": "openai",
                    "model": "fixture",
                    "session_id": "sub-agent-owner-session",
                    "client_turn_id": "sub-agent-owner-turn",
                    "agentMode": "orchestrator",
                }
            )
            self.assertEqual(initial["plan"]["nextStep"], "waiting_for_tool")
            seed = created_params[0]["params"]["_taskSeed"]
            continuation = gateway.continuations.resume_runtime_task_after_sub_agent(
                {
                    "subAgentTaskId": "sub-task-fixture",
                    "status": "completed",
                    "taskSeed": seed,
                    "summary": "found three relevant prefabs",
                    "result": {
                        "ok": True,
                        "summaryText": "found three relevant prefabs",
                        "plannerEvidence": {
                            "role": "llm_worker",
                            "prefabCandidateCount": 3,
                            "summary": "candidate-marker-73",
                        },
                    },
                }
            )

        self.assertIsNotNone(continuation)
        self.assertEqual(planner_calls, 2)
        self.assertIn("candidate-marker-73", planner_prompts[1])
        self.assertEqual(continuation["continuationSource"], "sub_agent_finished")
        self.assertEqual(continuation["plan"]["nextStep"], "done", continuation)
        self.assertEqual(continuation["task"]["actions"][-1]["actionId"], expected_action_id)
        self.assertEqual(
            [action["actionId"] for action in continuation["plan"]["task"]["actions"] if action["tool"] == "vrcforge_delegate_subagent" and action["status"] == "completed"],
            [expected_action_id],
        )

    def test_external_delegate_call_cannot_forge_a_parent_task_seed(self) -> None:
        captured: list[dict] = []

        def create_task(_owner, **kwargs):
            captured.append(kwargs)
            return {
                "ok": True,
                "task": {
                    "id": "external-sub-task",
                    "status": "queued",
                    "role": kwargs["role"],
                },
            }

        with patch.object(
            type(composition.SUB_AGENT_COLLABORATION),
            "create_task",
            autospec=True,
            side_effect=create_task,
        ):
            result = self.gateway.tool_calls.call_tool(
                "vrcforge_delegate_subagent",
                {
                    "role": "project_index_review",
                    "task": "inspect",
                    "parentChatId": "forged-parent-chat",
                    "_runtimeSessionId": "victim-session",
                    "_runtimeClientTurnId": "victim-turn",
                    "_taskSeed": {
                        "schema": "vrcforge.agent_task_loop.v2",
                        "sessionId": "victim-session",
                    },
                },
                agent_name="external-agent",
            )

        self.assertEqual(result["status"], "failed", result)
        self.assertIn("requires an active Agent turn", result["outcome"]["why"])
        self.assertEqual(captured, [])

    @provider_plan_fixture
    def test_projectless_fast_terminal_shell_uses_one_inline_action_identity(self) -> None:
        gateway = self.gateway

        def execute_shell(
            params,
            agent_name="desktop-agent",
            *,
            task_context=None,
            unity_project_access=False,
            poll_on_yield=False,
            bound_project_root=None,
        ):
            assert task_context is not None
            return {
                "ok": True,
                "status": "executed",
                "sessionId": "shell-fast-terminal",
                "session": {"sessionId": "shell-fast-terminal", "status": "finished"},
                "classification": {"risk": "low", "protectionScope": "host"},
                "result": {"ok": True, "exitCode": 0, "stdout": "finished marker"},
            }

        with patch.object(gateway.shell, "execute", side_effect=execute_shell):
            original = gateway.turns.run_turn(
                {
                    "message": "run a long host task",
                    "shell_command": "python worker.py",
                    "cwd": str(Path.cwd()),
                    "session_id": "fast-terminal-chat",
                    "client_turn_id": "client-fast-terminal",
                }
            )

        self.assertEqual(original["plan"]["nextStep"], "done")
        self.assertEqual(original["task"]["status"], "completed")
        self.assertEqual(len(original["task"]["requirements"]), 1)
        self.assertEqual(len(original["task"]["actions"]), 1)
        requirement = original["task"]["requirements"][0]
        completed = original["task"]["actions"][-1]
        self.assertEqual(requirement["actionId"], completed["actionId"])
        self.assertEqual(requirement["verificationProfile"], "shell_exit_zero")
        self.assertEqual(completed["outcome"]["verification"]["state"], "passed")
        self.assertEqual(
            completed["outcome"]["summary"],
            "Shell command completed successfully.",
        )

    def test_projectless_general_agent_corrects_one_unbound_completion_claim(self) -> None:
        gateway = self.gateway
        planner_states: list[list[dict]] = []

        def plan_next(
            _message,
            _params,
            _observe,
            _history=None,
            *,
            loop_state=None,
            **_kwargs,
        ):
            state = [dict(item) for item in (loop_state or [])]
            planner_states.append(state)
            if len(planner_states) == 1:
                return {
                    "planner": "llm",
                    "summary": "Inspect the requested directory.",
                    "shellNeeded": True,
                    "shellCommand": "Get-ChildItem -LiteralPath .",
                    "shellParams": {},
                    "continueLoop": True,
                    "nextStep": "call_shell",
                }
            self.assertEqual(len(planner_states), 2)
            completed_action_ids = [
                str(item.get("actionId") or "")
                for item in state
                if str(item.get("actionId") or "")
            ]
            return {
                "planner": "llm",
                "summary": "The directory inspection is complete.",
                "reply": "I inspected the directory and verified the result.",
                "continueLoop": False,
                "nextStep": "done",
                "completionClaim": {
                    "satisfied": True,
                    "evidenceActionIds": completed_action_ids,
                },
            }

        def execute_shell(
            _params,
            agent_name="desktop-agent",
            *,
            task_context=None,
            unity_project_access=False,
            poll_on_yield=False,
            bound_project_root=None,
        ):
            self.assertIsNotNone(task_context)
            return {
                "ok": True,
                "status": "executed",
                "sessionId": "general-agent-shell",
                "session": {"sessionId": "general-agent-shell", "status": "finished"},
                "classification": {"risk": "low", "protectionScope": "host"},
                "result": {"ok": True, "exitCode": 0, "stdout": "fixture.txt"},
            }

        with patch.object(
            gateway.turns.runtime_planner,
            "plan_agent_turn",
            side_effect=plan_next,
        ), patch.object(gateway.shell, "execute", side_effect=execute_shell):
            result = gateway.turns.run_turn(
                {
                    "message": "Inspect this ordinary local directory.",
                    "cwd": str(Path.cwd()),
                    "session_id": "general-agent-completion-session",
                    "client_turn_id": "general-agent-completion-turn",
                    "_projectContextActive": False,
                }
            )

        self.assertEqual(len(planner_states), 2, result)
        self.assertEqual(result["plan"]["nextStep"], "done")
        self.assertEqual(result["task"]["status"], "reported")
        self.assertEqual(result["task"]["evidenceActionIds"], [result["steps"][0]["actionId"]])
        self.assertEqual(result["steps"][0]["outcome"]["status"], "ok")
        self.assertEqual(result["plan"]["completionClaim"]["evidenceActionIds"],
                         [result["task"]["actions"][0]["actionId"]])

    def test_completion_gate_retry_keeps_provider_draft_out_of_assistant_body(self) -> None:
        prompts, events = [], []

        def request(_settings, prompt, *, stream_callback, **_kwargs):
            prompts.append(prompt)
            if len(prompts) == 1:
                plan = {"action": "shell", "shell_command": "Get-ChildItem -LiteralPath ."}
            else:
                self.assertEqual(len(prompts), 2)
                self.assertIn("fixture.txt", prompt)
                plan = {"action": "reply", "reply": "ACCEPTED_FINAL"}
            text = json.dumps(plan)
            stream_callback(text)
            return LlmPlanResponse(text=text, reasoning={}, usage={})

        with patch.object(model_sdk, "request_llm_plan_with_metadata", side_effect=request), patch.object(
            composition.EVENT_BUS, "broadcast_from_sync", side_effect=lambda kind, payload: events.append((kind, payload)),
        ), patch.object(self.gateway.shell, "execute", return_value={
            "ok": True, "status": "executed", "sessionId": "stream-gate-shell",
            "session": {"sessionId": "stream-gate-shell", "status": "finished"},
            "classification": {"risk": "low", "protectionScope": "host"},
            "result": {"ok": True, "exitCode": 0, "stdout": "fixture.txt"},
        }):
            result = self.gateway.turns.run_turn({
                "message": "Inspect this ordinary local directory.", "cwd": str(Path.cwd()),
                "session_id": "stream-gate-session", "client_turn_id": "stream-gate-turn",
                "_projectContextActive": False,
            })

        self.assertEqual(len(prompts), 2, result)
        self.assertEqual(result["plan"]["reply"], "ACCEPTED_FINAL")
        self.assertEqual(result["turnStatus"]["status"], "completed")
        self.assertEqual(result["task"]["status"], "reported")
        self.assertEqual(result["steps"][0]["actionId"], result["task"]["actions"][0]["actionId"])
        self.assertEqual(result["steps"][0]["outcome"]["status"], "ok")
        assistant_events = [item for item in result["timeline"] if item.get("kind") == "assistant"]
        self.assertEqual(len(assistant_events), 1, result["timeline"])
        published = [payload["timelineEvent"] for kind, payload in events
                     if kind == "agentRuntimeDelta" and "timelineEvent" in payload
                     and payload["timelineEvent"]["kind"] == "assistant"]
        self.assertEqual(published, assistant_events)
        self.assertEqual(published[0]["payload"]["summary"], "ACCEPTED_FINAL")
        self.assertTrue(any(payload.get("phase") == "running_tool" for _, payload in events))
        self.assertNotIn('"shell_command":', repr(published))
        self.assertNotIn('"action":', repr(events))

    def test_partial_file_read_resumes_each_exact_page_in_one_runtime_turn(self) -> None:
        gateway = self.gateway
        tool = "vrcforge_fixture_read_file_page"
        path = Path(self.temp_dir.name) / "values.json"
        path.write_text(json.dumps(list(range(43))), encoding="utf-8")
        offsets = []
        feedback = []

        def read_page(args):
            rows = json.loads(path.read_text(encoding="utf-8"))
            offset = args["offset"]
            offsets.append(offset)
            end = min(offset + 20, len(rows))
            receipt = {
                "ok": True, "status": "completed", "items": rows[offset:end],
                "hasMore": end < len(rows), "totalCount": len(rows), "remainingCount": len(rows) - end,
            }
            if receipt["hasMore"]:
                receipt.update(status="partial", nextRequest={"tool": tool, "arguments": {"offset": end}})
            return receipt

        gateway.register_tool(tool, "Read a page of the fixture file.", "read/debug", read_page, write=False)
        self.addCleanup(gateway._tools.pop, tool)

        def plan(_message, _params, _observe, _history=None, *, loop_state=None, **_kwargs):
            prior = [row for row in loop_state or [] if row.get("actionId")]
            last = prior[-1] if prior else {}
            outcome = last.get("outcome", {})
            route = outcome.get("nextRequest") if outcome.get("hasMore") else None
            if route:
                feedback.append(route)
            if not offsets or route:
                return {"planner": "llm", "skillNeeded": True, "skillTool": tool,
                        "skillParams": route["arguments"] if route else {"offset": 0},
                        "continueLoop": True, "nextStep": "call_skill"}
            return {"planner": "llm", "reply": "done", "continueLoop": False, "nextStep": "done",
                    "completionClaim": {"satisfied": True, "evidenceActionIds": [last["actionId"]]}}

        with patch.object(gateway.turns.runtime_planner, "plan_agent_turn", side_effect=plan):
            result = gateway.turns.run_turn({"message": "Read all values", "session_id": "read-all-values",
                                              "client_turn_id": "one-turn"})
        self.assertEqual(offsets, [0, 20, 40])
        self.assertEqual([value for step in result["steps"] for value in step["result"]["items"]], list(range(43)))
        self.assertEqual(feedback, [{"tool": tool, "arguments": {"offset": n}} for n in (20, 40)])
        self.assertEqual([step["outcome"]["status"] for step in result["steps"]], ["truncated", "truncated", "ok"])
        self.assertEqual(result["plan"]["nextStep"], "done")

    def test_projectless_completion_claim_correction_is_bounded_and_fails_closed(self) -> None:
        gateway = self.gateway
        planner_calls = 0

        def plan_next(
            _message,
            _params,
            _observe,
            _history=None,
            *,
            loop_state=None,
            **_kwargs,
        ):
            nonlocal planner_calls
            planner_calls += 1
            if planner_calls == 1:
                return {
                    "planner": "llm",
                    "summary": "Inspect the requested directory.",
                    "shellNeeded": True,
                    "shellCommand": "Get-ChildItem -LiteralPath .",
                    "shellParams": {},
                    "continueLoop": True,
                    "nextStep": "call_shell",
                }
            return {
                "planner": "llm",
                "summary": "The directory was inspected.",
                "reply": "I inspected the directory.",
                "continueLoop": False,
                "nextStep": "done",
            }

        with patch.object(
            gateway.turns.runtime_planner,
            "plan_agent_turn",
            side_effect=plan_next,
        ), patch.object(
            gateway.shell,
            "execute",
            return_value={
                "ok": True,
                "status": "executed",
                "sessionId": "bounded-general-agent-shell",
                "session": {
                    "sessionId": "bounded-general-agent-shell",
                    "status": "finished",
                },
                "classification": {"risk": "low", "protectionScope": "host"},
                "result": {"ok": True, "exitCode": 0, "stdout": "fixture.txt"},
            },
        ):
            result = gateway.turns.run_turn(
                {
                    "message": "Inspect this ordinary local directory.",
                    "cwd": str(Path.cwd()),
                    "session_id": "bounded-general-agent-completion-session",
                    "client_turn_id": "bounded-general-agent-completion-turn",
                    "_projectContextActive": False,
                }
            )

        self.assertEqual(planner_calls, 2, result)
        self.assertEqual(result["plan"]["nextStep"], "done")
        self.assertNotIn("completionGate", result["plan"])

    def test_project_completion_claim_gets_one_bounded_correction(self) -> None:
        gateway = self.gateway
        project = self._unity_project()
        planner_calls = 0

        def plan_next(_message, _params, _observe, _history=None, *, loop_state=None, **_kwargs):
            nonlocal planner_calls
            planner_calls += 1
            if planner_calls == 1:
                return {
                    "planner": "llm",
                    "summary": "Inspect the project directory.",
                    "shellNeeded": True,
                    "shellCommand": "Get-ChildItem -LiteralPath Assets",
                    "shellParams": {"cwd": str(project)},
                    "continueLoop": True,
                    "nextStep": "call_shell",
                }
            self.assertEqual(planner_calls, 2)
            completed = [
                str(item.get("actionId") or "")
                for item in (loop_state or [])
                if str(item.get("actionId") or "")
            ]
            observation = context_observations.llm_loop_step_observation(context_assembly.complete_model_information, gateway.turns.runtime_planner.projection, loop_state[-1])
            for action_id in completed:
                self.assertIn(action_id, observation)
            return {
                "planner": "llm",
                "summary": "The project inspection is complete.",
                "reply": "The project inspection is complete.",
                "continueLoop": False,
                "nextStep": "done",
                "completionClaim": {"satisfied": True, "evidenceActionIds": completed},
            }

        with patch.object(gateway.turns.runtime_planner, "plan_agent_turn", side_effect=plan_next), patch.object(
            gateway.shell,
            "execute",
            return_value={
                "ok": True,
                "status": "executed",
                "sessionId": "project-completion-shell",
                "session": {"sessionId": "project-completion-shell", "status": "finished"},
                "classification": {"risk": "low", "protectionScope": "unity_project"},
                "result": {"ok": True, "exitCode": 0, "stdout": "Assets"},
            },
        ):
            result = gateway.turns.run_turn(
                {
                    "message": "Inspect this project.",
                    "projectRoot": str(project),
                    "session_id": "project-completion-correction-session",
                    "_projectContextActive": True,
                }
            )

        self.assertEqual(planner_calls, 2, result)
        self.assertEqual(result["plan"]["nextStep"], "done")
        self.assertEqual(result["task"]["status"], "reported")
        self.assertEqual(result["plan"]["completionClaim"]["evidenceActionIds"], [result["steps"][0]["actionId"]])
        self.assertEqual(result["task"]["requirements"], [])
        self.assertEqual(result["steps"][0]["actionId"], canonical_action_id(
            "shell", "shell", {"command": "Get-ChildItem -LiteralPath Assets", "cwd": str(project)},
        ))

    def test_native_negative_final_never_overwrites_live_human_question(self) -> None:
        gateway = self.gateway
        project = self._unity_project()
        prompt = "Which outfit should I use?"
        pending = {"tool": "vrcforge_ask_user", "ok": True, "status": "needs_user_action",
                   "result": {"question": {"questionId": "test-question", "question": prompt}},
                   "outcome": {"status": "needs_user_action", "summary": prompt}}
        with patch.object(gateway.turns.runtime_planner.turn_scope, "native_conversation_binding", return_value="test-native-binding"), patch.object(
            gateway.turns.runtime_planner, "plan_agent_turn", return_value={"planner": "llm", "reply": "I cannot finish yet.",
                "nextStep": "done", "completionClaim": {"satisfied": False}}
        ), patch("backend.tasks.questions.find_current_pending_question", return_value=pending):
            result = gateway.turns.run_turn({"message": "Inspect this project.", "projectRoot": str(project),
                                              "session_id": "native-human-final-session", "_projectContextActive": True})
        assert result["plan"]["reply"] == "I cannot finish yet."
        assert result["plan"]["businessStatus"]["message"] == prompt
        assert result["plan"]["completionGate"]["reason"] == "question_pending"
        assert result["plan"]["nextStep"] == "needs_user_action"

    def test_honest_incomplete_explanation_is_delivered_as_incomplete(self) -> None:
        gateway = self.gateway
        project = self._unity_project()
        reply = "衣柜未完成：左肩仍有穿模，当前没有可用的网格修改工具。"
        plans = [
            {"planner": "llm", "shellNeeded": True, "shellCommand": "Get-ChildItem -LiteralPath Assets",
             "shellParams": {"cwd": str(project)}, "continueLoop": True, "nextStep": "call_shell"},
            {"planner": "llm", "reply": reply, "completionClaim": {"satisfied": False},
             "continueLoop": False, "nextStep": "done"},
        ]
        with patch.object(gateway.turns.runtime_planner, "plan_agent_turn", side_effect=plans) as planner, patch.object(
            gateway.shell, "execute", return_value={
                "ok": True, "status": "executed", "sessionId": "honest-final-shell",
                "session": {"sessionId": "honest-final-shell", "status": "finished"},
                "classification": {"risk": "low", "protectionScope": "unity_project"},
                "result": {"ok": True, "exitCode": 0, "stdout": "Assets"},
            },
        ):
            result = gateway.turns.run_turn({"message": "Inspect this project.", "projectRoot": str(project),
                                              "session_id": "honest-final-session", "_projectContextActive": True})
        assert planner.call_count == 2
        assert result["plan"]["nextStep"] == "done"
        assert result["plan"]["reply"] == reply
        assert "completionGate" not in result["plan"]
        assert result["plan"]["taskCompletion"] == {"taskId": result["task"]["taskId"], "status": "incomplete"}
        assert result["task"]["status"] == "incomplete"
        assert result["turnStatus"]["status"] == "completed"
        finals = [event["payload"] for event in result["timeline"]
                  if event.get("kind") == "assistant" and event.get("payload", {}).get("phase") == "final_answer"]
        assert any(event.get("summary") == reply for event in finals)

    def test_public_honest_incomplete_final_is_delivered_once(self) -> None:
        gateway = self.gateway
        project = self._unity_project()
        reply = "衣柜未完成：左肩仍有穿模，当前没有可用的网格修改工具。"
        plans = [
            {"planner": "llm", "shellNeeded": True, "shellCommand": "Get-ChildItem -LiteralPath Assets",
             "shellParams": {"cwd": str(project)}, "continueLoop": True, "nextStep": "call_shell"},
            {"planner": "llm", "reply": reply, "completionClaim": {"satisfied": False},
             "continueLoop": False, "nextStep": "done",
             "publicMessages": [{"phase": "commentary", "text": "Checking", "id": "progress-1"},
                                {"phase": "final_answer", "text": reply, "id": "final-1"}]},
        ]
        with patch.object(gateway.turns.runtime_planner, "plan_agent_turn", side_effect=plans) as planner, patch.object(
            gateway.shell, "execute", return_value={
                "ok": True, "status": "executed", "sessionId": "honest-final-shell",
                "session": {"sessionId": "honest-final-shell", "status": "finished"},
                "classification": {"risk": "low", "protectionScope": "unity_project"},
                "result": {"ok": True, "exitCode": 0, "stdout": "Assets"},
            },
        ):
            result = gateway.turns.run_turn({"message": "Inspect this project.", "projectRoot": str(project),
                                              "session_id": "honest-final-session", "_projectContextActive": True})
        assert planner.call_count == 2
        assert result["plan"]["nextStep"] == "done"
        assert result["plan"]["reply"] == reply
        assert "completionGate" not in result["plan"]
        finals = [event["payload"] for event in result["timeline"]
                  if event.get("kind") == "assistant" and event.get("payload", {}).get("phase") == "final_answer"]
        assert any(event.get("summary") == reply for event in finals)
        assert len([event for event in finals if event.get("summary") == reply]) == 1
        assert any(event.get("payload", {}).get("status") == "progress" for event in result["timeline"] if event.get("payload", {}).get("messageId") == "progress-1")
        assert result["plan"]["taskCompletion"] == {"taskId": result["task"]["taskId"], "status": "incomplete"}
        assert result["task"]["status"] == "incomplete"
        assert result["turnStatus"]["status"] == "completed"

    def test_project_completion_claim_correction_still_fails_closed(self) -> None:
        gateway = self.gateway
        project = self._unity_project()
        planner_calls = 0

        def plan_next(_message, _params, _observe, _history=None, *, loop_state=None, **_kwargs):
            nonlocal planner_calls
            planner_calls += 1
            if planner_calls == 1:
                return {
                    "planner": "llm",
                    "summary": "Inspect the project directory.",
                    "shellNeeded": True,
                    "shellCommand": "Get-ChildItem -LiteralPath Assets",
                    "shellParams": {"cwd": str(project)},
                    "continueLoop": True,
                    "nextStep": "call_shell",
                }
            if planner_calls >= 2:
                return {
                    "planner": "llm",
                    "summary": "The project was inspected.",
                    "reply": "The project was inspected.",
                    "continueLoop": False,
                    "nextStep": "done",
                }

        with patch.object(gateway.turns.runtime_planner, "plan_agent_turn", side_effect=plan_next), patch.object(
            gateway.shell,
            "execute",
            return_value={
                "ok": True,
                "status": "executed",
                "sessionId": "project-completion-shell",
                "session": {"sessionId": "project-completion-shell", "status": "finished"},
                "classification": {"risk": "low", "protectionScope": "unity_project"},
                "result": {"ok": True, "exitCode": 0, "stdout": "Assets"},
            },
        ):
            result = gateway.turns.run_turn(
                {
                    "message": "Inspect this project.",
                    "projectRoot": str(project),
                    "session_id": "project-completion-correction-session",
                    "_projectContextActive": True,
                }
            )

        self.assertEqual(planner_calls, 2, result)
        self.assertEqual(result["plan"]["nextStep"], "done")
        self.assertNotIn("completionGate", result["plan"])

    def test_projectless_general_agent_suppresses_equivalent_directory_replays_and_pivots(self) -> None:
        self._assert_equivalent_directory_replays_suppressed("")

    def test_unity_general_agent_suppresses_equivalent_directory_replays_and_pivots(self) -> None:
        self._assert_equivalent_directory_replays_suppressed(str(self._unity_project()))

    def _assert_equivalent_directory_replays_suppressed(self, selected_project: str) -> None:
        gateway = self.gateway
        planner_calls = 0
        planner_states: list[list[dict]] = []

        def plan_next(
            _message,
            _params,
            _observe,
            _history=None,
            *,
            loop_state=None,
            **_kwargs,
        ):
            nonlocal planner_calls
            planner_calls += 1
            state = [dict(item) for item in (loop_state or [])]
            planner_states.append(state)
            if planner_calls == 1:
                return {
                    "planner": "llm",
                    "summary": "List the target once.",
                    "skillNeeded": True,
                    "skillTool": "vrcforge_list_directory",
                    "skillParams": {"path": r"E:\fixture\app"},
                    "continueLoop": True,
                    "nextStep": "call_skill",
                }
            if planner_calls == 2:
                return {
                    "planner": "llm",
                    "summary": "Repeat the same listing through Shell.",
                    "shellNeeded": True,
                    "shellCommand": 'dir /a "E:\\fixture\\app"',
                    "shellParams": {"cwd": r"E:\fixture"},
                    "continueLoop": True,
                    "nextStep": "call_shell",
                }
            if planner_calls == 3:
                return {
                    "planner": "llm",
                    "summary": "Read the relevant file instead.",
                    "skillNeeded": True,
                    "skillTool": "vrcforge_read_text_file",
                    "skillParams": {"path": r"E:\fixture\app\Readme.txt"},
                    "continueLoop": True,
                    "nextStep": "call_skill",
                }
            completed_action_ids = [
                str(item.get("actionId") or "")
                for item in state
                if str(item.get("actionId") or "")
                and str(item.get("status") or "") == "executed"
            ]
            return {
                "planner": "llm",
                "summary": "The bounded evidence is sufficient.",
                "reply": "The application uses the mechanism described in Readme.txt.",
                "continueLoop": False,
                "nextStep": "done",
                "completionClaim": {
                    "satisfied": True,
                    "evidenceActionIds": completed_action_ids,
                },
            }

        def execute_skill(_owner, tool_name, params, _agent_name=None, **_kwargs):
            if tool_name == "vrcforge_list_directory":
                result = {
                    "ok": True,
                    "summary": "Readme.txt",
                    "notice": "Do not repeat the directory listing.",
                }
            else:
                self.assertEqual(tool_name, "vrcforge_read_text_file")
                result = {"ok": True, "summary": "Encryption is initialized by startup.exe."}
            return {
                "ok": True,
                "tool": tool_name,
                "status": "executed",
                "result": result,
                "outcome": {
                    "status": "ok",
                    "summary": result["summary"],
                    "verification": {"state": "not_required", "checks": []},
                },
            }

        with patch.object(
            gateway.turns.runtime_planner,
            "plan_agent_turn",
            side_effect=plan_next,
        ), patch.object(
            type(gateway.runtime_skills),
            "execute",
            autospec=True,
            side_effect=execute_skill,
        ) as execute, patch.object(
            gateway.shell,
            "execute",
            return_value={
                "ok": True,
                "status": "executed",
                "sessionId": "dir-shell",
                "session": {"sessionId": "dir-shell", "status": "finished"},
                "classification": {"risk": "low", "protectionScope": "unity_project" if selected_project else "host"},
                "result": {"ok": True, "exitCode": 0, "stdout": "Readme.txt"},
            },
        ) as shell_execute:
            result = gateway.turns.run_turn(
                {
                    "message": r"Inspect E:\fixture\app and explain its mechanism.",
                    "session_id": "general-no-progress-session",
                    "client_turn_id": "general-no-progress-turn",
                    "projectRoot": selected_project,
                    "projectType": "unity" if selected_project else "general",
                    "_projectContextActive": bool(selected_project),
                }
            )

        self.assertEqual(execute.call_count, 2, result)
        shell_execute.assert_called_once()
        self.assertEqual(planner_calls, 4, result)
        self.assertNotEqual(planner_states[2][-1].get("tool"), "runtime_no_progress")
        self.assertEqual(result["plan"]["nextStep"], "done", result)
        self.assertEqual(result["task"]["status"], "reported", result)
        self.assertEqual(result["turnStatus"]["status"], "completed")

    def test_project_agent_can_recheck_once_and_finish(self) -> None:
        gateway = self.gateway
        project = self._unity_project()
        planner_calls = 0
        planner_states: list[list[dict]] = []

        def plan_next(_message, _params, _observe, _history=None, *, loop_state=None, **_kwargs):
            nonlocal planner_calls
            planner_calls += 1
            state = [dict(item) for item in (loop_state or [])]
            planner_states.append(state)
            if planner_calls <= 2:
                return {
                    "planner": "llm",
                    "summary": "Read the project evidence.",
                    "skillNeeded": True,
                    "skillTool": "vrcforge_list_directory",
                    "skillParams": {"path": "Assets"},
                    "continueLoop": True,
                    "nextStep": "call_skill",
                }
            completed_action_ids = [
                str(item.get("actionId") or "")
                for item in state
                if str(item.get("actionId") or "") and str(item.get("status") or "") == "executed"
            ]
            return {
                "planner": "llm",
                "summary": "The existing evidence is sufficient.",
                "reply": "已读取项目证据，当前信息足够说明结果。",
                "continueLoop": False,
                "nextStep": "done",
                "completionClaim": {"satisfied": True, "evidenceActionIds": completed_action_ids},
            }

        def execute_skill(_owner, tool_name, _params, _agent_name=None, **_kwargs):
            self.assertEqual(tool_name, "vrcforge_list_directory")
            return {
                "ok": True,
                "tool": tool_name,
                "status": "executed",
                "result": {"entries": ["Assets"]},
                "outcome": {
                    "status": "ok",
                    "summary": "Assets directory read.",
                    "verification": {"state": "not_required", "checks": []},
                },
            }

        with patch.object(gateway.turns.runtime_planner, "plan_agent_turn", side_effect=plan_next), patch.object(
            type(gateway.runtime_skills), "execute", autospec=True, side_effect=execute_skill
        ) as execute:
            result = gateway.turns.run_turn(
                {
                    "message": "Inspect this project.",
                    "projectRoot": str(project),
                    "session_id": "project-no-progress-session",
                    "client_turn_id": "project-no-progress-turn",
                    "_projectContextActive": True,
                }
            )

        self.assertEqual(execute.call_count, 2, result)
        self.assertEqual(planner_calls, 3, result)
        self.assertEqual(planner_states[2][-1]["tool"], "vrcforge_list_directory")
        self.assertEqual(result["plan"]["nextStep"], "done", result)

    def test_project_agent_pauses_after_reminder_and_exact_read_replay(self) -> None:
        gateway = self.gateway
        project = self._unity_project()
        calls = 0

        def plan_next(*_args, **_kwargs):
            nonlocal calls
            calls += 1
            return {
                "planner": "llm",
                "summary": "Repeat project read.",
                "skillNeeded": True,
                "skillTool": "vrcforge_list_directory",
                "skillParams": {"path": "Assets"},
                "continueLoop": True,
                "nextStep": "call_skill",
            }

        def execute_skill(_owner, tool_name, _params, _agent_name=None, **_kwargs):
            return {
                "ok": True, "tool": tool_name, "status": "executed", "result": {"entries": ["Assets"]},
                "outcome": {"status": "ok", "summary": "Assets directory read.", "verification": {"state": "not_required", "checks": []}},
            }

        with patch.object(gateway.turns.runtime_planner, "plan_agent_turn", side_effect=plan_next), patch.object(
            type(gateway.runtime_skills), "execute", autospec=True, side_effect=execute_skill
        ):
            result = gateway.turns.run_turn({
                "message": "Inspect this project repeatedly.",
                "projectRoot": str(project),
                "session_id": "project-replay-limit-session",
                "client_turn_id": "project-replay-limit-turn",
                "_projectContextActive": True,
            })

        self.assertEqual(calls, 6, result)
        self.assertEqual(result["plan"]["nextStep"], "loop_suppressed", result)
        self.assertEqual(result["plan"]["reason"], "tool_loop_repeated")
        self.assertNotIn("loopPause", result["plan"])

    def test_nonzero_shell_exit_without_error_text_never_gets_success_summary(self) -> None:
        gateway = self.gateway
        plans = iter(
            [
                {
                    "planner": "test",
                    "summary": "Run the failing host command.",
                    "shellNeeded": True,
                    "shellCommand": "exit 7",
                    "shellParams": {},
                    "continueLoop": True,
                    "nextStep": "call_shell",
                },
                {
                    "planner": "test",
                    "summary": "Report the failed command.",
                    "reply": "The command failed.",
                    "continueLoop": False,
                    "nextStep": "done",
                },
            ]
        )

        with patch.object(
            gateway.turns.runtime_planner,
            "plan_agent_turn",
            side_effect=lambda *_args, **_kwargs: next(plans),
        ), patch.object(
            gateway.shell,
            "execute",
            return_value={
                "ok": False,
                "status": "executed",
                "result": {"ok": False, "exitCode": 7},
            },
        ):
            result = gateway.turns.run_turn(
                {
                    "message": "run a failing host command",
                    "session_id": "nonzero-shell-summary-session",
                    "client_turn_id": "nonzero-shell-summary-turn",
                }
            )

        outcome = result["shell"]["outcome"]
        self.assertEqual(outcome["status"], "failed")
        self.assertEqual(
            outcome["summary"],
            "Shell command did not complete successfully.",
        )
        self.assertNotEqual(outcome["summary"], "Shell command completed successfully.")
        self.assertEqual(result["plan"]["nextStep"], "tool_failed")

    def test_interactive_turn_does_not_probe_the_desktop_before_planning(self) -> None:
        gateway = self.gateway
        with patch.object(gateway.turns.runtime_planner, "plan_agent_turn", return_value={
            "planner": "llm", "summary": "Ready.", "reply": "Ready.", "continueLoop": False, "nextStep": "done",
        }), patch.object(type(gateway.runtime_skills), "execute", autospec=True) as execute_skill:
            result = gateway.turns.run_turn({
                "message": "What can you do?", "session_id": "ordinary", "client_turn_id": "ordinary-first",
            }, desktop_foreground=True)
        execute_skill.assert_not_called()
        self.assertEqual(result["plan"]["nextStep"], "done", result)
        self.assertFalse(result["task"]["actions"])

    def test_post_tool_provider_failure_preserves_skill_result_and_marks_run_failed(self) -> None:
        self._use_deepseek_plan_config()
        gateway = self.gateway
        gateway.runtime_sessions.load_internal_tool_block("planner-failure-session", "appearance/materials_shaders")
        stream_error = ConnectionError("upstream stream ended token=secret")
        stream_error.stream_started = True
        llm_results = [
            LlmPlanResponse(
                text='{"action":"skill","skill_tool":"unity_scan_materials","skill_params":{}}',
                usage={},
                reasoning={},
            ),
            stream_error,
        ]
        skill_calls: list[str] = []

        def fake_llm(*_args, **_kwargs):
            value = llm_results.pop(0)
            if isinstance(value, Exception):
                raise value
            return value

        def fake_skill(_owner, tool, params, agent_name=None, owner_id="", *, read_scope=None, restored_absent_paths=frozenset()):
            skill_calls.append(tool)
            return {
                "tool": tool,
                "status": "executed",
                "result": {"materialCount": 3},
            }

        with patch("vrchat_blendshape_agent.request_llm_plan_with_metadata", side_effect=fake_llm):
            with patch.object(
                type(gateway.runtime_skills),
                "execute",
                autospec=True,
                side_effect=fake_skill,
            ):
                with TestClient(composition.app) as client:
                    response = client.post(
                        "/api/app/agent/message",
                        json={
                            "message": "帮我整理列出未被使用的贴图",
                            "provider": "deepseek",
                            "providerLabel": "DeepSeek",
                            "model": "deepseek-chat",
                            "session_id": "planner-failure-session",
                            "clientTurnId": "planner-failure-turn",
                            "projectPath": r"C:\Unity\FixtureProject",
                        },
                    )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(skill_calls, ["vrcforge_scan_materials"])
        self.assertEqual(len(payload.get("steps") or []), 1)
        persisted = gateway.runtime_runs.read_chat_turn(
            payload["sessionId"], payload.get("clientTurnId") or "", payload["turnId"],
        )
        self.assertEqual(persisted["skill"]["result"]["materialCount"], 3)
        plan = payload["plan"]
        self.assertEqual(plan.get("nextStep"), "planner_failed")
        self.assertEqual(plan.get("plannerFailure", {}).get("phase"), "post_tool")
        self.assertEqual(plan.get("plannerFailure", {}).get("code"), "provider_connection_failed")
        self.assertTrue(persisted["plan"].get("providerConnected"))
        self.assertEqual(plan["reply"], "")
        self.assertEqual(plan["hardError"]["code"], "provider_connection_failed")
        self.assertNotIn("businessStatus", plan)
        self.assertNotIn("secret", str(payload))

        completed = [
            event
            for event in gateway.runtime_runs.read_events()
            if event.get("event") == "runtime_turn_completed"
        ]
        self.assertEqual(len(completed), 1)
        self.assertEqual(completed[0]["status"], "failed")

    def test_post_tool_provider_failure_is_not_replaced_by_an_older_shell_failure(self) -> None:
        self._use_deepseek_plan_config()
        gateway = self.gateway
        gateway.runtime_sessions.load_internal_tool_block("provider-over-shell-session", "appearance/materials_shaders")
        provider_error = RuntimeError("APIError service unavailable")
        provider_error.status_code = 503
        provider_error.body = {
            "type": "service_unavailable_error",
            "code": "server_is_overloaded",
            "message": "Our servers are currently overloaded. Please try again later.",
            "headers": {"x-retry-metadata": "NO_MORE_RETRY"},
        }
        provider_error.stream_started = False
        llm_results = iter(
            [
                LlmPlanResponse(
                    text='{"action":"shell","shell_command":"python missing.py"}',
                    usage={}, reasoning={}, model="deepseek-chat",
                ),
                LlmPlanResponse(
                    text='{"action":"skill","skill_tool":"unity_scan_materials","skill_params":{}}',
                    usage={}, reasoning={}, model="deepseek-chat",
                ),
                provider_error,
            ]
        )

        def fake_skill(_owner, tool, _params, agent_name=None, owner_id="", *, read_scope=None, restored_absent_paths=frozenset()):
            return {
                "ok": True,
                "tool": tool,
                "status": "executed",
                "result": {"ok": True, "materialCount": 3},
                "outcome": {
                    "status": "ok",
                    "summary": "Material scan completed.",
                    "verification": {"state": "not_required", "checks": []},
                },
            }

        def fake_model(*_args, **_kwargs):
            response = next(llm_results)
            if isinstance(response, Exception):
                raise response
            return response

        with patch(
            "vrchat_blendshape_agent.request_llm_plan_with_metadata",
            side_effect=fake_model,
        ), patch.object(gateway.shell, "execute", return_value={
            "ok": False,
            "status": "failed",
            "result": {"ok": False, "error": "Command could not be parsed."},
        }), patch.object(
            type(gateway.runtime_skills), "execute", autospec=True, side_effect=fake_skill,
        ):
            with TestClient(composition.app) as client:
                response = client.post(
                    "/api/app/agent/message",
                    json={
                        "message": "检查贴图并报告状态",
                        "provider": "deepseek",
                        "providerLabel": "DeepSeek",
                        "model": "deepseek-chat",
                        "session_id": "provider-over-shell-session",
                        "clientTurnId": "provider-over-shell-turn",
                        "projectPath": r"C:\Unity\FixtureProject",
                    },
                )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        plan = payload["plan"]
        self.assertEqual(plan["nextStep"], "planner_failed")
        self.assertEqual(plan.get("completionGate"), {
            "status": "failed", "reason": "provider_capacity",
        }, plan)
        self.assertEqual(plan["plannerFailure"]["code"], "provider_capacity")
        notice = plan.get("hardError") or plan.get("businessStatus")
        self.assertEqual(notice["detail"]["providerCode"], "server_is_overloaded")
        persisted = gateway.runtime_runs.read_chat_turn(
            payload["sessionId"], payload.get("clientTurnId") or "", payload["turnId"],
        )
        self.assertEqual(
            persisted["plan"]["plannerFailure"]["providerError"]["body"]["code"],
            "server_is_overloaded",
        )
        self.assertNotEqual(plan["summary"], "Command could not be parsed.")
        self.assertEqual(persisted["steps"][0]["outcome"]["summary"], "Command could not be parsed.")
        self.assertEqual(persisted["steps"][1]["outcome"]["status"], "ok")
        self.assertFalse(persisted["plan"].get("completionClaim", {}).get("satisfied", False))

    def test_model_cannot_claim_completion_after_canonical_tool_failure(self) -> None:
        self._use_deepseek_plan_config()
        gateway = self.gateway
        gateway.runtime_sessions.load_internal_tool_block("failed-completion-session", "appearance/materials_shaders")
        llm_results = iter(
            [
                LlmPlanResponse(
                    text='{"action":"skill","skill_tool":"unity_scan_materials","skill_params":{}}',
                    usage={},
                    reasoning={},
                ),
                LlmPlanResponse(
                    text='{"action":"reply","reply":"完成了。","summary":"done"}',
                    usage={},
                    reasoning={},
                ),
            ]
        )

        def fake_skill(_owner, tool, params, agent_name=None, owner_id="", *, read_scope=None, restored_absent_paths=frozenset()):
            return {
                "ok": False,
                "tool": tool,
                "status": "failed",
                "result": {"ok": False, "error": "material scan failed"},
                "outcome": {
                    "schema": "vrcforge.tool_result.v1",
                    "status": "failed",
                    "summary": "material scan failed",
                    "verification": {"state": "not_required", "checks": []},
                },
            }

        with patch(
            "vrchat_blendshape_agent.request_llm_plan_with_metadata",
            side_effect=lambda *_args, **_kwargs: next(llm_results),
        ):
            with patch.object(
                type(gateway.runtime_skills),
                "execute",
                autospec=True,
                side_effect=fake_skill,
            ):
                with TestClient(composition.app) as client:
                    response = client.post(
                        "/api/app/agent/message",
                        json={
                            "message": "检查材质并确认完成",
                            "provider": "deepseek",
                            "providerLabel": "DeepSeek",
                            "model": "deepseek-chat",
                            "session_id": "failed-completion-session",
                            "clientTurnId": "failed-completion-turn",
                            "projectPath": r"C:\Unity\FixtureProject",
                        },
                    )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["plan"]["nextStep"], "done")
        self.assertEqual(payload["plan"]["reply"], "完成了。")
        self.assertNotIn("taskCompletion", payload["plan"])
        self.assertEqual(payload["plan"]["task"]["status"], "reported")
        self.assertEqual(payload["turnStatus"]["status"], "completed")
        self.assertEqual(payload["steps"][0]["status"], "failed")
        persisted, completed = self._material_scan_turn(payload)
        self.assertEqual(persisted["steps"][0]["outcome"]["status"], "failed")
        self.assertEqual(completed["status"], "completed")
        task = persisted["plan"]["task"]
        self.assertEqual(task["requirements"], [])
        [scan] = task["actions"]
        self.assertEqual(scan["tool"], "vrcforge_scan_materials")
        self.assertEqual(scan["status"], "failed")
        self.assertEqual(scan["outcome"]["status"], "failed")
        self.assertEqual(scan["outcome"]["summary"], "material scan failed")

    def test_model_cannot_claim_completion_after_shell_failure(self) -> None:
        self._use_deepseek_plan_config()
        gateway = self.gateway
        llm_results = iter(
            [
                LlmPlanResponse(
                    text='{"action":"shell","shell_command":"python missing.py"}',
                    usage={},
                    reasoning={},
                ),
                LlmPlanResponse(
                    text='{"action":"reply","reply":"done","summary":"done"}',
                    usage={},
                    reasoning={},
                ),
            ]
        )

        with patch(
            "vrchat_blendshape_agent.request_llm_plan_with_metadata",
            side_effect=lambda *_args, **_kwargs: next(llm_results),
        ):
            with patch.object(
                gateway.shell,
                "execute",
                return_value={
                    "ok": False,
                    "status": "failed",
                    "result": {"ok": False, "error": "shell failed"},
                },
            ):
                with TestClient(composition.app) as client:
                    response = client.post(
                        "/api/app/agent/message",
                        json={
                            "message": "执行这个主机检查",
                            "provider": "deepseek",
                            "providerLabel": "DeepSeek",
                            "model": "deepseek-chat",
                            "sessionId": "failed-shell-session",
                            "clientTurnId": "failed-shell-turn",
                        },
                    )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["plan"]["nextStep"], "tool_failed")
        self.assertEqual(payload["plan"]["reply"], "done")
        self.assertEqual(payload["plan"]["businessStatus"]["message"], "shell failed")
        finals = [event["payload"]["summary"] for event in payload["timeline"] if event["kind"] == "assistant"]
        self.assertEqual(finals, ["done"])
        self.assertEqual(payload["shell"]["outcome"]["status"], "failed")
        completed = [
            event
            for event in gateway.runtime_runs.read_events()
            if event.get("event") == "runtime_turn_completed"
        ]
        self.assertEqual(completed[-1]["status"], "failed")

    def test_unrelated_success_cannot_clear_an_unresolved_tool_failure(self) -> None:
        self._check_material_scan_then_health(required=True)

    def test_exploratory_scan_failure_remains_in_history_after_health_succeeds(self) -> None:
        self._check_material_scan_then_health(required=False)

    def _material_scan_turn(self, payload):
        runs = self.gateway.runtime_runs
        session_id, client_turn_id, turn_id = payload["sessionId"], payload["clientTurnId"], payload["turnId"]
        persisted = runs.read_chat_turn(session_id, client_turn_id, turn_id)
        [completed] = runs.read_events(
            session_id=session_id,
            client_turn_id=client_turn_id,
            predicate=lambda event: event.get("event") == "runtime_turn_completed" and event.get("turnId") == turn_id,
        )
        return persisted, completed

    def _bind_first_requirement(self, requirement):
        # A new app message does not inherit a previous task's checklist.
        # Exercise the requirement on the actual plan which dispatches this scan.
        planner = self.gateway.turns.runtime_planner
        original = planner.plan_agent_turn

        def plan(*args, **kwargs):
            nonlocal requirement
            result = original(*args, **kwargs)
            if requirement:
                self.assertEqual(result["skillTool"], requirement["tool"])
                result["completionRequirement"] = requirement
                requirement = None
            return result

        return patch.object(planner, "plan_agent_turn", side_effect=plan)

    def _check_material_scan_then_health(self, *, required: bool) -> None:
        self._use_deepseek_plan_config()
        gateway = self.gateway
        session_id = "required-scan" if required else "exploratory-scan"
        project = str(self._unity_project())
        scan_args = {}
        requirement = {"kind": "skill", "tool": "vrcforge_scan_materials", "arguments": scan_args} if required else None
        gateway.runtime_sessions.load_internal_tool_block(
            session_id, "appearance/materials_shaders"
        )
        gateway.runtime_sessions.load_internal_tool_block(
            session_id, "diagnostics_build/compile_logs"
        )
        llm_results = iter(
            [
                LlmPlanResponse(
                    text='{"action":"skill","skill_tool":"unity_scan_materials","skill_params":{}}',
                    usage={},
                    reasoning={},
                ),
                LlmPlanResponse(
                    text='{"action":"skill","skill_tool":"health","skill_params":{}}',
                    usage={},
                    reasoning={},
                ),
                LlmPlanResponse(
                    text='{"action":"reply","reply":"done","summary":"done"}',
                    usage={},
                    reasoning={},
                ),
            ]
        )

        def fake_skill(_owner, tool, params, agent_name=None, owner_id="", *, read_scope=None, restored_absent_paths=frozenset()):
            if tool == "vrcforge_scan_materials":
                return {
                    "ok": False,
                    "tool": tool,
                    "status": "failed",
                    "result": {"ok": False, "error": "material scan failed"},
                    "outcome": {
                        "status": "failed",
                        "summary": "material scan failed",
                        "verification": {"state": "not_required", "checks": []},
                    },
                }
            return {
                "ok": True,
                "tool": tool,
                "status": "executed",
                "result": {"ok": True},
                "outcome": {
                    "status": "ok",
                    "summary": "runtime healthy",
                    "verification": {"state": "not_required", "checks": []},
                },
            }

        with self._bind_first_requirement(requirement), patch(
            "vrchat_blendshape_agent.request_llm_plan_with_metadata",
            side_effect=lambda *_args, **_kwargs: next(llm_results),
        ):
            with patch.object(
                type(gateway.runtime_skills),
                "execute",
                autospec=True,
                side_effect=fake_skill,
            ):
                with TestClient(composition.app) as client:
                    response = client.post(
                        "/api/app/agent/message",
                        json={
                            "message": "完成这个复杂检查",
                            "provider": "deepseek",
                            "providerLabel": "DeepSeek",
                            "model": "deepseek-chat",
                            "session_id": session_id,
                            "clientTurnId": session_id + "-turn",
                            "projectPath": project,
                            "projectRoot": project,
                        },
                    )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual([step["tool"] for step in payload["steps"]], [
            "vrcforge_scan_materials",
            "vrcforge_health",
        ])
        self.assertEqual(payload["plan"]["reply"], "done")
        self.assertEqual(payload["sessionId"], session_id)
        self.assertEqual([step["status"] for step in payload["steps"]], ["failed", "executed"])
        persisted, completed = self._material_scan_turn(payload)
        self.assertEqual([step["outcome"]["status"] for step in persisted["steps"]], ["failed", "ok"])
        recorded = persisted["plan"]["task"]
        scan, health = recorded["actions"]
        self.assertEqual(scan["status"], "failed")
        self.assertEqual(scan["outcome"]["status"], "failed")
        self.assertEqual(scan["outcome"]["summary"], "material scan failed")
        self.assertNotIn("supersededBy", scan)
        self.assertEqual(health["status"], "completed")
        self.assertNotEqual(health["actionId"], scan["actionId"])
        pending = gateway.runtime_sessions.pending_task(session_id, project)
        if required:
            self.assertEqual(scan["actionId"], canonical_action_id("skill", "vrcforge_scan_materials", scan_args))
            self.assertEqual(recorded["requirements"][0]["actionId"], scan["actionId"])
            self.assertEqual(pending["obligations"][0]["actionId"], scan["actionId"])
            self.assertEqual(payload["plan"]["nextStep"], "tool_failed")
            self.assertEqual(payload["plan"]["businessStatus"]["message"], "material scan failed")
            self.assertEqual(payload["plan"]["task"]["status"], "tool_failed")
            self.assertEqual(completed["status"], "failed")
        else:
            self.assertEqual(recorded["requirements"], [])
            self.assertFalse(pending)
            self.assertEqual(payload["plan"]["nextStep"], "done")
            self.assertEqual(payload["plan"]["task"]["status"], "reported")
            self.assertEqual(completed["status"], "completed")

    def test_retrying_one_failed_action_cannot_erase_another_unresolved_failure(self) -> None:
        self._use_deepseek_plan_config()
        gateway = self.gateway
        session_id = "multiple-failure-session"
        project = str(self._unity_project())
        scan_args = {"avatarPath": "A"}
        requirement = {"kind": "skill", "tool": "vrcforge_scan_materials", "arguments": scan_args}
        gateway.runtime_sessions.load_internal_tool_block(session_id, "appearance/materials_shaders")
        gateway.runtime_sessions.load_internal_tool_block(session_id, "diagnostics_build/compile_logs")
        llm_results = iter(
            [
                LlmPlanResponse(
                    text='{"action":"skill","skill_tool":"unity_scan_materials","skill_params":{"avatarPath":"A"}}',
                    usage={},
                    reasoning={},
                ),
                LlmPlanResponse(
                    text='{"action":"skill","skill_tool":"health","skill_params":{"scope":"B"}}',
                    usage={},
                    reasoning={},
                ),
                LlmPlanResponse(
                    text='{"action":"skill","skill_tool":"health","skill_params":{"scope":"B"}}',
                    usage={},
                    reasoning={},
                ),
                LlmPlanResponse(
                    text='{"action":"reply","reply":"done","summary":"done"}',
                    usage={},
                    reasoning={},
                ),
            ]
        )
        health_attempts = 0

        def fake_skill(_owner, tool, params, agent_name=None, owner_id="", *, read_scope=None, restored_absent_paths=frozenset()):
            nonlocal health_attempts
            if tool == "vrcforge_scan_materials":
                summary = "material scan failed"
                status = "failed"
            else:
                health_attempts += 1
                summary = "health failed" if health_attempts == 1 else "health recovered"
                status = "failed" if health_attempts == 1 else "ok"
            return {
                "ok": status == "ok",
                "tool": tool,
                "status": "executed" if status == "ok" else "failed",
                "result": {"ok": status == "ok"},
                "outcome": {
                    "status": status,
                    "summary": summary,
                    "verification": {"state": "not_required", "checks": []},
                },
            }

        with self._bind_first_requirement(requirement), patch(
            "vrchat_blendshape_agent.request_llm_plan_with_metadata",
            side_effect=lambda *_args, **_kwargs: next(llm_results),
        ):
            with patch.object(
                type(gateway.runtime_skills),
                "execute",
                autospec=True,
                side_effect=fake_skill,
            ):
                with TestClient(composition.app) as client:
                    response = client.post(
                        "/api/app/agent/message",
                        json={
                            "message": "完成多项检查",
                            "provider": "deepseek",
                            "providerLabel": "DeepSeek",
                            "model": "deepseek-chat",
                            "session_id": session_id,
                            "clientTurnId": "multiple-failure-turn",
                            "projectPath": project,
                            "projectRoot": project,
                        },
                    )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["plan"]["nextStep"], "tool_failed")
        self.assertEqual(payload["plan"]["reply"], "done")
        self.assertEqual(payload["plan"]["businessStatus"]["message"], "material scan failed")
        persisted, completed = self._material_scan_turn(payload)
        self.assertEqual(completed["status"], "failed")
        actions = persisted["plan"]["task"]["actions"]
        scan = next(item for item in actions if item["tool"] == "vrcforge_scan_materials")
        health = next(item for item in actions if item["tool"] == "vrcforge_health")
        self.assertEqual(scan["actionId"], canonical_action_id("skill", "vrcforge_scan_materials", scan_args))
        self.assertEqual(scan["status"], "failed")
        self.assertEqual(health["status"], "completed")

    @provider_plan_fixture
    def test_provider_model_followup_replies_without_tooling(self) -> None:
        gateway = self.gateway
        with patch.object(type(gateway.runtime_skills), "execute", autospec=True) as execute_skill:
            with TestClient(composition.app) as client:
                response = client.post(
                    "/api/app/agent/message",
                    json={
                        "message": "追问：只回答上一条用了哪个供应商和模型。",
                        "history": [
                            {"role": "user", "text": "hello"},
                            {"role": "agent", "text": "hi"},
                        ],
                        "provider": "deepseek",
                        "providerLabel": "DeepSeek",
                        "model": "deepseek-v4-pro",
                    },
                )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        plan = payload["plan"]
        self.assertEqual(plan.get("nextStep"), "done")
        self.assertIn("DeepSeek", plan.get("reply", ""))
        self.assertIn("deepseek-v4-pro", plan.get("reply", ""))
        self.assertNotIn("write", payload)
        self.assertNotIn("skill", payload)
        self.assertEqual(payload.get("steps", []), [])
        execute_skill.assert_not_called()

    def test_gateway_correction_supersedes_the_original_unresolved_failure(self) -> None:
        gateway = self.gateway
        bad_arguments = {"avatarPath": "MissingAvatar"}
        good_arguments = {"avatarPath": "AvatarRoot"}
        failed_action_id = canonical_action_id(
            "skill", "vrcforge_scan_materials", bad_arguments
        )
        corrected_action_id = canonical_action_id(
            "skill", "vrcforge_scan_materials", good_arguments
        )
        plans = iter(
            [
                {
                    "planner": "llm",
                    "summary": "Inspect the requested avatar.",
                    "skillNeeded": True,
                    "skillTool": "vrcforge_scan_materials",
                    "skillParams": bad_arguments,
                    "continueLoop": True,
                    "nextStep": "call_skill",
                },
                {
                    "planner": "llm",
                    "summary": "Correct the avatar path and retry.",
                    "skillNeeded": True,
                    "skillTool": "vrcforge_scan_materials",
                    "skillParams": good_arguments,
                    "correctionForActionId": failed_action_id,
                    "continueLoop": True,
                    "nextStep": "call_skill",
                },
                {
                    "planner": "llm",
                    "summary": "The corrected scan completed.",
                    "reply": "The corrected scan completed.",
                    "continueLoop": False,
                    "nextStep": "done",
                    "completionClaim": {
                        "satisfied": True,
                        "evidenceActionIds": [corrected_action_id],
                    },
                },
            ]
        )

        def execute_skill(_owner, tool, params, agent_name=None, owner_id="", *, read_scope=None, restored_absent_paths=frozenset()):
            assert tool == "vrcforge_scan_materials"
            failed = params.get("avatarPath") == "MissingAvatar"
            return {
                "ok": not failed,
                "tool": tool,
                "status": "failed" if failed else "executed",
                "result": {"ok": not failed, "materials": []},
                "outcome": {
                    "status": "failed" if failed else "ok",
                    "summary": "avatar missing" if failed else "materials scanned",
                    "verification": {"state": "not_required", "checks": []},
                },
            }

        with patch.object(
            gateway.turns.runtime_planner,
            "plan_agent_turn",
            side_effect=lambda *_args, **_kwargs: next(plans),
        ), patch.object(
            type(gateway.runtime_skills),
            "execute",
            autospec=True,
            side_effect=execute_skill,
        ):
            result = gateway.turns.run_turn(
                {
                    "message": "scan the selected avatar materials",
                    "session_id": "correction-session",
                    "clientTurnId": "correction-turn",
                }
            )

        self.assertEqual(result["plan"]["nextStep"], "done", result)
        self.assertNotIn("taskCompletion", result["plan"])
        actions = result["task"]["actions"]
        self.assertEqual(actions[0]["status"], "superseded")
        self.assertEqual(actions[0]["supersededBy"], corrected_action_id)

    def test_llm_schema_failure_is_refed_for_correction_without_handler_call(self) -> None:
        gateway = self.gateway
        gateway.runtime_sessions.load_internal_tool_block("schema-refeed-session", "appearance/materials_shaders")
        project = self._unity_project()
        prompts: list[str] = []
        responses = iter(
            [
                LlmPlanResponse(
                    text=json.dumps(
                        {
                            "action": "skill",
                            "skill_tool": "unity_scan_materials",
                            "skill_params": {"avatarPath": 42},
                        }
                    ),
                    usage={},
                    reasoning={},
                ),
                LlmPlanResponse(
                    text=json.dumps(
                        {
                            "action": "reply",
                            "reply": "The invalid tool arguments were not executed.",
                        }
                    ),
                    usage={},
                    reasoning={},
                ),
            ]
        )

        def fake_llm(*args, **_kwargs):
            prompts.append(str(args[1]))
            return next(responses)

        with patch(
            "vrchat_blendshape_agent.request_llm_plan_with_metadata",
            side_effect=fake_llm,
        ), patch.object(
            type(gateway.runtime_skills),
            "execute",
            autospec=True,
        ) as execute_skill:
            result = gateway.turns.run_turn(
                {
                    "message": "inspect the selected avatar materials",
                    "provider": "openai",
                    "model": "fixture",
                    "projectPath": str(project),
                    "projectRoot": str(project),
                    "session_id": "schema-refeed-session",
                    "client_turn_id": "schema-refeed-turn",
                }
            )

        execute_skill.assert_not_called()
        self.assertEqual(len(prompts), 2)
        self.assertIn("planner_invalid_response", prompts[1])
        self.assertIn("argumentValidationIssues=avatarPath:wrong_type->string", prompts[1])
        self.assertIn("planner_validation_", prompts[1])
        self.assertEqual(result["plan"]["nextStep"], "done")
        self.assertEqual(result["plan"]["reply"], "The invalid tool arguments were not executed.")
        self.assertIsNot(result["plan"].get("completionSatisfied"), True)
        self.assertEqual(result["steps"][0]["kind"], "planner_validation")
        self.assertEqual(result["steps"][0]["tool"], "unity_scan_materials")
        self.assertEqual(result["steps"][0]["status"], "failed")
        expected_issues = [{"path": "avatarPath", "code": "wrong_type", "expected": "string"}]
        self.assertEqual(result["steps"][0]["issues"], expected_issues)
        persisted = gateway.runtime_runs.list_runs(client_turn_id="schema-refeed-turn")["runs"][0]
        self.assertEqual(persisted["steps"][0]["issues"], expected_issues)
        events = [json.loads(line) for line in gateway.audit.path.read_text(encoding="utf-8").splitlines()]
        validation_event = next(event for event in events if event.get("event") == "runtime_planner_argument_rejected"
                                and event.get("clientTurnId") == "schema-refeed-turn")
        self.assertEqual(validation_event["issues"], expected_issues)
        self.assertNotIn("arguments", validation_event)

    def test_budget_pause_preserves_planner_argument_failure(self) -> None:
        gateway = self.gateway
        project = self._unity_project()
        responses = iter(
            [
                LlmPlanResponse(
                    text=json.dumps({
                        "action": "skill",
                        "skill_tool": "unity_scan_materials",
                        "skill_params": {"avatarPath": 42},
                    }),
                    usage={}, reasoning={},
                ),
                LlmPlanResponse(
                    text=json.dumps({
                        "action": "reply",
                        "reply": "The remaining turn budget is insufficient to correct the tool arguments.",
                    }),
                    usage={}, reasoning={},
                ),
            ]
        )

        with patch("vrchat_blendshape_agent.request_llm_plan_with_metadata", side_effect=lambda *_a, **_k: next(responses)):
            result = gateway.turns.run_turn({
                "message": "inspect materials",
                "projectPath": str(project),
                "projectRoot": str(project),
                "session_id": "budget-planner-failure-session",
                "client_turn_id": "budget-planner-failure-turn",
                "maxAgenticTurns": 1,
            })

        self.assertEqual(result["plan"]["nextStep"], "paused", result)
        self.assertEqual(result["plan"]["reason"], "model_turn_budget_exhausted")
        self.assertIsNot(result["plan"].get("completionSatisfied"), True)
        self.assertTrue(any(
            step.get("kind") == "planner_validation" and step.get("status") == "failed"
            for step in result["steps"]
        ), result)

    def test_supervised_write_misclassified_as_skill_is_refed_then_requests_approval(self) -> None:
        gateway = self.gateway
        gateway.runtime_sessions.load_internal_tool_block(
            "write-kind-correction-session", "diagnostics_build/validation_performance"
        )
        prompts: list[str] = []
        angles = ["front", "side_left", "side_right", "back"]
        project = self._unity_project()
        responses = iter(
            [
                LlmPlanResponse(
                    text=json.dumps(
                        {
                            "action": "skill",
                            "skill_tool": "capture_multi_screenshot",
                            "skill_params": {"angles": angles},
                        }
                    ),
                    usage={},
                    reasoning={},
                ),
                LlmPlanResponse(
                    text=json.dumps(
                        {
                            "action": "write",
                            "write_tool": "capture_multi_screenshot",
                            "write_params": {
                                "angles": angles,
                                "projectPath": str(project),
                            },
                        }
                    ),
                    usage={},
                    reasoning={},
                ),
            ]
        )

        def fake_llm(*args, **_kwargs):
            prompts.append(str(args[1]))
            return next(responses)

        with patch(
            "vrchat_blendshape_agent.request_llm_plan_with_metadata",
            side_effect=fake_llm,
        ), patch.object(
            type(gateway.runtime_skills),
            "execute",
            autospec=True,
        ) as execute_skill:
            result = gateway.turns.run_turn(
                {
                    "message": "Capture several views and verify their coverage.",
                    "provider": "openai",
                    "model": "fixture",
                    "projectPath": str(project),
                    "projectRoot": str(project),
                    "session_id": "write-kind-correction-session",
                    "client_turn_id": "write-kind-correction-turn",
                }
            )

        execute_skill.assert_not_called()
        self.assertEqual(len(prompts), 2)
        self.assertIn("The selected tool is a supervised write", prompts[1])
        self.assertIn("planner_validation_", prompts[1])
        self.assertEqual(result["plan"]["nextStep"], "needs_user_action", result)
        self.assertEqual(result["write"]["status"], "awaiting_approval")
        approval_id = result["write"]["approvalId"]
        approval = next(
            item
            for item in gateway.approval_transactions.list_approvals()
            if item["id"] == approval_id
        )
        self.assertEqual(approval["targetTool"], "vrcforge_capture_multi_screenshot")
        self.assertEqual(approval["status"], "pending")
        self.assertEqual(
            [step["kind"] for step in result["steps"]],
            ["planner_validation", "write"],
        )
        self.assertEqual(result["steps"][0]["status"], "failed")

    @provider_plan_fixture
    def test_provider_multi_angle_capture_requests_write_approval(self) -> None:
        gateway = self.gateway
        project = self._unity_project()

        with patch.object(
            type(gateway.runtime_skills),
            "execute",
            autospec=True,
        ) as execute_skill:
            result = gateway.turns.run_turn(
                {
                    "message": "Capture front and back views for full coverage.",
                    "provider": "openai",
                    "model": "fixture",
                    "projectPath": str(project),
                    "projectRoot": str(project),
                    "session_id": "provider-multi-capture-session",
                    "client_turn_id": "provider-multi-capture-turn",
                }
            )

        execute_skill.assert_not_called()
        self.assertEqual(result["plan"]["planner"], "llm")
        self.assertEqual(result["plan"]["nextStep"], "needs_user_action", result)
        self.assertEqual(result["write"]["status"], "awaiting_approval")
        approval_id = result["write"]["approvalId"]
        approval = next(
            item
            for item in gateway.approval_transactions.list_approvals()
            if item["id"] == approval_id
        )
        self.assertEqual(approval["targetTool"], "vrcforge_capture_multi_screenshot")
        self.assertEqual(approval["status"], "pending")
        self.assertFalse(approval["taskContext"]["continueAfterApproval"])
        self.assertEqual(
            [(step["kind"], step["status"]) for step in result["steps"]],
            [("write", "awaiting_approval")],
        )

    def test_approved_multi_capture_runs_bound_visual_audit_without_replaying_write(self) -> None:
        gateway = self.gateway
        gateway.runtime_sessions.load_internal_tool_block(
            "managed-visual-chain-session", "diagnostics_build/validation_performance"
        )
        project = self._unity_project()
        message = "Capture front and back views, then run a visual audit."
        capture_arguments: dict[str, object] = {
            "projectPath": str(project),
        }
        audit_arguments = {"captureReceipt": "managed-visual-receipt"}
        capture_action_id = canonical_action_id(
            "write",
            "vrcforge_capture_multi_screenshot",
            {**capture_arguments, "projectPath": str(project)},
        )
        audit_action_id = canonical_action_id(
            "skill",
            "vrcforge_vision_audit_multi",
            audit_arguments,
        )
        planner_prompts: list[str] = []

        def plan_visual_journey(prompt):
            planner_prompts.append(str(prompt))
            if len(planner_prompts) == 1:
                payload = {
                    "action": "write",
                    "write_tool": "capture_multi_screenshot",
                    "write_params": capture_arguments,
                    "summary": "Capture the approved fixed-angle views.",
                }
            elif len(planner_prompts) == 2:
                payload = {
                    "action": "skill",
                    "skill_tool": "vision_audit_multi",
                    "skill_params": audit_arguments,
                    "summary": "Audit the managed fixed-angle capture.",
                }
            else:
                payload = {
                    "action": "reply",
                    "reply": "Every frozen angle passed the visual audit.",
                    "completion_claim": {
                        "satisfied": True,
                        "evidence_action_ids": [
                            capture_action_id,
                            audit_action_id,
                        ],
                    },
                }
            return PlannerModelResult(
                text=json.dumps(payload),
                usage={},
                reasoning={},
                planner_label="OpenAI · gpt-4o",
            )

        with patch.object(
            composition.PROVIDER_CONFIGURATION,
            "current_api_config",
            return_value=ProviderApiConfig(
                provider="openai",
                api_key="fixture-key",
                base_url="https://fixture.invalid/v1",
                model="gpt-4o",
            ),
        ), patch.object(
            composition.PROVIDER_CONFIGURATION,
            "current_vision_config",
            return_value=SimpleNamespace(
                provider="",
                api_key="",
                base_url="",
                model="",
                api_type="",
                enabled=False,
                gateway=SimpleNamespace(mode=""),
            ),
        ), patch.object(
            composition._RUNTIME_PLANNER_MODEL,
            "plan",
            side_effect=plan_visual_journey,
        ) as request_model:
            initial = gateway.turns.run_turn(
                {
                    "message": message,
                    "provider": "openai",
                    "model": "gpt-4o",
                    "projectPath": str(project),
                    "projectRoot": str(project),
                    "session_id": "managed-visual-chain-session",
                    "client_turn_id": "managed-visual-chain-turn",
                }
            )

            self.assertIn("approvalId", initial)
            approval_id = initial["approvalId"]
            stored_approval = gateway._approvals[approval_id]
            task_context = stored_approval["taskContext"]
            self.assertEqual(task_context["requestedActionId"], capture_action_id)
            self.assertTrue(task_context["continueAfterApproval"])

            capture_result = {
                "ok": True,
                "captureReceipt": "managed-visual-receipt",
                "captureEvidenceId": "visual-fixture",
                "angles": ["front", "back"],
                "evidence": [
                    {"ref": "visual-fixture", "kind": "managed_visual_capture"}
                ],
            }
            capture_outcome = {
                "status": "ok",
                "summary": "The approved multi-angle capture completed.",
                "evidence": [
                    {"ref": "visual-fixture", "kind": "managed_visual_capture"}
                ],
                "verification": {"state": "not_required", "checks": []},
            }
            completion = approval_completion(
                task_context,
                raw_result=capture_result,
                outcome=capture_outcome,
            )
            self.assertIsNotNone(completion)
            execution = {
                "status": "applied",
                "result": capture_result,
                "taskCompletion": completion,
            }
            terminal_approval = {
                **stored_approval,
                "status": "applied",
            }
            execution["approval"] = terminal_approval
            execution["checkpoint"] = {
                "id": "checkpoint-managed-visual",
                "ok": True,
            }
            approval_count = len(gateway.approval_transactions.list_approvals())

            def execute_visual_audit(
                _owner,
                tool_name,
                params,
                agent_name=None,
                owner_id="",
                *,
                read_scope=None,
                restored_absent_paths=frozenset(),
            ):
                self.assertEqual(tool_name, "vrcforge_vision_audit_multi")
                self.assertEqual(params["captureReceipt"], "managed-visual-receipt")
                self.assertEqual(params["_runtimeSessionId"], "managed-visual-chain-session")
                self.assertIn(
                    capture_action_id,
                    params["_taskSeed"]["managedVisualCaptureActionIds"],
                )
                return {
                    "tool": tool_name,
                    "status": "executed",
                    "result": {
                        "ok": True,
                        "visualVerified": True,
                        "coverageComplete": True,
                        "captureEvidenceVerified": True,
                        "captureEvidenceId": "visual-fixture",
                        "evidence": [
                            {
                                "ref": "visual-fixture",
                                "kind": "managed_visual_capture",
                            }
                        ],
                    },
                    "outcome": {
                        "status": "ok",
                        "summary": "Every frozen angle passed the visual audit.",
                        "evidence": [
                            {
                                "ref": "visual-fixture",
                                "kind": "managed_visual_capture",
                            }
                        ],
                        "verification": {"state": "not_required", "checks": []},
                    },
                }

            with patch.object(
                type(gateway.runtime_skills),
                "execute",
                autospec=True,
                side_effect=execute_visual_audit,
            ) as execute_skill:
                continuation = gateway.continuations.resume_runtime_task_after_approval(
                    terminal_approval,
                    execution,
                )

        self.assertEqual(request_model.call_count, 3)
        self.assertIn("captureReceipt=managed-visual-receipt", planner_prompts[1])
        self.assertIn("vrcforge_vision_audit_multi", planner_prompts[2])
        execute_skill.assert_called_once()
        self.assertIsNotNone(continuation)
        self.assertEqual(
            len(gateway.approval_transactions.list_approvals()),
            approval_count,
        )
        self.assertEqual(continuation["task"]["taskId"], initial["task"]["taskId"])
        self.assertEqual(continuation["plan"]["nextStep"], "done", continuation)
        self.assertEqual(continuation["task"]["status"], "reported")
        self.assertEqual([step["status"] for step in continuation["task"]["actions"]], ["completed", "completed"])
        self.assertEqual(continuation["plan"]["planner"], "llm")
        self.assertEqual(
            continuation["plan"]["task"]["taskId"],
            initial["task"]["taskId"],
        )
        self.assertEqual(
            [action["tool"] for action in continuation["task"]["actions"]],
            [
                "vrcforge_capture_multi_screenshot",
                "vrcforge_vision_audit_multi",
            ],
        )
        capture_transaction = continuation["task"]["actions"][0]["writeTransaction"]
        self.assertEqual(capture_transaction["approvalId"], approval_id)
        self.assertEqual(capture_transaction["checkpointId"], "checkpoint-managed-visual")
        self.assertEqual(capture_transaction["actionId"], capture_action_id)
        self.assertEqual(capture_transaction["taskId"], initial["task"]["taskId"])
        self.assertEqual(
            [step["tool"] for step in continuation["steps"]],
            [
                "vrcforge_capture_multi_screenshot",
                "vrcforge_vision_audit_multi",
            ],
        )
        self.assertTrue(continuation["steps"][0]["historical"])
        self.assertEqual(continuation["contextUsage"]["requestCount"], 3)

    def test_failed_visual_audit_reenters_planner_once_without_replaying_receipt(self) -> None:
        gateway = self.gateway
        session_id = "visual-clipping-correction-session"
        gateway.runtime_sessions.load_internal_tool_block(session_id, "attachments")
        project = self._unity_project()
        plans: list[dict[str, object]] = []

        def plan_agent_turn(*args, **_kwargs):
            plans.append({"prompt": str(args[1]) if len(args) > 1 else ""})
            if len(plans) == 1:
                return {
                    "planner": "llm",
                    "skillNeeded": True,
                    "skillTool": "vision_audit_multi",
                    "skillParams": {"captureReceipt": "managed-visual-receipt"},
                    "continueLoop": True,
                    "nextStep": "call_skill",
                }
            return {
                "planner": "llm",
                "reply": "仍发现 back 角 clipping，不能宣称完成。",
                "completionClaim": {"satisfied": False},
                "continueLoop": False,
                "nextStep": "done",
            }

        def failed_visual_audit(_owner, tool_name, _params, agent_name=None, owner_id="", *, read_scope=None, restored_absent_paths=frozenset()):
            assert tool_name == "vision_audit_multi"
            return {
                "tool": tool_name,
                "status": "executed",
                "result": {
                    "ok": True,
                    "overallStatus": "clipping",
                    "coverageComplete": True,
                    "visualVerified": False,
                    "captureEvidenceVerified": True,
                    "results": [{"angle": "back", "status": "clipping"}],
                    "captureReceipt": "managed-visual-receipt",
                },
                "outcome": {"status": "ok", "summary": "back clipping"},
            }

        with patch.object(
            gateway.turns.runtime_planner,
            "plan_agent_turn",
            side_effect=plan_agent_turn,
        ), patch.object(
            type(gateway.runtime_skills),
            "execute",
            autospec=True,
            side_effect=failed_visual_audit,
        ) as execute_skill:
            result = gateway.turns.run_turn(
                {
                    "message": "Audit the managed capture and correct any clipping.",
                    "projectPath": str(project),
                    "projectRoot": str(project),
                    "session_id": session_id,
                    "client_turn_id": "visual-clipping-correction-turn",
                }
            )

        assert len(plans) >= 2, result
        assert execute_skill.call_count == 1
        assert "overallStatus" in plans[1]["prompt"]
        assert result["plan"]["nextStep"] in {"tool_failed", "done"}, result
        assert any(
            step.get("tool") == "vision_audit_multi"
            for step in result["steps"]
        )


    def test_visual_failure_does_not_terminate_running_child_correction(self) -> None:
        gateway = self.gateway
        project = self._unity_project()
        for child_tool in ("vrcforge_delegate_subagent", "vrcforge_resume_subagent"):
            with self.subTest(child_tool=child_tool):
                session_id = f"visual-correction-{child_tool}"
                gateway.runtime_sessions.load_internal_tool_block(session_id, "attachments")
                child_arguments = ({"role": "project_index_review", "task": "Inspect clipping"}
                                   if child_tool == "vrcforge_delegate_subagent" else
                                   {"taskId": "child", "task": "Inspect remaining clipping"})
                plans = iter([
                    {"planner": "llm", "skillNeeded": True,
                     "skillTool": "vrcforge_vision_audit_multi", "skillParams": {"captureReceipt": "capture"},
                     "continueLoop": True, "nextStep": "call_skill"},
                    {"planner": "llm", "skillNeeded": True,
                     "skillTool": child_tool, "skillParams": child_arguments,
                     "continueLoop": True, "nextStep": "call_skill"},
                    {"planner": "llm", "reply": "Waiting for correction.",
                     "completionClaim": {"satisfied": False}, "continueLoop": False, "nextStep": "done"},
                ])

                def execute(_owner, tool_name, _params, agent_name=None, owner_id="", *, read_scope=None, restored_absent_paths=frozenset()):
                    raw = ({"ok": True, "overallStatus": "clipping", "visualVerified": False,
                            "coverageComplete": True, "captureEvidenceVerified": True,
                            "results": [{"angle": "back", "status": "clipping"}], "captureReceipt": "capture"}
                           if tool_name == "vrcforge_vision_audit_multi" else
                           {"ok": True, "status": "running", "taskId": "child"})
                    return {"tool": tool_name, "status": "executed", "result": raw,
                            "outcome": {"status": "ok", "summary": "observed"}}

                with patch.object(composition.PROVIDER_MODEL_CATALOG, "resolve_context_limit", return_value=65536), patch.object(
                    gateway.turns.runtime_planner, "plan_agent_turn", side_effect=lambda *_a, **_k: next(plans),
                ), patch.object(
                    type(gateway.runtime_skills), "execute", autospec=True, side_effect=execute,
                ) as execute_skill:
                    result = gateway.turns.run_turn({"message": "Inspect and correct clipping.",
                        "projectPath": str(project), "projectRoot": str(project),
                        "session_id": session_id, "client_turn_id": session_id})

                self.assertEqual(execute_skill.call_count, 2, [(s.get("tool"), s.get("status"), s.get("issues")) for s in result["steps"]])
                self.assertEqual(result["plan"]["nextStep"], "waiting_for_tool", result["plan"])
                self.assertEqual(result["plan"]["task"]["status"], "running")
                audit = next(a for a in result["plan"]["task"]["actions"] if a["tool"] == "vrcforge_vision_audit_multi")
                self.assertEqual(audit["status"], "failed")
                self.assertEqual(audit["outcome"]["verification"]["state"], "failed")

    def test_visual_correction_is_bounded_even_when_receipt_ids_change(self) -> None:
        from agent_general_no_progress import LOOP_STOP_THRESHOLD

        gateway = self.gateway
        session_id = "visual-progress-correction-session"
        gateway.runtime_sessions.load_internal_tool_block(session_id, "attachments")
        project = self._unity_project()
        plans: list[dict[str, object]] = []

        def plan_agent_turn(*args, **_kwargs):
            plans.append({"prompt": str(args[1]) if len(args) > 1 else ""})
            assert len(plans) <= LOOP_STOP_THRESHOLD + 1, "The unchanged finding must stop after the earlier progress"
            return {
                "planner": "llm", "skillNeeded": True,
                "skillTool": "vrcforge_vision_audit_multi",
                "skillParams": {"captureReceipt": f"managed-progress-{len(plans)}"},
                "continueLoop": True, "nextStep": "call_skill",
            }

        def visual_audit(_owner, tool_name, _params, agent_name=None, owner_id="", *, read_scope=None, restored_absent_paths=frozenset()):
            first = len(plans) == 1
            return {
                "tool": tool_name, "status": "executed",
                "result": {
                    "ok": True, "overallStatus": "clipping",
                    "coverageComplete": True, "visualVerified": False,
                    "captureEvidenceVerified": True,
                    "avatarDigest": "fixture-avatar",
                    "screenshotId": f"image-{len(plans)}", "timestamp": len(plans),
                    "results": (
                        [{"angle": "front", "status": "clipping"},
                         {"angle": "side_left", "status": "pass"}]
                        if first else
                        [{"angle": "front", "status": "pass"},
                         {"angle": "side_left", "status": "pass"},
                         {"angle": "side_right", "status": "clipping"}]
                    ),
                },
                "outcome": {"status": "ok", "summary": "structured visual findings"},
            }

        with patch.object(gateway.turns.runtime_planner, "plan_agent_turn", side_effect=plan_agent_turn), patch.object(
            type(gateway.runtime_skills), "execute", autospec=True, side_effect=visual_audit,
        ) as execute_skill:
            result = gateway.turns.run_turn({
                "message": "Inspect the current views and correct the visible problems.",
                "projectPath": str(project), "projectRoot": str(project),
                "session_id": session_id, "client_turn_id": "visual-progress-correction-turn",
            })

        assert execute_skill.call_count == LOOP_STOP_THRESHOLD + 1, result["plan"]
        assert len(plans) == LOOP_STOP_THRESHOLD + 1
        assert result["plan"]["nextStep"] == "loop_suppressed"
        assert all(step["result"]["visualVerified"] is False for step in result["steps"])
        assert result["task"]["status"] != "completed"

    def test_permanent_visual_provider_rejection_refeeds_route_and_discards_images(self) -> None:
        gateway = self.gateway
        gateway.runtime_sessions.load_internal_tool_block(
            "managed-visual-rejection-session", "diagnostics_build/validation_performance"
        )
        project = self._unity_project()
        message = "Capture front and back views, then run a visual audit."
        planner_prompts: list[str] = []

        def plan_visual_failure(prompt):
            planner_prompts.append(str(prompt))
            if len(planner_prompts) == 1:
                payload = {
                    "action": "write",
                    "write_tool": "capture_multi_screenshot",
                    "write_params": {
                        "projectPath": str(project),
                    },
                    "summary": "Capture the approved fixed-angle views.",
                }
            else:
                payload = {
                    "action": "skill",
                    "skill_tool": "vision_audit_multi",
                    "skill_params": {
                        "captureReceipt": "managed-rejected-visual-receipt"
                    },
                    "summary": "Audit the managed fixed-angle capture.",
                }
            return PlannerModelResult(
                text=json.dumps(payload),
                planner_label="DeepSeek · deepseek-chat",
            )

        with patch.object(
            composition.PROVIDER_CONFIGURATION,
            "current_api_config",
            return_value=ProviderApiConfig(
                provider="deepseek",
                api_key="fixture-key",
                base_url="https://api.deepseek.com",
                model="deepseek-chat",
            ),
        ), patch.object(
            composition.PROVIDER_CONFIGURATION,
            "current_vision_config",
            return_value=SimpleNamespace(
                provider="",
                api_key="",
                base_url="",
                model="",
                api_type="",
                enabled=False,
                gateway=SimpleNamespace(mode=""),
            ),
        ), patch.object(
            composition._RUNTIME_PLANNER_MODEL,
            "plan",
            side_effect=plan_visual_failure,
        ) as request_model:
            initial = gateway.turns.run_turn(
                {
                    "message": message,
                    "provider": "deepseek",
                    "model": "deepseek-chat",
                    "projectPath": str(project),
                    "projectRoot": str(project),
                    "session_id": "managed-visual-rejection-session",
                    "client_turn_id": "managed-visual-rejection-turn",
                }
            )

            approval_id = initial["approvalId"]
            stored_approval = gateway._approvals[approval_id]
            task_context = stored_approval["taskContext"]
            capture_result = {
                "ok": True,
                "captureReceipt": "managed-rejected-visual-receipt",
                "captureEvidenceId": "visual-rejected-fixture",
                "angles": ["front", "back"],
                "evidence": [
                    {"ref": "visual-rejected-fixture", "kind": "managed_visual_capture"}
                ],
            }
            completion = approval_completion(
                task_context,
                raw_result=capture_result,
                outcome={
                    "status": "ok",
                    "summary": "The approved multi-angle capture completed.",
                    "evidence": capture_result["evidence"],
                    "verification": {"state": "not_required", "checks": []},
                },
            )
            self.assertIsNotNone(completion)
            terminal_approval = {**stored_approval, "status": "applied"}
            execution = {
                "status": "applied",
                "result": capture_result,
                "taskCompletion": completion,
                "approval": terminal_approval,
                "checkpoint": {"id": "checkpoint-managed-visual-rejected", "ok": True},
            }
            provider_summary = (
                "DeepSeek · deepseek-chat (source=main, errorType=provider_rejected): "
                "HTTP 400 images are not supported. Original images were discarded."
            )

            def execute_visual_audit(
                _owner,
                tool_name,
                params,
                agent_name=None,
                owner_id="",
                *,
                read_scope=None,
                restored_absent_paths=frozenset(),
            ):
                self.assertEqual(tool_name, "vrcforge_vision_audit_multi")
                self.assertEqual(params["captureReceipt"], "managed-rejected-visual-receipt")
                return {
                    "ok": True,
                    "status": "needs_user_action",
                    "tool": tool_name,
                    "result": {
                        "ok": False,
                        "status": "needs_user_action",
                        "summary": provider_summary,
                        "retryable": False,
                        "retainImages": False,
                    },
                    "outcome": {
                        "status": "needs_user_action",
                        "summary": provider_summary,
                        "error": {
                            "type": "provider_rejected",
                            "code": "provider_rejected",
                            "retryable": False,
                            "provider": "deepseek",
                            "providerLabel": "DeepSeek",
                            "model": "deepseek-chat",
                            "source": "main",
                            "retainImages": False,
                            "disposition": "discarded",
                        },
                        "evidence": [],
                        "verification": {"state": "not_required", "checks": []},
                    },
                }

            with patch.object(
                type(gateway.runtime_skills),
                "execute",
                autospec=True,
                side_effect=execute_visual_audit,
            ) as execute_skill:
                continuation = gateway.continuations.resume_runtime_task_after_approval(
                    terminal_approval,
                    execution,
                )

        self.assertEqual(request_model.call_count, 2)
        self.assertIn("captureReceipt=managed-rejected-visual-receipt", planner_prompts[1])
        execute_skill.assert_called_once()
        self.assertIsNotNone(continuation)
        self.assertEqual(continuation["plan"]["nextStep"], "needs_user_action", continuation)
        self.assertEqual(continuation["task"]["status"], "needs_user_action")
        self.assertNotIn("Audit one frozen fixed-angle", continuation["plan"]["reply"])
        audit_action = continuation["task"]["actions"][-1]
        self.assertEqual(audit_action["tool"], "vrcforge_vision_audit_multi")
        self.assertEqual(audit_action["outcome"]["summary"], provider_summary)
        self.assertEqual(audit_action["status"], "needs_user_action")
        self.assertEqual(audit_action["outcome"]["error"]["provider"], "deepseek")
        self.assertEqual(audit_action["outcome"]["error"]["model"], "deepseek-chat")
        self.assertFalse(audit_action["outcome"]["error"]["retainImages"])
        self.assertEqual(audit_action["outcome"]["error"]["disposition"], "discarded")

    def test_visual_audit_without_provider_capability_creates_no_capture_approval(self) -> None:
        gateway = self.gateway
        project = self._unity_project()
        approval_count = len(gateway.approval_transactions.list_approvals())

        with patch.object(
            composition.PROVIDER_CONFIGURATION,
            "current_api_config",
            return_value=ProviderApiConfig(
                provider="",
                api_key="",
                base_url="",
                model="",
            ),
        ), patch.object(
            composition.PROVIDER_CONFIGURATION,
            "current_vision_config",
            return_value=SimpleNamespace(
                provider="",
                api_key="",
                base_url="",
                model="",
                enabled=False,
            ),
        ), patch(
            "vrchat_blendshape_agent.request_llm_plan_with_metadata",
            side_effect=AssertionError("missing visual capability must fail before Provider sampling"),
        ) as request_model, patch.object(
            type(gateway.runtime_skills),
            "execute",
            autospec=True,
        ) as execute_skill:
            result = gateway.turns.run_turn(
                {
                    "message": "Capture front and back views, then run a visual audit.",
                    "projectPath": str(project),
                    "projectRoot": str(project),
                    "session_id": "visual-capability-preflight-session",
                    "client_turn_id": "visual-capability-preflight-turn",
                }
            )

        request_model.assert_not_called()
        execute_skill.assert_not_called()
        self.assertEqual(
            len(gateway.approval_transactions.list_approvals()),
            approval_count,
        )
        self.assertNotIn("write", result)
        self.assertEqual(result.get("steps", []), [])
        self.assertEqual(result["plan"]["nextStep"], "planner_failed")
        self.assertEqual(
            result["plan"]["plannerFailure"],
            {
                "code": "provider_not_configured",
                "phase": "initial",
                "retryable": False,
            },
        )
        self.assertFalse(result["plan"]["providerConnected"])

    def test_missing_provider_ignores_caller_shell_argument_and_creates_no_approval(self) -> None:
        gateway = self.gateway
        project = self._unity_project()
        approval_count = len(gateway.approval_transactions.list_approvals())

        with patch.object(
            composition.PROVIDER_CONFIGURATION,
            "current_api_config",
            return_value=ProviderApiConfig(
                provider="",
                api_key="",
                base_url="",
                model="",
            ),
        ):
            result = gateway.turns.run_turn(
                {
                    "message": "write the supplied command",
                    "shell_command": "Set-Content Assets/must-not-run.txt blocked",
                    "projectRoot": str(project),
                    "cwd": str(project),
                    "workspaceRoot": str(project),
                    "session_id": "missing-provider-shell-session",
                }
            )

        self.assertEqual(result["plan"]["plannerFailure"]["code"], "provider_not_configured")
        self.assertNotIn("shell", result)
        self.assertNotIn("approvalId", result)
        self.assertEqual(
            len(gateway.approval_transactions.list_approvals()),
            approval_count,
        )
        self.assertFalse((project / "Assets" / "must-not-run.txt").exists())

    def test_execution_preflight_revalidates_schema_and_calls_no_handler(self) -> None:
        gateway = self.gateway
        plans = iter(
            [
                {
                    "planner": "llm",
                    "summary": "Inspect materials with invalid arguments.",
                    "skillNeeded": True,
                    "skillTool": "vrcforge_scan_materials",
                    "skillParams": {"avatarPath": ["not", "a", "string"]},
                    "continueLoop": True,
                    "nextStep": "call_skill",
                },
                {
                    "planner": "llm",
                    "summary": "Repeat the same invalid arguments.",
                    "skillNeeded": True,
                    "skillTool": "vrcforge_scan_materials",
                    "skillParams": {"avatarPath": ["still", "not", "a string"]},
                    "continueLoop": True,
                    "nextStep": "call_skill",
                },
                {
                    "planner": "llm",
                    "reply": "The material scan was not executed because the avatar path must be text.",
                    "nextStep": "done",
                },
            ]
        )

        with patch.object(
            gateway.turns.runtime_planner,
            "plan_agent_turn",
            side_effect=lambda *_args, **_kwargs: next(plans),
        ), patch.object(
            type(gateway.runtime_skills),
            "execute",
            autospec=True,
        ) as execute_skill:
            result = gateway.turns.run_turn(
                {
                    "message": "inspect materials",
                    "session_id": "schema-preflight-session",
                    "client_turn_id": "schema-preflight-turn",
                }
            )

        execute_skill.assert_not_called()
        self.assertEqual(result["plan"]["nextStep"], "done")
        self.assertIsNot(result["plan"].get("completionSatisfied"), True)
        self.assertEqual(len(result["steps"]), 2)
        for step in result["steps"]:
            self.assertEqual(step["kind"], "planner_validation")
            self.assertEqual(step["tool"], "vrcforge_scan_materials")

    def test_write_misreported_as_skill_gets_one_action_kind_correction(self) -> None:
        gateway = self.gateway
        gateway.runtime_sessions.load_internal_tool_block("wrong-kind-correction-session", "avatar_structure/hierarchy_components")
        project = self._unity_project()
        model_tool_name = next(
            tool.name
            for tool in composition.create_runtime_planner_catalog().read(
                "execution", project_context_active=True
            ).routable_tools
            if tool.runtime_name == "vrcforge_create_gameobject"
        )
        provider_results = iter(
            [
                LlmPlanResponse(
                    text=json.dumps({
                        "action": "skill", "skill_tool": model_tool_name,
                        "skill_params": {"name": "Probe"},
                    }),
                    usage={},
                    reasoning={},
                ),
                LlmPlanResponse(
                    text=json.dumps({
                        "action": "write",
                        "write_tool": model_tool_name,
                        "write_params": {
                            "name": "Probe", "projectPath": str(project),
                        },
                    }),
                    usage={},
                    reasoning={},
                ),
            ]
        )
        approval_count = len(gateway.approval_transactions.list_approvals())

        with patch(
            "vrchat_blendshape_agent.request_llm_plan_with_metadata",
            side_effect=lambda *_args, **_kwargs: next(provider_results),
        ) as request_model:
            result = gateway.turns.run_turn(
                {
                    "message": "Apply the requested project change.",
                    "provider": "openai",
                    "model": "fixture",
                    "projectPath": str(project),
                    "projectRoot": str(project),
                    "session_id": "wrong-kind-correction-session",
                    "client_turn_id": "wrong-kind-correction-turn",
                }
            )

        self.assertEqual(request_model.call_count, 2)
        self.assertEqual(result["plan"]["nextStep"], "needs_user_action")
        self.assertEqual(result["write"]["status"], "awaiting_approval")
        self.assertEqual(result["write"]["tool"], "vrcforge_create_gameobject")
        self.assertEqual(
            len(gateway.approval_transactions.list_approvals()),
            approval_count + 1,
        )
        self.assertEqual(
            [(step["kind"], step["status"]) for step in result["steps"]],
            [
                ("planner_validation", "failed"),
                ("write", "awaiting_approval"),
            ],
        )

    def test_schema_failure_requires_a_real_valid_action_before_exact_completion(self) -> None:
        gateway = self.gateway
        gateway.runtime_sessions.load_internal_tool_block("schema-valid-correction-session", "appearance/materials_shaders")
        project = self._unity_project()
        valid_arguments = {"avatarPath": "Avatar", "projectPath": str(project)}
        completed_action_id = canonical_action_id(
            "skill",
            "vrcforge_scan_materials",
            valid_arguments,
        )
        prompts: list[str] = []
        responses = iter(
            [
                LlmPlanResponse(
                    text=json.dumps(
                        {
                            "action": "skill",
                            "skill_tool": "unity_scan_materials",
                            "skill_params": {"avatarPath": 42},
                        }
                    ),
                    usage={},
                    reasoning={},
                ),
                LlmPlanResponse(
                    text=json.dumps(
                        {
                            "action": "skill",
                            "skill_tool": "unity_scan_materials",
                            "skill_params": valid_arguments,
                        }
                    ),
                    usage={},
                    reasoning={},
                ),
                LlmPlanResponse(
                    text=json.dumps(
                        {
                            "action": "reply",
                            "reply": "The valid scan completed.",
                            "completion_claim": {
                                "satisfied": True,
                                "evidence_action_ids": [completed_action_id],
                            },
                        }
                    ),
                    usage={},
                    reasoning={},
                ),
            ]
        )
        executed: list[dict[str, object]] = []

        def fake_llm(*args, **_kwargs):
            prompts.append(str(args[1]))
            return next(responses)

        def execute_skill(_owner, tool, params, agent_name=None, owner_id="", *, read_scope=None, restored_absent_paths=frozenset()):
            self.assertEqual(tool, "vrcforge_scan_materials")
            executed.append(dict(params))
            return {
                "ok": True,
                "tool": tool,
                "status": "executed",
                "result": {"ok": True, "materials": []},
                "outcome": {
                    "status": "ok",
                    "summary": "materials scanned",
                    "verification": {"state": "not_required", "checks": []},
                },
            }

        with patch(
            "vrchat_blendshape_agent.request_llm_plan_with_metadata",
            side_effect=fake_llm,
        ), patch.object(
            type(gateway.runtime_skills),
            "execute",
            autospec=True,
            side_effect=execute_skill,
        ):
            result = gateway.turns.run_turn(
                {
                    "message": "inspect the selected avatar materials",
                    "provider": "openai",
                    "model": "fixture",
                    "projectPath": str(project),
                    "projectRoot": str(project),
                    "session_id": "schema-valid-correction-session",
                    "client_turn_id": "schema-valid-correction-turn",
                }
            )

        self.assertEqual(executed, [valid_arguments])
        self.assertEqual(len(prompts), 3)
        self.assertIn("planner_invalid_response", prompts[1])
        scan_step = next(step for step in result["steps"] if step["tool"] == "vrcforge_scan_materials")
        self.assertIn("scanSummary=", prompts[2])
        self.assertIn(scan_step["resultRead"]["resultRef"], prompts[2])
        from agent_tool_result_reader import bind_tool_result_context, read_tool_result
        from backend.context.observations import sanitize_planner_observation_text
        with bind_tool_result_context(result["sessionId"], result["turnId"], str(project), result["steps"]):
            page = read_tool_result({"resultRef": scan_step["resultRead"]["resultRef"],
                                     "jsonPointer": "/materials"}, sanitize=sanitize_planner_observation_text)
        self.assertEqual(page["items"], [])
        self.assertFalse(page["hasMore"])
        self.assertEqual(result["plan"]["nextStep"], "done")
        self.assertEqual(
            [action["actionId"] for action in result["plan"]["task"]["actions"] if action["tool"] == "vrcforge_scan_materials" and action["status"] == "completed"],
            [completed_action_id],
        )

    def test_repeated_schema_failure_stops_at_shared_limit_even_when_invalid_values_change(self) -> None:
        from agent_general_no_progress import LOOP_STOP_THRESHOLD

        gateway = self.gateway
        project = self._unity_project()
        planner_calls = 0

        def invalid_llm(*_args, **_kwargs):
            nonlocal planner_calls
            planner_calls += 1
            return LlmPlanResponse(
                text=json.dumps(
                    {
                        "action": "skill",
                        "skill_tool": "unity_scan_materials",
                        "skill_params": {"avatarPath": planner_calls},
                    }
                ),
                usage={},
                reasoning={},
            )

        with patch(
            "vrchat_blendshape_agent.request_llm_plan_with_metadata",
            side_effect=invalid_llm,
        ), patch.object(
            type(gateway.runtime_skills),
            "execute",
            autospec=True,
        ) as execute_skill:
            result = gateway.turns.run_turn(
                {
                    "message": "inspect materials with bounded schema correction",
                    "provider": "openai",
                    "model": "fixture",
                    "projectPath": str(project),
                    "projectRoot": str(project),
                    "session_id": "schema-bounded-session",
                    "client_turn_id": "schema-bounded-turn",
                }
            )

        execute_skill.assert_not_called()
        self.assertEqual(planner_calls, LOOP_STOP_THRESHOLD)
        self.assertEqual(result["plan"]["nextStep"], "loop_suppressed")
        self.assertEqual(result["plan"]["businessStatus"]["code"], "tool_loop_repeated")
        self.assertEqual(len(result["steps"]), LOOP_STOP_THRESHOLD)

    def test_schema_correction_streak_resets_after_matching_success(self) -> None:
        gateway = self.gateway
        gateway.runtime_sessions.load_internal_tool_block("schema-reset-session", "appearance/materials_shaders")
        project = self._unity_project()
        valid_a = {"avatarPath": "Avatar", "projectPath": str(project)}
        valid_b = {"avatarPath": "AvatarB", "projectPath": str(project)}
        action_a = canonical_action_id("skill", "vrcforge_scan_materials", valid_a)
        action_b = canonical_action_id("skill", "vrcforge_scan_materials", valid_b)
        responses = iter([
            {"action": "skill", "skill_tool": "unity_scan_materials", "skill_params": {"avatarPath": 42}},
            {"action": "skill", "skill_tool": "unity_scan_materials", "skill_params": valid_a},
            {"action": "skill", "skill_tool": "unity_scan_materials", "skill_params": {"avatarPath": 43}},
            {"action": "skill", "skill_tool": "unity_scan_materials", "skill_params": valid_b},
            {"action": "reply", "reply": "Both scans completed.", "completion_claim": {"satisfied": True, "evidence_action_ids": [action_a, action_b]}},
        ])

        prompts = []

        def fake_llm(*args, **_kwargs):
            prompts.append(str(args[1]))
            return LlmPlanResponse(text=json.dumps(next(responses)), usage={}, reasoning={})

        def execute_skill(_owner, tool, params, agent_name=None, owner_id="", *, read_scope=None, restored_absent_paths=frozenset()):
            return {"ok": True, "tool": tool, "status": "executed", "result": {}, "outcome": {"status": "ok", "summary": tool + " completed", "verification": {"state": "not_required", "checks": []}}}

        with patch("vrchat_blendshape_agent.request_llm_plan_with_metadata", side_effect=fake_llm), patch.object(
            type(gateway.runtime_skills), "execute", autospec=True, side_effect=execute_skill
        ):
            result = gateway.turns.run_turn({"message": "scan avatar", "provider": "openai", "model": "fixture", "projectPath": str(project), "projectRoot": str(project), "session_id": "schema-reset-session", "client_turn_id": "schema-reset-turn"})

        self.assertEqual(result["plan"]["nextStep"], "done", result)
        self.assertEqual(len(result["task"]["actions"]), 2)
        self.assertIn("argumentValidationIssues=", prompts[1])
        self.assertIn("argumentValidationIssues=", prompts[3])
        self.assertIn("avatarPath", prompts[3])

    def test_unrelated_diagnostic_success_does_not_clear_the_original_failure(self) -> None:
        gateway = self.gateway
        bad_arguments = {"avatarPath": "MissingAvatar"}
        failed_action_id = canonical_action_id(
            "skill", "vrcforge_scan_materials", bad_arguments
        )
        health_action_id = canonical_action_id("skill", "vrcforge_health", {})
        plans = iter(
            [
                {
                    "planner": "llm",
                    "summary": "Scan materials.",
                    "skillNeeded": True,
                    "skillTool": "vrcforge_scan_materials",
                    "skillParams": bad_arguments,
                    "completionRequirement": {"kind": "skill", "tool": "vrcforge_scan_materials", "arguments": bad_arguments},
                    "continueLoop": True,
                    "nextStep": "call_skill",
                },
                {
                    "planner": "llm",
                    "summary": "Inspect health without claiming it fixed the scan.",
                    "skillNeeded": True,
                    "skillTool": "vrcforge_health",
                    "skillParams": {},
                    "correctionForActionId": failed_action_id,
                    "continueLoop": True,
                    "nextStep": "call_skill",
                },
                {
                    "planner": "llm",
                    "summary": "Health is good.",
                    "reply": "Done.",
                    "continueLoop": False,
                    "nextStep": "done",
                    "completionClaim": {
                        "satisfied": True,
                        "evidenceActionIds": [health_action_id],
                    },
                },
            ]
        )

        def execute_skill(_owner, tool, _params, agent_name=None, owner_id="", *, read_scope=None, restored_absent_paths=frozenset()):
            if tool == "vrcforge_scan_materials":
                return {
                    "ok": False,
                    "tool": tool,
                    "status": "failed",
                    "result": {"ok": False, "error": "avatar missing"},
                    "outcome": {
                        "status": "failed",
                        "summary": "avatar missing",
                        "verification": {"state": "not_required", "checks": []},
                    },
                }
            self.assertEqual(tool, "vrcforge_health")
            return {
                "ok": True,
                "tool": tool,
                "status": "executed",
                "result": {"ok": True},
                "outcome": {
                    "status": "ok",
                    "summary": "runtime healthy",
                    "verification": {"state": "not_required", "checks": []},
                },
            }

        with patch.object(
            gateway.turns.runtime_planner,
            "plan_agent_turn",
            side_effect=lambda *_args, **_kwargs: next(plans),
        ), patch.object(
            type(gateway.runtime_skills),
            "execute",
            autospec=True,
            side_effect=execute_skill,
        ):
            result = gateway.turns.run_turn(
                {
                    "message": "scan materials and diagnose any failure",
                    "session_id": "cross-tool-correction-session",
                }
            )

        self.assertEqual(result["plan"]["nextStep"], "tool_failed", result)
        actions = result["task"]["actions"]
        self.assertEqual(actions[0]["actionId"], failed_action_id)
        self.assertEqual(actions[0]["status"], "failed")
        self.assertEqual(actions[1]["actionId"], health_action_id)
        self.assertEqual(actions[1]["status"], "completed")
        self.assertEqual(
            result["task"]["requirements"][0]["actionId"],
            failed_action_id,
        )

    def test_session_checkpoint_switch_covers_corrected_write_transaction(self) -> None:
        gateway = self.gateway
        project = self._unity_project()
        quote = "Do not create a checkpoint."
        original = {
            "projectPath": str(project),
            "gameObjectPath": "SampleAvatar_Default/SampleAvatar_cloth_bra",
            "active": True,
        }
        corrected = dict(original)
        failed_action_id = canonical_action_id("write", "vrcforge_set_gameobject_active", original)
        plans = iter([
            {
                "planner": "llm", "summary": "Set the bra active.", "writeNeeded": True,
                "writeTool": "vrcforge_set_gameobject_active", "writeParams": original,
                "checkpointChoice": {"mode": "skip", "quote": quote},
                "continueLoop": True, "nextStep": "call_tool",
            },
            {
                "planner": "llm", "summary": "Retry with the refreshed target reference.", "writeNeeded": True,
                "writeTool": "vrcforge_set_gameobject_active", "writeParams": corrected,
                "checkpointChoice": {"mode": "skip", "quote": quote},
                "correctionForActionId": failed_action_id,
                "continueLoop": False, "nextStep": "call_tool",
            },
        ])
        transaction_calls = []
        checkpoint_calls = []

        def fail_first_write(*_args, **_kwargs):
            transaction_calls.append(1)
            raise tool_contracts.AgentGatewayError("fixture write failure")

        source = {
            "source": "app_user_message", "message": quote,
            "sessionId": "checkpoint-correction-session",
            "turnId": "checkpoint-correction-turn",
            "clientTurnId": "checkpoint-correction-client-turn",
            "projectRoot": str(project),
        }
        with patch.object(gateway.turns.runtime_planner, "plan_agent_turn", side_effect=lambda *_a, **_k: next(plans)), \
             patch.object(type(gateway.approval_transactions), "create_apply_request", side_effect=lambda _self, *_a, **_k: fail_first_write(*_a, **_k)), \
             patch.object(type(gateway.approval_transactions), "_create_pre_write_checkpoint", side_effect=lambda *_a, **_k: checkpoint_calls.append(1)):
            result = gateway.turns.run_turn({
                "message": quote,
                "projectPath": str(project), "projectRoot": str(project),
                "session_id": "checkpoint-correction-session",
                "client_turn_id": "checkpoint-correction-client-turn",
                "_humanUserMessageSource": source,
            })

        # The session switch covers the corrected request too. Its transaction
        # still runs and reports the actual failure; checkpoint policy does not
        # substitute for normal write validation or claim success.
        self.assertEqual(len(transaction_calls), 2, result.get("task", {}).get("actions"))
        self.assertEqual(checkpoint_calls, [])
        corrected_action = result["task"]["actions"][-1]
        self.assertEqual(corrected_action["status"], "unknown")
        self.assertIn("fixture write failure", corrected_action["outcome"]["summary"])
        self.assertEqual(gateway.runtime_sessions.checkpoint_choice("checkpoint-correction-session")["mode"], "skip")

    def test_same_write_runs_again_after_its_preparation_failed(self) -> None:
        gateway = self.gateway
        project = self._unity_project()
        arguments = {"projectPath": str(project), "gameObjectPath": "Avatar/Hat", "active": True}
        write = {
            "planner": "llm", "summary": "Set the hat active.", "writeNeeded": True,
            "writeTool": "vrcforge_set_gameobject_active", "writeParams": arguments,
            "continueLoop": True, "nextStep": "call_tool",
        }
        plans = iter([write, write, {"planner": "llm", "reply": "The hat is on.", "nextStep": "done"}])
        prepared, written = [], []

        def prepare(params, preview):
            prepared.append(1)
            if len(prepared) == 1:
                raise tool_contracts.AgentGatewayError("Unity connection lost")
            return params, preview

        def set_active(_params):
            written.append(1)
            return {"ok": True, "committed": True, "readbackVerified": True, "readback": {"active": True}}

        config = gateway.external_config.ensure_config()
        config.enabled, config.execution_mode = True, "roslyn_full_auto"
        gateway.external_config.save_config(config)
        with patch.dict(gateway._write_handlers), \
             patch.object(gateway.turns.runtime_planner, "plan_agent_turn", side_effect=lambda *_a, **_k: next(plans)):
            gateway.approval_transactions.register_write_handler(
                "vrcforge_set_gameobject_active", "Set active.", "medium", set_active,
                request_preparer=prepare, pre_write_checkpoint_required=False,
            )
            result = gateway.turns.run_turn({
                "message": "Turn the hat on.", "projectPath": str(project), "projectRoot": str(project),
                "session_id": "prepare-retry-session", "client_turn_id": "prepare-retry-turn",
            })
        self.assertEqual((len(prepared), len(written)), (2, 1), result)
        self.assertEqual([step["status"] for step in result["steps"]], ["not_executed", "done"])

    def _app_user_message(self, payload):
        client = TestClient(composition.app)
        self.addCleanup(client.close)
        response = client.post("/api/app/agent/message", json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_outside_project_read_feeds_denial_back_and_allows_an_authorized_read(self) -> None:
        project = self._unity_project()
        inside = project / "allowed.txt"
        inside.write_text("authorized alternative", encoding="utf-8")
        outside = Path(self.temp_dir.name) / "outside.txt"
        outside.write_text("not in project", encoding="utf-8")
        variants = [
            ("vrcforge_read_text_file", {"path": str(outside)}),
            ("vrcforge_search_text", {"path": str(outside), "query": "project"}),
            ("vrcforge_list_directory", {"path": str(outside.parent)}),
            ("vrcforge_find_files", {"path": str(outside.parent), "pattern": "*.txt"}),
        ]
        for index, (tool, arguments) in enumerate(variants):
            with self.subTest(tool=tool):
                first = {"planner": "llm", "skillNeeded": True, "skillTool": tool,
                         "skillParams": arguments, "continueLoop": True, "nextStep": "call_skill"}
                alternate = {"planner": "llm", "skillNeeded": True, "skillTool": "vrcforge_read_text_file",
                             "skillParams": {"path": str(inside)}, "continueLoop": True, "nextStep": "call_skill"}
                final = {"planner": "llm", "reply": "I read the authorized alternative.", "nextStep": "done"}
                with patch.object(self.gateway.turns.runtime_planner, "plan_agent_turn", side_effect=[first, alternate, final]) as planner:
                    result = self.gateway.turns.run_turn({
                        "message": "Read the external file discovered by the model", "projectRoot": str(project),
                        "session_id": f"outside-scope-{index}",
                    })
                self.assertEqual(planner.call_count, 3, result)
                self.assertEqual(len(result["steps"]), 2, result)
                self.assertEqual(result["steps"][0]["outcome"]["error"]["code"], "authorization_scope_denied")
                self.assertIn("Current read scope", result["steps"][0]["outcome"]["why"])
                self.assertEqual(result["steps"][1]["outcome"]["status"], "ok")
                self.assertIn("authorized alternative", str(result["steps"][1]))
                self.assertNotIn("not in project", str(result))
        # A new Quick Chat turn with an explicit path grants its own read scope;
        # the denied project turn must not poison that independently bound turn.
        with patch.object(self.gateway.turns.runtime_planner, "plan_agent_turn", side_effect=[
            {"planner": "llm", "skillNeeded": True, "skillTool": "vrcforge_read_text_file",
             "skillParams": {"path": str(outside)}, "continueLoop": False, "nextStep": "call_skill"},
        ]):
            quick_chat = self._app_user_message({"message": f"Read {outside}", "session_id": "quick-chat-explicit-path"})
        self.assertEqual(quick_chat["steps"][0]["status"], "executed")
        persisted_quick = self.gateway.runtime_runs.read_chat_turn(
            quick_chat["sessionId"], quick_chat.get("clientTurnId") or "", quick_chat["turnId"],
        )
        self.assertEqual(persisted_quick["steps"][0]["outcome"]["status"], "ok")
        self.assertNotIn("scopeDenied", persisted_quick["plan"])

    def test_unity_session_can_read_explicit_external_file_without_sibling_scope(self) -> None:
        self._assert_explicit_external_file_scope(False)

    def test_general_source_workspace_is_not_rebound_to_unity_project(self) -> None:
        self._assert_explicit_external_file_scope(True)

    def test_full_permission_reads_absolute_host_path_for_current_turn(self) -> None:
        project = self._unity_project()
        outside = Path(self.temp_dir.name) / "full-access-host.txt"
        outside.write_text("full permission evidence", encoding="utf-8")
        config = self.gateway.external_config.ensure_config()
        config.execution_mode = "roslyn_full_auto"
        self.gateway.external_config.save_config(config)
        plan = {
            "planner": "llm",
            "skillNeeded": True,
            "skillTool": "vrcforge_read_text_file",
            "skillParams": {"path": str(outside)},
            "continueLoop": False,
            "nextStep": "call_skill",
        }
        with patch.object(self.gateway.turns.runtime_planner, "plan_agent_turn", return_value=plan):
            result = self.gateway.turns.run_turn({
                "message": "Read the host file",
                "projectRoot": str(project),
                "session_id": "full-access-host-read",
            })
        self.assertEqual(result["steps"][0]["outcome"]["status"], "ok", result)
        self.assertIn("full permission evidence", str(result["steps"][0]))

    def test_full_permission_scope_does_not_survive_mode_switch(self) -> None:
        project = self._unity_project()
        outside = Path(self.temp_dir.name) / "mode-switch-host.txt"
        outside.write_text("mode switch evidence", encoding="utf-8")
        plan = {
            "planner": "llm",
            "skillNeeded": True,
            "skillTool": "vrcforge_read_text_file",
            "skillParams": {"path": str(outside)},
            "continueLoop": False,
            "nextStep": "call_skill",
        }
        config = self.gateway.external_config.ensure_config()
        config.execution_mode = "roslyn_full_auto"
        self.gateway.external_config.save_config(config)
        with patch.object(self.gateway.turns.runtime_planner, "plan_agent_turn", return_value=plan):
            allowed = self.gateway.turns.run_turn({
                "message": "Read the host file",
                "projectRoot": str(project),
                "session_id": "full-access-mode-switch",
            })
        self.assertEqual(allowed["steps"][0]["outcome"]["status"], "ok", allowed)
        config = self.gateway.external_config.ensure_config()
        config.execution_mode = "approval"
        self.gateway.external_config.save_config(config)
        with patch.object(self.gateway.turns.runtime_planner, "plan_agent_turn", return_value=plan):
            denied = self.gateway.turns.run_turn({
                "message": "Read the host file again",
                "projectRoot": str(project),
                "session_id": "approval-mode-host-read",
            })
        self.assertEqual(
            denied["steps"][0]["outcome"]["error"]["code"],
            "authorization_scope_denied",
            denied,
        )

    def _assert_explicit_external_file_scope(self, use_source_workspace: bool) -> None:
        project = self._unity_project()
        outside = Path(self.temp_dir.name) / "outside.txt"
        sibling = outside.with_name("private.txt")
        outside.write_text("user requested external text", encoding="utf-8")
        sibling.write_text("must remain private", encoding="utf-8")
        plans = [
            {"planner": "llm", "skillNeeded": True, "skillTool": "vrcforge_read_text_file",
             "skillParams": ({"path": path.name, "projectPath": str(path.parent)}
                             if use_source_workspace else {"path": str(path)}),
             "continueLoop": True, "nextStep": "call_skill"}
            for path in (outside, sibling)
        ]
        final = {"planner": "llm", "reply": "The sibling file was outside the scope.", "nextStep": "done"}
        with patch.object(self.gateway.turns.runtime_planner, "plan_agent_turn", side_effect=[*plans, final]) as planner:
            result = self._app_user_message({
                "message": f"Read {outside}", "projectRoot": str(project),
                "session_id": "unity-explicit-external-file",
            })
        self.assertEqual(planner.call_count, 3, result)
        self.assertEqual(result["steps"][0]["status"], "executed", result)
        persisted = self.gateway.runtime_runs.read_chat_turn(
            result["sessionId"], result.get("clientTurnId") or "", result["turnId"],
        )
        self.assertEqual(persisted["steps"][0]["outcome"]["status"], "ok", persisted)
        self.assertIn("user requested external text", str(persisted["steps"][0]))
        self.assertEqual(persisted["steps"][1]["outcome"]["error"]["code"], "authorization_scope_denied")
        self.assertNotIn("must remain private", str(result))
        self.assertNotIn("must remain private", str(persisted))

    def test_shell_scope_denials_allow_the_planner_to_switch_to_a_scoped_read(self) -> None:
        other = self._unity_project("OtherUnityProject")
        project = self._unity_project()
        allowed = project / "scope.txt"
        allowed.write_text("authorized evidence", encoding="utf-8")
        plans = [
            {"planner": "llm", "action": "shell", "shellNeeded": True,
             "shellCommand": command, "shellParams": {"cwd": str(other)},
             "continueLoop": True, "nextStep": "call_shell"}
            for command in ("Get-Content one.txt", "Get-Content two.txt", "Get-Content three.txt")
        ] + [
            {"planner": "llm", "skillNeeded": True, "skillTool": "vrcforge_read_text_file",
             "skillParams": {"path": str(allowed)}, "continueLoop": True, "nextStep": "call_skill"},
            {"planner": "llm", "reply": "The scoped read worked.", "nextStep": "done"},
        ]
        with patch.object(self.gateway.turns.runtime_planner, "plan_agent_turn", side_effect=plans) as planner:
            result = self.gateway.turns.run_turn({
                "message": "Inspect runtime logs", "projectRoot": str(project),
                "session_id": "repeated-shell-scope",
            })
        self.assertEqual(planner.call_count, 5, result)
        self.assertEqual(len(result["steps"]), 4)
        self.assertEqual([step["outcome"]["error"]["code"] for step in result["steps"][:3]],
                         ["unity_project_shell_scope"] * 3)
        self.assertIn("authorized evidence", str(result["steps"][-1]))

    def test_shell_scope_correction_can_succeed_and_reset_denial_count(self) -> None:
        project = self._unity_project()
        host = Path(self.temp_dir.name)
        plans = [
            {"planner": "llm", "action": "shell", "shellNeeded": True,
             "shellCommand": "echo fixture", "shellParams": {"cwd": str(cwd)},
             "continueLoop": True, "nextStep": "call_shell"}
            for cwd in (project, host, project)
        ] + [{"planner": "llm", "reply": "A later request was denied.",
              "continueLoop": False, "nextStep": "done"}]
        denied = {"ok": False, "status": "rejected", "error": "scope denied",
                  "toolRoutingStarted": False, "mutationStarted": False, "committed": False,
                  "errorDetails": {"error": {"type": "permission",
                      "code": "unity_project_shell_scope", "retryable": False}}}
        succeeded = {"ok": True, "status": "completed", "exitCode": 0,
                     "stdout": "fixture", "stderr": ""}
        with patch.object(self.gateway.turns.runtime_planner, "plan_agent_turn", side_effect=plans) as planner, patch.object(
            self.gateway.shell, "execute", side_effect=[denied, succeeded, denied],
        ) as shell:
            result = self.gateway.turns.run_turn({
                "message": "Inspect runtime logs", "projectRoot": str(project),
                "session_id": "shell-scope-correction-success",
            })
        self.assertEqual(planner.call_count, 4, result)
        self.assertEqual(shell.call_count, 3)
        self.assertEqual(result["steps"][1]["outcome"]["status"], "ok", result)
        self.assertEqual([step["tool"] for step in result["steps"]], ["shell", "shell", "shell"])
        self.assertNotIn("scopeDenied", result["plan"])

    def test_shell_command_correction_keeps_one_identity_across_cwd_change(self) -> None:
        project = self._unity_project()
        host = Path(self.temp_dir.name)
        command = "Get-Content Assets/cwd-correction.txt"
        target = project / "Assets" / "cwd-correction.txt"
        target.write_text("fixture", encoding="utf-8")
        first_action_id = canonical_action_id(
            "shell", "shell", {"command": command, "cwd": str(host), "yieldMs": 10_000, "timeout": 1800}
        )
        plans = [
            {"planner": "llm", "action": "shell", "shellNeeded": True,
             "shellCommand": command, "shellParams": {"cwd": str(host)},
             "continueLoop": True, "nextStep": "call_shell"},
            {"planner": "llm", "action": "shell", "shellNeeded": True,
             "shellCommand": command, "shellParams": {"cwd": str(project)},
             "correctionForActionId": first_action_id,
             "continueLoop": True, "nextStep": "call_shell"},
            {"planner": "llm", "reply": "The corrected read succeeded.",
             "continueLoop": False, "nextStep": "done"},
        ]
        failed = {"ok": False, "status": "failed", "exitCode": 1, "stdout": "", "stderr": "missing path",
                  "processTreeIdle": True, "toolRoutingStarted": True, "mutationStarted": False,
                  "committed": False, "commitState": "not_started", "safeToRetry": True}
        succeeded = {"ok": True, "status": "completed", "exitCode": 0, "stdout": "fixture", "stderr": "",
                     "processTreeIdle": True}
        with patch.object(self.gateway.turns.runtime_planner, "plan_agent_turn", side_effect=plans) as planner, patch.object(
            self.gateway.shell, "execute", side_effect=[failed, succeeded],
        ) as shell:
            result = self.gateway.turns.run_turn({
                "message": "Read Assets/cwd-correction.txt", "projectRoot": str(project),
                "session_id": "shell-cwd-correction-identity",
            })

        self.assertEqual(planner.call_count, 3, result)
        self.assertEqual(shell.call_count, 2)
        self.assertEqual([step["tool"] for step in result["steps"][:2]], ["shell", "shell"])
        self.assertEqual(result["steps"][0]["actionId"], first_action_id)
        self.assertEqual(result["steps"][1]["correctionForActionId"], first_action_id)
        self.assertEqual(result["task"]["actions"][0]["status"], "superseded")

    def test_general_shell_defaults_match_with_unity_selected(self) -> None:
        project = self._unity_project()
        host = Path(self.temp_dir.name)
        calls = []
        plan = {"planner": "llm", "action": "shell", "shellNeeded": True,
                "shellCommand": "echo fixture", "shellParams": {"cwd": str(host)},
                "continueLoop": False, "nextStep": "call_shell"}
        for index, selected in enumerate(("", str(project))):
            with patch.object(self.gateway.turns.runtime_planner, "plan_agent_turn", side_effect=[copy.deepcopy(plan) for _ in range(4)]), patch.object(
                self.gateway.shell, "execute", return_value={"ok": True, "status": "completed", "exitCode": 0},
            ) as shell:
                self.gateway.turns.run_turn({"message": "Run echo fixture", "projectRoot": selected,
                                              "session_id": f"shell-parity-{index}"})
                calls.append(shell.call_args.args[0])
        for key, expected in (("yieldMs", 10000), ("timeout", 1800)):
            self.assertEqual(calls[0].get(key), expected)
            self.assertEqual(calls[1].get(key), expected)

    def test_general_external_write_approval_and_readback_match_with_unity_selected(self) -> None:
        project = self._unity_project()
        for index, selected in enumerate(("", str(project))):
            with self.subTest(projectRoot=selected):
                target = Path(self.temp_dir.name) / f"external-parity-{index}.txt"
                plan = {"planner": "llm", "writeNeeded": True, "writeTool": "vrcforge_write_file",
                        "writeParams": {"path": str(target), "content": "approved external text"},
                        "continueLoop": False, "nextStep": "call_write"}
                with patch.object(self.gateway.turns.runtime_planner, "plan_agent_turn", side_effect=[dict(plan) for _ in range(4)]):
                    result = self.gateway.turns.run_turn({"message": f"Write {target}", "projectRoot": selected,
                                                          "session_id": f"write-parity-{index}"})
                self.assertFalse(target.exists(), result)
                approval_id = result.get("approvalId") or result.get("approval_id")
                self.assertTrue(approval_id, result)
                self.gateway.approval_transactions.approve(approval_id)
                applied = self.gateway.approval_transactions.apply_approved({"approval_id": approval_id})
                self.assertEqual(target.read_text(encoding="utf-8"), "approved external text", applied)
                read_plan = {"planner": "llm", "skillNeeded": True, "skillTool": "vrcforge_read_text_file",
                             "skillParams": {"path": str(target)}, "continueLoop": False, "nextStep": "call_skill"}
                with patch.object(self.gateway.turns.runtime_planner, "plan_agent_turn", return_value=read_plan):
                    readback = self._app_user_message({"message": f"Read {target}", "projectRoot": selected,
                                                            "session_id": f"read-parity-{index}"})
                self.assertEqual(readback["steps"][0]["status"], "executed", readback)
                persisted_readback = self.gateway.runtime_runs.read_chat_turn(
                    readback["sessionId"], readback.get("clientTurnId") or "", readback["turnId"],
                )
                self.assertEqual(persisted_readback["steps"][0]["outcome"]["status"], "ok", persisted_readback)
                self.assertIn("approved external text", str(persisted_readback["steps"][0]))

    def test_general_external_write_does_not_require_unity_checkpoint(self) -> None:
        """Host-file writes remain usable in a fresh profile with no Unity scope."""
        workspace_guard.UNITY_PROJECT_PATH_GUARD.replace_roots(())
        target = Path(self.temp_dir.name) / "general-no-unity.txt"
        plan = {
            "planner": "llm",
            "writeNeeded": True,
            "writeTool": "vrcforge_write_file",
            "writeParams": {"path": str(target), "content": "host file text"},
            "continueLoop": False,
            "nextStep": "call_write",
        }
        with patch.object(self.gateway.turns.runtime_planner, "plan_agent_turn", return_value=dict(plan)):
            result = self.gateway.turns.run_turn(
                {"message": f"Write {target}", "projectRoot": "", "session_id": "write-no-unity"}
            )
        approval_id = result.get("approvalId") or result.get("approval_id")
        self.assertTrue(approval_id, result)
        self.assertFalse(target.exists(), "General writes must wait for approval")
        self.gateway.approval_transactions.approve(approval_id)
        applied = self.gateway.approval_transactions.apply_approved({"approval_id": approval_id})
        self.assertEqual(applied["status"], "done", applied)
        self.assertEqual(target.read_text(encoding="utf-8"), "host file text")

    def test_unity_context_defaults_shell_to_the_current_project(self) -> None:
        project = self._unity_project()
        plan = {"planner": "llm", "shellNeeded": True, "shellCommand": "echo fixture",
                "continueLoop": False, "nextStep": "call_shell"}
        with patch.object(self.gateway.turns.runtime_planner, "plan_agent_turn", return_value=plan), patch.object(
            self.gateway.shell, "execute", return_value={"ok": True, "status": "completed", "exitCode": 0},
        ) as shell:
            self.gateway.turns.run_turn({"message": "Run echo fixture", "projectRoot": str(project),
                                          "session_id": "host-shell-default-location"})
        params = shell.call_args.args[0]
        self.assertEqual(Path(params["cwd"]), project)
        self.assertEqual(shell.call_args.kwargs["bound_project_root"], str(project))

    def test_nonretryable_argument_error_can_still_be_corrected(self) -> None:
        project = self._unity_project()
        target = project / "readme.txt"
        target.write_text("authorized text", encoding="utf-8")
        plans = [
            {"planner": "llm", "skillNeeded": True, "skillTool": "vrcforge_read_text_file",
             "skillParams": {"path": str(project / "invalid.txt")}, "continueLoop": True, "nextStep": "call_skill"},
            {"planner": "llm", "skillNeeded": True, "skillTool": "vrcforge_read_text_file",
             "skillParams": {"path": str(target)}, "continueLoop": True, "nextStep": "call_skill"},
            {"planner": "llm", "reply": "Read succeeded.", "continueLoop": False, "nextStep": "done"},
        ]
        tool = self.gateway._tools["vrcforge_read_text_file"]
        original_handler = tool.handler
        def handler(params):
            if params.get("path") == str(project / "invalid.txt"):
                return {"ok": False, "status": "failed", "error": "choose the existing file path",
                        "errorCode": "invalid_arguments", "retryable": False}
            return original_handler(params)
        with patch.object(tool, "handler", side_effect=handler) as read, patch.object(
            self.gateway.turns.runtime_planner, "plan_agent_turn", side_effect=plans,
        ) as planner:
            result = self.gateway.turns.run_turn({
                "message": f"Read {target}", "projectRoot": str(project), "session_id": "correctable-argument",
            })
        self.assertEqual(read.call_count, 2, result.get("plan"))
        self.assertGreaterEqual(planner.call_count, 2)
        self.assertEqual(result["steps"][1]["outcome"]["status"], "ok")
        self.assertNotIn("scopeDenied", result["plan"])

    def test_shell_scope_rejection_reaches_next_planner_observation(self) -> None:
        gateway = self.gateway
        other = self._unity_project("OtherUnityProject")
        project = self._unity_project()
        planner_calls = 0
        observations: list[str] = []

        def plan_next(_message, _params, observe, _history=None, *, loop_state=None, **_kwargs):
            nonlocal planner_calls
            planner_calls += 1
            if planner_calls == 1:
                return {
                    "planner": "llm",
                    "action": "shell",
                    "summary": "List the external runtime logs.",
                    "shellNeeded": True,
                    "shellCommand": 'dir "C:/Users/example/AppData/Local/VRCForge/agentic-app/logs" /b',
                    "shellParams": {"cwd": str(other)},
                    "continueLoop": True,
                    "nextStep": "call_shell",
                }
            observations.append(
                context_observations.llm_loop_step_observation(context_assembly.complete_model_information, gateway.turns.runtime_planner.projection, loop_state[-1])
                if loop_state
                else str(observe)
            )
            return {
                "planner": "llm",
                "summary": "The ordinary Shell scope was rejected.",
                "reply": "I cannot inspect the external logs from the current Shell scope.",
                "continueLoop": False,
                "nextStep": "done",
            }

        with patch.object(gateway.turns.runtime_planner, "plan_agent_turn", side_effect=plan_next):
            result = gateway.turns.run_turn(
                {
                    "message": "Inspect the external runtime logs.",
                    "projectRoot": str(project),
                    "_projectContextActive": True,
                    "session_id": "shell-scope-observation-session",
                }
            )

        self.assertEqual(planner_calls, 2, result)
        self.assertTrue(observations)
        self.assertIn("errorCode=unity_project_shell_scope", observations[0])
        self.assertIn("unity_project_shell_scope", observations[0])
        self.assertIn("effective Shell cwd is inside a Unity project outside the current scope", observations[0])
        self.assertIn("For inspection, use the selected project's scoped tools", observations[0])
        self.assertIn("in a staging directory outside all Unity projects", observations[0])
        self.assertIn("vrcforge_plan_outfit_import", observations[0])

    def test_runtime_injected_task_seed_does_not_defeat_repeated_failure_suppression(self) -> None:
        from agent_general_no_progress import LOOP_STOP_THRESHOLD

        gateway = self.gateway
        plan = {
            "planner": "llm",
            "summary": "Delegate the same review.",
            "skillNeeded": True,
            "skillTool": "vrcforge_delegate_subagent",
            "skillParams": {
                "role": "project_index_review",
                "task": "inspect prefabs",
            },
            "continueLoop": True,
            "nextStep": "call_skill",
        }

        with patch.object(
            gateway.turns.runtime_planner,
            "plan_agent_turn",
            side_effect=lambda *_args, **_kwargs: dict(plan),
        ), patch.object(
            type(gateway.runtime_skills),
            "execute",
            autospec=True,
            return_value={
                "ok": False,
                "tool": "vrcforge_delegate_subagent",
                "status": "failed",
                "result": {"ok": False, "error": "delegate unavailable"},
                "outcome": {
                    "status": "failed",
                    "summary": "delegate unavailable",
                    "verification": {"state": "not_required", "checks": []},
                },
            },
        ):
            result = gateway.turns.run_turn(
                {
                    "message": "delegate the same review",
                    "session_id": "repeat-delegate-session",
                }
            )

        self.assertEqual(result["plan"]["nextStep"], "loop_suppressed", result)
        self.assertEqual(result["plan"]["reason"], "tool_loop_repeated")
        self.assertTrue(result["plan"]["why"])
        self.assertTrue(result["plan"]["next"])
        self.assertNotIn("toolCallLimitReached", result["plan"])
        self.assertNotIn(
            "subagent",
            [str(event.get("kind") or "") for event in result.get("timeline") or []],
            "Sub Agent lifecycle must come only from the durable task registry",
        )
        delegate_events = [
            event
            for event in result.get("timeline") or []
            if str((event.get("payload") or {}).get("tool") or "")
            == "vrcforge_delegate_subagent"
        ]
        self.assertEqual(
            [str(event.get("kind") or "") for event in delegate_events],
            ["tool_call", "tool_result"] * LOOP_STOP_THRESHOLD,
            "Delegation remains an ordinary tool call/result even though lifecycle events are registry-owned.",
        )

    def test_provider_needs_user_action_stops_without_implicit_retry(self) -> None:
        gateway = self.gateway
        bad_arguments = {"avatarPath": "MissingAvatar"}
        planner_calls = 0

        def plan(*_args, **_kwargs):
            nonlocal planner_calls
            planner_calls += 1
            return {
                "planner": "llm",
                "summary": "Scan the requested avatar.",
                "skillNeeded": True,
                "skillTool": "vrcforge_scan_materials",
                "skillParams": bad_arguments,
                "continueLoop": True,
                "nextStep": "call_skill",
            }

        def execute_skill(_owner, tool, params, agent_name=None, owner_id="", *, read_scope=None, restored_absent_paths=frozenset()):
            return {
                "ok": True,
                "tool": tool,
                "status": "needs_user_action",
                "result": {"status": "needs_user_action"},
                "outcome": {
                    "status": "needs_user_action",
                    "summary": "avatar path is ambiguous",
                    "verification": {"state": "not_required", "checks": []},
                },
            }

        with patch.object(gateway.turns.runtime_planner, "plan_agent_turn", side_effect=plan), patch.object(
            type(gateway.runtime_skills),
            "execute",
            autospec=True,
            side_effect=execute_skill,
        ):
            result = gateway.turns.run_turn(
                {
                    "message": "scan the selected avatar materials",
                    "session_id": "needs-action-correction-session",
                }
            )

        self.assertEqual(planner_calls, 1)
        self.assertEqual(result["plan"]["nextStep"], "needs_user_action", result)
        self.assertEqual(result["task"]["actions"][0]["status"], "needs_user_action")

    def test_runtime_injected_skill_context_does_not_change_action_identity(self) -> None:
        gateway = self.gateway
        expected_action_id = canonical_action_id("skill", "vrcforge_progress_list", {})
        plans = iter(
            [
                {
                    "planner": "llm",
                    "summary": "List progress.",
                    "skillNeeded": True,
                    "skillTool": "vrcforge_progress_list",
                    "skillParams": {},
                    "continueLoop": True,
                    "nextStep": "call_skill",
                },
                {
                    "planner": "llm",
                    "summary": "Progress listed.",
                    "reply": "Progress listed.",
                    "continueLoop": False,
                    "nextStep": "done",
                    "completionClaim": {
                        "satisfied": True,
                        "evidenceActionIds": [expected_action_id],
                    },
                },
            ]
        )

        with patch.object(
            gateway.turns.runtime_planner,
            "plan_agent_turn",
            side_effect=lambda *_args, **_kwargs: next(plans),
        ), patch.object(
            type(gateway.runtime_skills),
            "execute",
            autospec=True,
            return_value={
                "ok": True,
                "tool": "vrcforge_progress_list",
                "status": "executed",
                "result": {"items": []},
                "outcome": {
                    "status": "ok",
                    "summary": "progress listed",
                    "verification": {"state": "not_required", "checks": []},
                },
            },
        ):
            result = gateway.turns.run_turn(
                {
                    "message": "list progress",
                    "session_id": "progress-identity-session",
                    "clientTurnId": "progress-identity-turn",
                }
            )

        self.assertEqual(result["plan"]["nextStep"], "done", result)
        self.assertEqual(result["task"]["actions"][0]["actionId"], expected_action_id)
        self.assertEqual(result["task"]["actions"][0]["status"], "completed")
        self.assertNotIn("taskCompletion", result["plan"])

    def test_runtime_goal_tool_receives_current_chat_scope_not_model_scope(self) -> None:
        gateway = self.gateway
        arguments = {"objective": "Ship the verified Goal slice"}
        model_arguments = {**arguments, "chatId": "spoofed-chat"}
        expected_action_id = canonical_action_id("skill", "vrcforge_create_goal", model_arguments)
        plans = iter(
            [
                {
                    "planner": "llm",
                    "summary": "Create the explicitly requested goal.",
                    "skillNeeded": True,
                    "skillTool": "vrcforge_create_goal",
                    "skillParams": model_arguments,
                    "continueLoop": True,
                    "nextStep": "call_skill",
                },
                {
                    "planner": "llm",
                    "summary": "Goal created.",
                    "reply": "Goal created.",
                    "continueLoop": False,
                    "nextStep": "done",
                    "completionClaim": {
                        "satisfied": True,
                        "evidenceActionIds": [expected_action_id],
                    },
                },
            ]
        )
        captured: dict[str, object] = {}

        def execute_skill(_owner, tool, params, agent_name=None, owner_id="", *, read_scope=None, restored_absent_paths=frozenset()):
            captured.update(params)
            return {
                "ok": True,
                "tool": tool,
                "status": "executed",
                "result": {"goal": {"goalId": "goal-live"}},
                "outcome": {
                    "status": "ok",
                    "summary": "goal created",
                    "verification": {"state": "not_required", "checks": []},
                },
            }

        with patch.object(
            gateway.turns.runtime_planner,
            "plan_agent_turn",
            side_effect=lambda *_args, **_kwargs: next(plans),
        ), patch.object(
            type(gateway.runtime_skills),
            "execute",
            autospec=True,
            side_effect=execute_skill,
        ):
            result = gateway.turns.run_turn(
                {
                    "message": "Create a goal to ship this slice",
                    "session_id": "goal-scope-session",
                    "chatId": "goal-scope-chat",
                    "clientTurnId": "goal-scope-client-turn",
                }
            )

        self.assertEqual(captured["sessionId"], "goal-scope-session")
        self.assertEqual(captured["chatId"], "goal-scope-chat")
        self.assertNotEqual(captured["turnId"], "")
        self.assertEqual(result["plan"]["nextStep"], "done")

    def test_visible_timeline_is_durable_before_callback(self) -> None:
        observed_durable = []
        emitted = []

        def observe(payload):
            emitted.append(payload)
            event_id = payload["timelineEvent"]["id"]
            observed_durable.append(any(
                entry.get("timelineEvent", {}).get("id") == event_id
                for entry in self.gateway.runtime_runs.read_events(limit=0)
            ))

        with patch.object(self.gateway.turns.runtime_planner, "plan_agent_turn", return_value={
            "planner": "llm", "reply": "Visible before an abrupt exit.",
            "summary": "Finished.", "continueLoop": False, "nextStep": "done",
        }), patch.object(self.gateway.turns, "_runtime_timeline_changed", observe):
            self.gateway.turns.execute({
                "message": "Record this reply while the conversation is running.",
                "session_id": "durable-visible-timeline",
                "clientTurnId": "durable-visible-client",
            }, task_continuation={"source": "sub_agent_finished", "context": {
                "sessionId": "durable-visible-timeline",
                "turnId": "parent-runtime-turn",
                "clientTurnId": "parent-client-turn",
            }})
        self.assertTrue(observed_durable)
        self.assertTrue(all(observed_durable), "every visible event must already exist on disk")
        for event in emitted:
            self.assertEqual(event["continuationSource"], "sub_agent_finished")
            self.assertEqual(event["parentTurnId"], "parent-runtime-turn")
            self.assertEqual(event["parentClientTurnId"], "parent-client-turn")

    def test_final_assistant_timeline_preserves_markdown_in_recorded_turn(self) -> None:
        reply = (
            "Declared versions:\n\n- React: `^18.3.1`\n- Vite: `^6.4.3`\n\n"
            "```json\n{\n  \"verified\": true\n}\n```\n\n"
            + "Additional evidence.\n" * 90
        ).strip()
        emitted = []
        with patch.object(self.gateway.turns.runtime_planner, "plan_agent_turn", return_value={
            "planner": "llm", "reply": reply, "summary": "Finished.",
            "continueLoop": False, "nextStep": "done",
        }), patch.object(self.gateway.turns, "_runtime_timeline_changed", emitted.append):
            response = self.gateway.turns.run_turn({
                "message": "Explain these supplied versions.",
                "session_id": "formatted-final-answer",
            })
        recorded = self.gateway.continuations.get_runtime_session("formatted-final-answer")["session"]["turns"][-1]
        for timeline in (response["timeline"], recorded["timeline"],
                         [item["timelineEvent"] for item in emitted]):
            final = next(event for event in reversed(timeline) if event["kind"] == "assistant")
            self.assertEqual(final["payload"]["summary"], reply)
        # Exercise the actual durable payload through the JSON storage boundary.
        path = Path(self.temp_dir.name) / "formatted-turn.json"
        path.write_text(json.dumps(recorded), encoding="utf-8")
        restored = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(restored["timeline"][-1]["payload"]["summary"], reply)

    def test_final_assistant_timeline_keeps_complete_model_body(self) -> None:
        reply = "Details:\n\n" + "- Verified item\n" * 3000
        with patch.object(self.gateway.turns.runtime_planner, "plan_agent_turn", return_value={
            "planner": "llm", "reply": reply, "summary": "Finished.",
            "continueLoop": False, "nextStep": "done",
        }):
            response = self.gateway.turns.run_turn({
                "message": "Explain these supplied details.",
                "session_id": "bounded-final-answer",
                "clientTurnId": "long-final",
            })
        final = response["timeline"][-1]["payload"]["summary"]
        self.assertEqual(final, reply)
        self.assertEqual(response["plan"]["publicMessages"][-1]["text"], reply)
        self.assertEqual(response["plan"]["reply"], reply)
        recovered = self.gateway.continuations.get_runtime_session("bounded-final-answer", client_turn_id="long-final")["response"]
        self.assertEqual(recovered["timeline"][-1]["payload"]["summary"], reply)

    def test_repeated_tool_steps_keep_their_own_results_in_execution_order(self) -> None:
        gateway = self.gateway
        first_arguments = {"avatarPath": "AvatarA"}
        second_arguments = {"avatarPath": "AvatarB"}
        first_action_id = canonical_action_id(
            "skill", "vrcforge_scan_materials", first_arguments
        )
        second_action_id = canonical_action_id(
            "skill", "vrcforge_scan_materials", second_arguments
        )
        plans = iter(
            [
                {
                    "planner": "llm",
                    "summary": "Scan the first avatar.",
                    "reply": "I am scanning the first avatar.",
                    "skillNeeded": True,
                    "skillTool": "vrcforge_scan_materials",
                    "skillParams": first_arguments,
                    "continueLoop": True,
                    "nextStep": "call_skill",
                },
                {
                    "planner": "llm",
                    "summary": "Scan the second avatar.",
                    "reply": "I am scanning the second avatar.",
                    "skillNeeded": True,
                    "skillTool": "vrcforge_scan_materials",
                    "skillParams": second_arguments,
                    "continueLoop": True,
                    "nextStep": "call_skill",
                },
                {
                    "planner": "llm",
                    "summary": "Both scans completed.",
                    "reply": "Both scans completed.",
                    "continueLoop": False,
                    "nextStep": "done",
                    "completionClaim": {
                        "satisfied": True,
                        "evidenceActionIds": [first_action_id, second_action_id],
                    },
                },
            ]
        )

        def execute_skill(_owner, tool, params, agent_name=None, owner_id="", *, read_scope=None, restored_absent_paths=frozenset()):
            avatar_path = params["avatarPath"]
            return {
                "ok": True,
                "tool": tool,
                "status": "executed",
                "result": {"avatarPath": avatar_path, "materials": []},
                "outcome": {
                    "status": "ok",
                    "summary": f"scanned {avatar_path}",
                    "verification": {"state": "not_required", "checks": []},
                },
            }

        emitted = []
        with patch.object(
            gateway.turns.runtime_planner, "plan_agent_turn", side_effect=lambda *_args, **_kwargs: next(plans)
        ), patch.object(
            type(gateway.runtime_skills),
            "execute",
            autospec=True,
            side_effect=execute_skill,
        ), patch.object(
            gateway.turns, "_runtime_timeline_changed", emitted.append
        ):
            result = gateway.turns.run_turn(
                {
                    "message": "scan both avatars",
                    "session_id": "timeline-result-order-session",
                }
            )

        tool_steps = [
            step
            for step in result["steps"]
            if step.get("kind") == "skill"
            and step.get("tool") == "vrcforge_scan_materials"
        ]
        self.assertEqual(
            [step.get("result", {}).get("avatarPath") for step in tool_steps],
            ["AvatarA", "AvatarB"],
        )
        self.assertLess(tool_steps[0]["index"], tool_steps[1]["index"])
        timeline = result.get("timeline") or []
        self.assertEqual(
            [event.get("kind") for event in timeline],
            [
                "assistant",
                "tool_call",
                "tool_result",
                "assistant",
                "tool_call",
                "tool_result",
                "assistant",
            ],
        )
        self.assertEqual(
            [event.get("sequence") for event in timeline],
            list(range(len(timeline))),
        )
        self.assertTrue(all(event.get("timestamp") for event in timeline))
        self.assertNotIn("arguments", json.dumps(timeline))
        self.assertEqual(timeline[-1]["payload"]["summary"], result["plan"]["reply"])
        recorded = gateway.continuations.get_runtime_session("timeline-result-order-session")["session"]["turns"][-1]
        self.assertEqual(recorded["timeline"], timeline)
        self.assertEqual([item["timelineEvent"] for item in emitted], timeline)


if __name__ == "__main__":
    unittest.main()
