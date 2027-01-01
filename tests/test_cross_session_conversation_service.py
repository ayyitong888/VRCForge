from __future__ import annotations

from backend.agent import loop as turn_loop
from agent_task_loop import AgentTaskLoop
import copy
import threading
import time
import unittest
from unittest.mock import patch

from backend.host.gateway import AgentGateway
from cross_session_conversation_service import (
    CrossSessionConversationError,
    CrossSessionConversationService,
)


class Harness:
    def __init__(self) -> None:
        self.chats = {
            "source": {
                "id": "source",
                "sessionId": "source-session",
                "title": "Source",
                "projectPath": "C:/FixtureProjects/Project",
                "updatedAt": "2026-11-02T00:00:00Z",
                "revision": 1,
                "items": [{"id": "user-source", "type": "user", "clientTurnId": "source-turn", "text": "Delegate this."}],
            },
            "offscreen": {
                "id": "offscreen",
                "sessionId": "offscreen-session",
                "title": "Offscreen target",
                "projectPath": "c:\\fixtureprojects\\project",
                "updatedAt": "2026-11-03T00:00:00Z",
                "revision": 4,
                "items": [{"id": "old", "type": "agent", "response": {"plan": {"reply": "Earlier reply."}}}],
            },
            "foreign": {
                "id": "foreign",
                "sessionId": "foreign-session",
                "title": "Other project",
                "projectPath": "C:/FixtureProjects/Other",
                "revision": 1,
                "items": [],
            },
        }
        self.queue: list[dict] = []
        self.busy: set[str] = set()
        self.steers: list[dict] = []
        self.accept_steer = True
        self.dispatched: list[dict] = []
        self.chat_changed = 0
        self.next_id = 0
        self.lock = threading.RLock()
        self.load_calls: list[tuple[str, str]] = []

    @staticmethod
    def normalize_scope(value: str) -> str:
        return str(value or "").replace("\\", "/").rstrip("/").casefold()

    def load(self, chat_id: str, scope: str):
        self.load_calls.append((chat_id, scope))
        with self.lock:
            chat = self.chats.get(chat_id)
            return copy.deepcopy(chat) if chat else None

    def list(self, _scope: str):
        with self.lock:
            return copy.deepcopy(list(self.chats.values()))

    def create(self, record, _scope: str):
        with self.lock:
            if record["id"] in self.chats:
                raise CrossSessionConversationError("duplicate chat")
            self.chats[record["id"]] = copy.deepcopy(dict(record))
            return copy.deepcopy(self.chats[record["id"]])

    def save(self, chat_id: str, _scope: str, updated, expected_revision: int):
        with self.lock:
            current = self.chats[chat_id]
            if current["revision"] != expected_revision:
                raise RuntimeError("revision changed")
            self.chats[chat_id] = copy.deepcopy(dict(updated))
            return copy.deepcopy(self.chats[chat_id])

    def enqueue(self, params):
        with self.lock:
            entry = {
                "queueId": f"queue-{len(self.queue) + 1}",
                "sequence": len(self.queue) + 1,
                "sessionId": params["sessionId"],
                "runtimeSessionId": params["runtimeSessionId"],
                "clientTurnId": params["clientTurnId"],
                "message": params["message"],
                "deliveryMode": params["deliveryMode"],
                "planMode": params["planMode"],
                **{key: params[key] for key in ("agentMode", "subAgentRoute") if key in params},
                "projectRoot": params["projectRoot"],
                "status": "pending",
            }
            if "crossSessionWakeChain" in params:
                entry["crossSessionWakeChain"] = copy.deepcopy(params["crossSessionWakeChain"])
            self.queue.append(entry)
            return {"accepted": True, "queueId": entry["queueId"], "sequence": entry["sequence"]}

    def list_queue(self):
        with self.lock:
            return copy.deepcopy(self.queue)

    def claim(self, *, session_id, owner_id, limit=1, queue_id=""):
        _ = owner_id, limit
        with self.lock:
            item = next((row for row in self.queue
                         if row["sessionId"] == session_id
                         and (not queue_id or row["queueId"] == queue_id)
                         and row["status"] in {"pending", "paused"}), None)
            if item is None:
                return []
            item["status"] = "claimed"
            item["claimToken"] = f"claim-{item['queueId']}"
            item["leaseUntil"] = time.time() + 300
            return [copy.deepcopy(item)]

    def release(self, queue_id, session_id, claim_token):
        with self.lock:
            item = next((row for row in self.queue
                         if row["queueId"] == queue_id and row["sessionId"] == session_id
                         and row.get("claimToken") == claim_token and row["status"] == "claimed"), None)
            if item is None:
                return False
            item["status"] = "paused"
            item.pop("claimToken", None)
            item.pop("leaseUntil", None)
            return True

    def dispatch(self, params):
        self.assert_forward_only = params.get("_humanUserMessageSource") is None
        self.assert_forward_only = self.assert_forward_only and params.get("planMode") is False
        self.assert_forward_only = self.assert_forward_only and params.get("session_id") == "offscreen-session"
        queue_id = params["followupQueueId"]
        with self.lock:
            entry = next(row for row in self.queue if row["queueId"] == queue_id)
            if entry["status"] != "pending":
                raise CrossSessionConversationError("not pending")
            entry["status"] = "claimed"
            self.dispatched.append(copy.deepcopy(params))
        result = {
            "ok": True,
            "sessionId": params["session_id"],
            "clientTurnId": params["clientTurnId"],
            "turnId": "runtime-turn-1",
            "plan": {"reply": "Completed in the offscreen target.", "nextStep": "done"},
        }
        with self.lock:
            entry["status"] = "acked"
        return result

    def active_client_turn(self, chat_id, _session_id, _scope):
        return "active-turn" if chat_id in self.busy else ""

    def submit_steer(self, params):
        self.steers.append(copy.deepcopy(dict(params)))
        return {"accepted": self.accept_steer and params["sessionId"] == "offscreen-session"}

    def service(self, *, max_turns: int = 25, **ports):
        return CrossSessionConversationService(
            load_chat=self.load,
            list_chats=self.list,
            create_chat=self.create,
            save_chat=self.save,
            enqueue_followup=self.enqueue,
            list_followups=self.list_queue,
            claim_followup=self.claim,
            release_followup=self.release,
            target_busy=lambda chat_id, _session_id, _scope: chat_id in self.busy,
            active_client_turn=self.active_client_turn,
            submit_steer=self.submit_steer,
            dispatch_runtime=self.dispatch,
            publish_runtime=lambda _result: None,
            notify_chat_changed=lambda: setattr(self, "chat_changed", self.chat_changed + 1),
            normalize_scope=self.normalize_scope,
            make_id=self.make_id,
            now=lambda: "2026-11-03T00:00:00Z",
            **ports,
        )

    def make_id(self):
        self.next_id += 1
        return f"{self.next_id:032x}"


def trusted_context(*, chat_id: str = "source", session_id: str = "source-session", turn_id: str = "source-turn", budget: int = 25, action_id: str = "tool-action-1"):
    return {
        "_trustedConversationContext": {
            "chatId": chat_id,
            "sessionId": session_id,
            "clientTurnId": turn_id,
            "actionId": action_id,
            "projectRoot": "C:/FixtureProjects/Project",
            "maxAgenticTurns": budget,
        }
    }


class CrossSessionConversationServiceTests(unittest.TestCase):
    def test_list_and_read_are_project_scoped_bounded_and_public_only(self):
        harness = Harness()
        harness.chats["offscreen"]["items"] = [
            {"id": "user", "type": "user", "text": "Visible user message", "attachments": [{"name": "secret.png"}]},
            {"id": "answer", "type": "question_answer", "question": "Pick a choice", "text": "Choice B"},
            {"id": "agent", "type": "agent", "response": {"plan": {"reply": "Visible assistant reply"}}},
            {"id": "tool", "type": "tool_result", "text": "must not be exposed"},
        ]
        service = harness.service()

        listed = service.list_conversations({**trusted_context(), "limit": 99})
        self.assertEqual([item["chatId"] for item in listed["items"]], ["offscreen", "source"])
        read = service.read_conversation({**trusted_context(), "chatId": "offscreen", "limit": 99})
        self.assertEqual(read["total"], 3)
        self.assertEqual(read["messages"][1]["text"], "Question: Pick a choice\nAnswer: Choice B")
        self.assertNotIn("secret.png", str(read))
        self.assertNotIn("must not be exposed", str(read))

    def test_read_can_inspect_the_trusted_current_conversation(self):
        harness = Harness()
        result = harness.service().read_conversation({**trusted_context(), "chatId": "source"})
        self.assertEqual(result["chatId"], "source")
        self.assertEqual(harness.load_calls, [("source", "C:/FixtureProjects/Project")])
        self.assertEqual(result["messages"], [{
            "role": "user",
            "text": "Delegate this.",
            "truncated": False,
            "createdAt": "",
        }])

    def test_only_dispatched_composer_messages_belong_to_dialogue(self):
        harness = Harness()
        service = harness.service()
        chat = harness.chats["source"]
        chat["items"] = [
            {"type": "user", "text": "Sent", "clientTurnId": "sent", "queuedFrom": True},
            {"type": "user", "text": "Later", "composerQueued": True, "queueStatus": "queued"},
            {"type": "user", "text": "Withdrawn", "queueStatus": "cancelled"},
            {"type": "user", "text": "Unconfirmed", "queuedFrom": True, "queueStatus": "delivery_unverified"},
        ]
        request = {**trusted_context(), "chatId": "source"}
        self.assertEqual([m["text"] for m in service.read_conversation(request)["messages"]], ["Sent"])
        overview = service.read_conversation({**request, "mode": "overview"})
        self.assertEqual(overview["latestHumanHandoff"]["text"], "Sent")
        self.assertEqual([r["text"] for r in service._history_before(chat, "next")], ["Sent"])

    def test_read_only_loads_target_and_uses_trusted_host_scope(self):
        harness = Harness()
        result = harness.service().read_conversation({**trusted_context(), "chatId": "offscreen"})
        self.assertEqual(result["chatId"], "offscreen")
        self.assertEqual(harness.load_calls, [("offscreen", "C:/FixtureProjects/Project")])

    def test_create_uses_fresh_session_and_does_not_copy_history(self):
        harness = Harness()
        result = harness.service().create_conversation({**trusted_context(), "title": "New work"})
        self.assertTrue(result["readbackVerified"])
        created = harness.chats[result["chatId"]]
        self.assertNotEqual(created["sessionId"], "source-session")
        self.assertEqual(created["projectPath"], "C:/FixtureProjects/Project")
        self.assertEqual(created["items"], [])

    def test_create_attaches_handoff_through_one_store_call_without_waking(self):
        harness = Harness()
        saved_handoffs = []
        original = copy.deepcopy(harness.chats["source"])

        def create_with_handoff(record, scope, handoff, parent):
            saved_handoffs.append((record["id"], scope, dict(handoff), parent["id"]))
            return harness.create(record, scope)

        service = harness.service(create_with_handoff=create_with_handoff)
        handoff = {"goal": "Continue the review", "summary": "  Read these findings.\n", "nextAction": "Inspect notes"}
        receipt = service.create_conversation({**trusted_context(), "title": "New handoff", "handoff": handoff})
        self.assertTrue(receipt["handoffAttached"])
        self.assertEqual(receipt["chatLink"], f"vrcforge://chat/{receipt['chatId']}")
        self.assertTrue(receipt["sessionId"].startswith("session-handoff-"))
        self.assertEqual(saved_handoffs, [(receipt["chatId"], "C:/FixtureProjects/Project", {**handoff, "handoffSource": "agent"}, "source")])
        self.assertEqual(harness.chats["source"], original)
        self.assertEqual(harness.chats[receipt["chatId"]]["items"], [])
        self.assertEqual((harness.queue, harness.dispatched), ([], []))

    def test_fork_cuts_at_public_dialogue_and_detaches_live_parent_context(self):
        harness = Harness()
        harness.active_client_turn = lambda *_: None
        parent = harness.chats["source"]
        parent["items"] = [
            {"id": "first", "type": "user", "clientTurnId": "old-turn", "text": "  Original wording.\r\n"},
            {"id": "reply", "type": "agent", "response": {"approvalId": "private-approval", "steps": [{"secret": "tool only"}],
                "plan": {"reply": "  Exact reply.\n", "publicMessages": [{"id": "output", "phase": "final_answer",
                    "text": "  Exact reply.\n"}], "businessStatus": {"code": "private status"}}}},
            {"id": "again", "type": "user", "text": "  Preserve this exact unsent draft.\r\n"},
            {"id": "second-reply", "type": "agent", "response": {"plan": {"publicMessages": [
                {"id": "second-final", "phase": "final_answer", "text": "Second reply"},
            ]}}},
            {"id": "queue", "type": "user", "text": "Waiting", "composerQueued": True,
             "queueEnvelope": {"queueId": "parent-queue"}},
            {"id": "live-user", "type": "user", "clientTurnId": "source-turn", "text": "Live question"},
            {"id": "live", "type": "streaming", "clientTurnId": "source-turn", "text": "Live answer"},
        ]
        original = copy.deepcopy(parent)
        service = harness.service(fork_checkpoint_id=lambda chat, scope: "observed-checkpoint")

        def branch(**params):
            receipt = service.fork_conversation({**trusted_context(), **params})
            child = harness.chats[receipt["chatId"]]
            self.assertNotIn("forkDraft", receipt)
            self.assertNotEqual(child["sessionId"], parent["sessionId"])
            self.assertEqual(child["forkedFromChatId"], parent["id"])
            self.assertEqual(child["forkSourceTitle"], "Source")
            self.assertEqual(child["forkCheckpointId"], "observed-checkpoint")
            self.assertEqual(child["forkInheritedItemCount"], len(child["items"]))
            self.assertTrue(all(item["forkInherited"] is True for item in child["items"]))
            return child

        latest = branch()
        self.assertEqual(latest["forkPointMessageId"], "second-reply")
        self.assertEqual(latest["forkPointSeq"], 4)
        self.assertEqual([item["id"] for item in latest["items"]], ["first", "reply", "again", "second-reply"])
        assistant = branch(messageId="reply")
        self.assertEqual(assistant["forkPointSeq"], 2)
        self.assertEqual([item["id"] for item in assistant["items"]], ["first", "reply"])
        response = assistant["items"][1]["response"]
        self.assertEqual(response["plan"]["reply"], "  Exact reply.\n")
        self.assertEqual(response["plan"]["publicMessages"], parent["items"][1]["response"]["plan"]["publicMessages"])
        self.assertNotIn("approvalId", response)
        self.assertNotIn("steps", response)
        self.assertNotIn("businessStatus", response["plan"])
        user = branch(messageId="again")
        self.assertEqual(user["forkPointSeq"], 3)
        self.assertEqual(user["forkDraft"], "  Preserve this exact unsent draft.\r\n")
        self.assertEqual([item["id"] for item in user["items"]], ["first", "reply"])
        first = branch(messageId="first")
        self.assertEqual(first["items"], [])
        self.assertEqual(first["forkDraft"], "  Original wording.\r\n")
        live_user = branch(messageId="live-user")
        self.assertEqual(live_user["forkDraft"], "Live question")
        self.assertEqual(live_user["items"], latest["items"])
        self.assertEqual(harness.chats["source"], original)
        self.assertEqual((harness.queue, harness.dispatched), ([], []))

    def test_fork_preserves_public_timeline_text_without_promoting_runtime_echoes(self):
        harness = Harness()
        public_final = "  " + "原" * 8500 + "\r\n"
        source = harness.chats["source"]
        source["items"].extend([
            {"id": "legacy", "type": "agent", "response": {"plan": {"reply": "Harness fallback"}, "timeline": [
                {"id": "legacy-progress", "sequence": 0, "kind": "assistant", "payload": {
                    "summary": "Legacy commentary", "phase": "commentary"}},
                {"id": "legacy-final", "sequence": 1, "kind": "assistant", "payload": {
                    "summary": "  Legacy public final.\n", "status": "done"}},
            ]}},
            {"id": "timeline-only", "type": "agent", "timeline": [
                {"id": "latest-final", "sequence": 2, "kind": "assistant", "payload": {
                    "summary": public_final, "phase": "final_answer", "authorRole": "model"}},
                {"id": "runtime-echo", "sequence": 3, "kind": "assistant", "payload": {
                    "summary": "Private runtime echo", "phase": "final_answer", "authorRole": "runtime"}},
            ], "response": {"plan": {"reply": "Harness fallback", "publicMessages": [
                {"id": "canonical-progress", "phase": "commentary", "text": "  Exact public commentary.\n"},
            ]}, "timeline": [
                {"id": "progress-event", "sequence": 1, "kind": "assistant", "payload": {
                    "messageId": "canonical-progress", "summary": "Short projection", "authorRole": "model"}},
            ]}},
            {"id": "unsigned-runtime", "type": "agent", "response": {"plan": {
                "planner": "runtime", "nextStep": "cancelled", "summary": "Runtime turn was cancelled by the user.",
                "reply": "Request cancelled.",
            }, "timeline": [{"id": "cancelled", "kind": "assistant", "payload": {
                "phase": "final_answer", "status": "cancelled", "summary": "Request cancelled."}}]}},
            {"id": "approval-echo", "type": "agent", "response": {"plan": {
                "planner": "llm", "summary": "Approval needed", "reply": "Other reply", "completionGate": {"reason": "approval_pending"},
            }, "timeline": [{"id": "approval-status", "kind": "assistant", "payload": {
                "phase": "final_answer", "status": "awaiting_approval", "summary": "Approval needed"}}]}},
            {"id": "no-provenance", "type": "agent", "response": {"plan": {"reply": "Internal fallback"}}},
            {"id": "commentary-only", "type": "agent", "timeline": [
                {"id": "last-progress", "kind": "assistant", "payload": {
                    "summary": "Only commentary so far", "phase": "commentary", "authorRole": "model"}},
            ], "response": {"plan": {"reply": "Internal fallback"}}},
        ])
        original = copy.deepcopy(source)
        service = harness.service()
        receipt = service.fork_conversation(trusted_context())
        child = harness.chats[receipt["chatId"]]
        self.assertEqual(child["forkPointMessageId"], "timeline-only")
        self.assertEqual([item["id"] for item in child["items"]], ["legacy", "timeline-only"])
        legacy_plan, latest_plan = [item["response"]["plan"] for item in child["items"]]
        self.assertEqual(legacy_plan["publicMessages"], [
            {"id": "legacy-progress", "phase": "commentary", "text": "Legacy commentary"},
            {"id": "legacy-final", "phase": "final_answer", "text": "  Legacy public final.\n"},
        ])
        self.assertEqual(latest_plan["publicMessages"], [
            {"id": "canonical-progress", "phase": "commentary", "text": "  Exact public commentary.\n"},
            {"id": "latest-final", "phase": "final_answer", "text": public_final},
        ])
        self.assertEqual(latest_plan["reply"], public_final)
        receipt = service.fork_conversation({**trusted_context(), "messageId": "commentary-only"})
        child = harness.chats[receipt["chatId"]]
        self.assertEqual([item["id"] for item in child["items"]], ["user-source", "legacy", "timeline-only", "commentary-only"])
        self.assertEqual(child["items"][-1]["response"]["plan"]["publicMessages"], [
            {"id": "last-progress", "phase": "commentary", "text": "Only commentary so far"},
        ])
        self.assertEqual(harness.chats["source"], original)

    def test_fork_does_not_turn_relay_into_human_draft(self):
        harness = Harness()
        harness.chats["source"]["items"].append({
            "id": "relay", "type": "user", "text": "  Exact relay ",
            "authorRole": "agent_relay", "deliveryMode": "queue_only",
        })
        service = harness.service()
        child = harness.chats[service.fork_conversation({**trusted_context(), "messageId": "relay"})["chatId"]]
        self.assertNotIn("forkDraft", child)
        self.assertTrue(child["items"][-1]["forwardedByAgent"])
        self.assertEqual(child["items"][-1]["text"], "  Exact relay ")

    def test_send_message_is_queue_only_for_idle_target(self):
        harness = Harness()
        service = harness.service()
        response = service.send_message({**trusted_context(budget=8), "chatId": "offscreen", "message": "Read this when you next work."})
        self.assertEqual(response["status"], "queued")
        self.assertEqual(harness.dispatched, [])
        self.assertEqual(harness.queue, [])
        forwarded = harness.chats["offscreen"]["items"][-1]
        self.assertTrue(forwarded["forwardedByAgent"])
        self.assertIn("not a new user instruction", forwarded["text"])
        self.assertEqual(forwarded["deliveryMode"], "queue_only")

    def test_send_message_delivers_to_active_turn_without_starting_a_new_one(self):
        harness = Harness()
        harness.busy.add("offscreen")
        response = harness.service().send_message({**trusted_context(), "chatId": "offscreen", "message": "Use this in your current work."})
        self.assertEqual(response["status"], "delivered_to_active_turn")
        self.assertFalse(response["completed"])
        self.assertEqual(harness.steers[0]["targetClientTurnId"], "active-turn")
        self.assertEqual(harness.dispatched, [])
        self.assertEqual(harness.queue, [])

    def test_late_queue_only_relay_remains_a_transcript_note(self):
        import tempfile
        from pathlib import Path
        from test_runtime_planner_service import service as planner_service

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gateway = AgentGateway(root / "config.json", root / "audit")
            gateway.bind_runtime_planner(planner_service())
            harness = Harness()
            service = harness.service()
            service._submit_steer = gateway.turns.steering.submit_runtime_steer
            harness.busy.add("offscreen")

            def body(_engine, params, **_kwargs):
                params.update(_resolvedRuntimeSessionId="offscreen-session",
                              _resolvedRuntimeTurnId="last-runtime-turn",
                              _resolvedRuntimeClientTurnId="active-turn")
                gateway._runtime_session_state.begin_turn(
                    session_id="offscreen-session", turn_id="last-runtime-turn", client_turn_id="active-turn", chat_id="offscreen",
                )
                note = service.send_message({
                    **trusted_context(), "chatId": "offscreen", "message": "Note for the next review.",
                })
                self.assertEqual(note["status"], "delivered_to_active_turn")
                return {"ok": True, "plan": {"nextStep": "done"}}

            with patch.object(turn_loop, "run_turn_body", side_effect=body):
                outcome = gateway.turns.execute({})
            self.assertNotIn("deferredSteerFollowups", outcome)
            self.assertNotIn("deferredSteerFollowupOutcomes", outcome)
            self.assertEqual(gateway.turns.steering.list_runtime_followups(session_id="offscreen", include_terminal=False), [])
            harness.busy.clear()
            self.assertEqual(service.process_pending(), 0)
            saved = harness.chats["offscreen"]["items"][-1]
            self.assertEqual(saved["deliveryMode"], "queue_only")
            self.assertNotIn("queueStatus", saved)
            self.assertIn("Note for the next review.", service._history_before(harness.chats["offscreen"], "")[-1]["text"])

    def test_followup_task_starts_idle_offscreen_target_and_persists_terminal_result(self):
        harness = Harness()
        service = harness.service()
        service.send_message({**trusted_context(), "chatId": "offscreen", "message": "Keep this note for the next turn."})
        response = service.followup_task({**trusted_context(budget=8, action_id="tool-action-2"), "chatId": "offscreen", "message": "Inspect this project now."})
        self.assertEqual(response["status"], "queued")
        self.assertEqual(harness.dispatched, [])
        self.assertEqual(service.process_pending(), 1)
        self.assertEqual(len(harness.dispatched), 1)
        params = harness.dispatched[0]
        self.assertTrue(harness.assert_forward_only)
        self.assertEqual(params["maxAgenticTurns"], 8)
        self.assertEqual(params["projectRoot"], "C:/FixtureProjects/Project")
        self.assertEqual(params["history"][0], {"role": "agent", "text": "Earlier reply."})
        self.assertIn("Keep this note", params["history"][1]["text"])
        self.assertIn("Inspect this project now.", params["message"])
        persisted = harness.chats["offscreen"]["items"]
        self.assertTrue(persisted[-2]["forwardedByAgent"])
        self.assertEqual(persisted[-2]["queuedFrom"], False)
        self.assertEqual(persisted[-1]["id"], f"runtime-reply-{response['clientTurnId']}")

    def test_offscreen_followup_retains_target_user_plan_selection_across_queue_restore(self):
        harness = Harness()
        harness.chats["offscreen"]["planMode"] = True
        service = harness.service()
        context = {**trusted_context(), "chatId": "offscreen", "message": "Research the scene."}
        self.assertEqual(service.followup_task(context)["status"], "queued")
        # The queue persisted the target's selection when it received the turn.
        harness.queue.clear()
        harness.chats["offscreen"]["planMode"] = False
        self.assertEqual(service.followup_task(context)["status"], "queued")
        self.assertTrue(harness.queue[0]["planMode"])
        self.assertEqual(service.process_pending(), 1)
        self.assertTrue(harness.dispatched[0]["planMode"])

    def test_background_wake_reconstructs_exact_unpaged_history(self):
        harness = Harness()
        original_user = "  Original user instruction:\n" + "好" * 9_000 + "\n"
        original_reply = "  Original assistant reply:\n" + "答" * 9_001 + "\n\n"
        harness.chats["offscreen"]["items"] = [
            {"id": "old-user", "type": "user", "text": original_user},
            {"id": "old-agent", "type": "agent", "response": {
                "plan": {"publicMessages": [{"id": "old-final", "phase": "final_answer", "text": original_reply}]},
            }},
            {"id": "private", "type": "tool_result", "text": "Private Harness receipt"},
        ]
        service = harness.service()
        service.followup_task({**trusted_context(), "chatId": "offscreen", "message": "Inspect the full history."})
        self.assertEqual(service.process_pending(), 1)
        history = harness.dispatched[0]["history"]
        self.assertEqual([(row["role"], row["text"]) for row in history[:2]], [
            ("user", original_user), ("agent", original_reply),
        ])
        self.assertNotIn("Private Harness receipt", str(history))
        page = service.read_conversation({**trusted_context(), "chatId": "offscreen", "offset": 1, "limit": 1})
        self.assertEqual(page["messages"][0]["role"], "assistant")
        self.assertTrue(page["messages"][0]["truncated"])
        rest = service.read_conversation({**trusted_context(), **page["messages"][0]["nextTextRequest"]})
        self.assertEqual(page["messages"][0]["text"] + rest["messages"][0]["text"], original_reply)

    def test_failed_followup_keeps_published_model_body_separate(self):
        harness = Harness()
        service = harness.service()
        queued = service.followup_task({**trusted_context(), "chatId": "offscreen", "message": "Inspect this."})
        client_turn = queued["clientTurnId"]
        text = "  公布的模型原文\n" + "后续" * 5_000 + "\n"
        service._read_runtime_result = lambda *_args: {"status": "failed"}
        harness.chats["offscreen"]["items"].append({
            "id": f"runtime-reply-{client_turn}", "type": "agent", "response": {
                "status": "failed", "ok": False,
                "plan": {"publicMessages": [{"id": "partial", "phase": "commentary", "text": text}],
                         "businessStatus": {"message": "Failure belongs to status"}},
            },
        })
        request = {**trusted_context(), "chatId": "offscreen", "clientTurnId": client_turn}
        first = service.read_conversation(request)
        self.assertEqual(first["status"], "failed")
        self.assertFalse(first["completed"])
        self.assertFalse(first.get("replyDelivered", False))
        self.assertTrue(first["reply"]["truncated"])
        rest = service.read_conversation({**request, **first["reply"]["nextTextRequest"]})
        self.assertEqual(first["reply"]["text"] + rest["reply"]["text"], text)

    def test_followup_reply_is_not_delivered_until_all_text_pages_are_read(self):
        harness = Harness()
        service = harness.service()
        queued = service.followup_task({**trusted_context(), "chatId": "offscreen", "message": "Read the report."})
        text = "Complete target report\n" + "detail " * 1_600
        service._read_runtime_result = lambda *_: {"status": "completed", "response": {
            "status": "completed", "ok": True,
            "plan": {"nextStep": "done", "reply": text, "task": {"status": "completed"}},
        }}
        request = {
            **trusted_context(), "chatId": "offscreen", "clientTurnId": queued["clientTurnId"],
        }
        first = service.read_conversation(request)
        self.assertTrue(first["reply"]["truncated"])
        self.assertFalse(first.get("replyDelivered", False))
        second = service.read_conversation({**request, **first["reply"]["nextTextRequest"]})
        self.assertFalse(second["reply"]["truncated"])
        self.assertTrue(second["replyDelivered"])
        self.assertEqual(first["reply"]["text"] + second["reply"]["text"], text)

        from agent_tool_result_contract import normalize_agent_tool_result

        task = AgentTaskLoop("Obtain the report.")
        for key, tool, receipt in (
            ("launch", "vrcforge_followup_task", queued),
            ("first", "vrcforge_read_conversation", first),
            ("last", "vrcforge_read_conversation", second),
        ):
            task.record_action(kind="skill", tool=tool, arguments={}, raw_result=receipt, action_id=key,
                               outcome=normalize_agent_tool_result(receipt, fallback_summary="", write=False))
            if key == "launch":
                state = task.pending_task({"nextStep": "paused"}, task.objective, {})
                task = AgentTaskLoop("Resume the request.")
                task.resume_pending_task(state)
            launch = next(row for row in task.snapshot()["actions"] if row["actionId"] == "launch")
            self.assertEqual(launch["status"], "completed" if key == "last" else "running")
        self.assertEqual(launch["completionReadActionId"], "last")

    def test_automatic_wake_chain_blocks_cycles_and_fourth_hop_across_restore(self):
        harness = Harness()
        for chat_id in ("third", "fourth", "fifth"):
            harness.chats[chat_id] = {
                "id": chat_id, "sessionId": f"{chat_id}-session",
                "projectPath": "C:/FixtureProjects/Project", "revision": 1, "items": [],
            }
        service = harness.service()

        def request(source, target, *, chain=None):
            turn = f"{source}-turn"
            params = trusted_context(chat_id=source, session_id=f"{source}-session", turn_id=turn, action_id=target)
            if chain is not None:
                params["_trustedConversationContext"]["_crossSessionWakeChain"] = chain
            return {**params, "chatId": target, "message": "Continue the handoff."}

        self.assertEqual(service.followup_task(request("source", "offscreen"))["status"], "queued")
        self.assertEqual(harness.queue[0]["crossSessionWakeChain"], ["source-session", "offscreen-session"])
        restarted = harness.service()
        self.assertEqual(restarted.process_pending(), 1)
        self.assertEqual(harness.queue[0]["status"], "acked")
        chain = harness.queue[0]["crossSessionWakeChain"]
        before = copy.deepcopy(harness.chats["source"])
        loop = restarted.followup_task(request("offscreen", "source", chain=chain))
        self.assertEqual(loop["reason"], "cross_session_wake_cycle")
        self.assertEqual(loop["businessStatus"]["code"], loop["reason"])
        self.assertNotIn("hardError", loop)
        self.assertEqual(harness.chats["source"], before)
        self.assertEqual(len(harness.queue), 1)
        for source, target in (("offscreen", "third"), ("third", "fourth")):
            self.assertEqual(restarted.followup_task(request(source, target, chain=chain))["status"], "queued")
            chain = harness.queue[-1]["crossSessionWakeChain"]
        limit = restarted.followup_task(request("fourth", "fifth", chain=chain))
        self.assertEqual(limit["reason"], "cross_session_wake_hop_limit")
        self.assertEqual(limit["status"], "blocked")
        self.assertEqual(harness.chats["fifth"]["items"], [])
        human = request("offscreen", "source")
        human["_trustedConversationContext"]["clientTurnId"] = "fresh-human-turn"
        human["_crossSessionWakeChain"] = chain  # Caller arguments cannot supply host lineage.
        self.assertEqual(restarted.followup_task(human)["status"], "queued")
        self.assertEqual(harness.queue[-1]["crossSessionWakeChain"], ["offscreen-session", "source-session"])

    def test_automatic_worker_leaves_manually_queued_relay_replay_with_composer(self):
        harness = Harness()
        service = harness.service()
        harness.queue.append({
            "clientTurnId": "agent-forward-replay-manual",
            "sessionId": "offscreen", "runtimeSessionId": "offscreen-session", "queueId": "manual",
            "message": "Replay this directly.", "projectRoot": "C:/FixtureProjects/Project",
            "status": "claimed", "leaseUntil": time.time() + 10,
        })
        self.assertIsNone(service._claim_retry_delay())
        harness.queue[0]["status"] = "pending"
        self.assertEqual(service.process_pending(), 0)
        self.assertEqual(harness.dispatched, [])

    def test_overview_prioritizes_human_handoff_without_runtime_noise(self):
        harness = Harness()
        harness.chats["offscreen"]["items"] = [
            {"id": "one", "type": "user", "text": "First task."},
            {"id": "two", "type": "agent", "response": {
                "plan": {"reply": "First result.", "businessStatus": {"message": "Hidden harness state"}},
            }},
            {"id": "handoff", "type": "handoff_card", "kind": "handoff", "status": "materialized",
             "sourceChatId": "source", "summary": {"goal": "Finish the review", "nextAction": "Read the checklist",
                                                       "privateRuntimeState": "Hidden harness context"}},
            {"id": "skip", "type": "tool_result", "text": "Hidden tool result"},
            {"id": "goal", "type": "system_trigger", "source": "goal", "text": "Unrelated Goal wake"},
            {"id": "relay", "type": "user", "forwardedByAgent": True, "text": "Unrelated agent relay"},
            {"id": "recent", "type": "user", "text": "  Recent genuine user input\n"},
        ]
        service = harness.service()
        request = {**trusted_context(), "chatId": "offscreen", "mode": "overview", "limit": 1}
        overview = service.read_conversation(request)
        self.assertEqual(overview["projectPath"], harness.chats["offscreen"]["projectPath"])
        self.assertEqual(overview["projectType"], "unity")
        self.assertEqual(overview["latestHumanHandoff"]["text"], "Finish the review")
        self.assertEqual(overview["latestHumanHandoff"]["sourceChatId"], "source")
        self.assertEqual(overview["totalTurns"], 2)
        self.assertEqual(overview["recentTurns"][0]["user"]["text"], "  Recent genuine user input\n")
        for hidden in ("Hidden harness state", "Hidden harness context", "Hidden tool result", "Unrelated Goal wake", "Unrelated agent relay"):
            self.assertNotIn(hidden, str(overview))
        exact = service.read_conversation({**trusted_context(), **overview["nextRequest"]})
        self.assertEqual(exact["messages"][0]["text"], "  Recent genuine user input\n")
        harness.chats["offscreen"]["items"][2]["status"] = "dismissed"
        fallback = service.read_conversation(request)["latestHumanHandoff"]
        self.assertEqual(fallback["source"], "human_input")
        self.assertEqual(fallback["text"], "  Recent genuine user input\n")

    def test_overview_prefers_latest_completed_plain_compaction(self):
        harness = Harness()
        raw = "Review the sorted references and preserve the exact names."
        harness.chats["offscreen"]["items"] = [
            {"id": "old", "type": "compact", "status": "completed", "text": "Compressed", "detail": "Earlier task."},
            {"id": "user", "type": "user", "text": "Later user note."},
            {"id": "recent", "type": "compact", "status": "completed", "text": "Compressed",
             "detail": "Earlier model handoff (continuity data):\n" + raw},
            {"id": "machine", "type": "compact", "status": "completed", "text": "Compressed",
             "detail": '{"schema":"vrcforge.agent.handoff.v3","nodes":{"secret":"Internal graph"}}'},
            {"id": "provisional", "type": "compact", "status": "running", "text": "Compressing",
             "detail": "Provisional work must not override the completed handoff."},
        ]
        service = harness.service()
        request = {**trusted_context(), "mode": "overview", "chatId": "offscreen"}
        overview = service.read_conversation(request)
        self.assertEqual(overview["latestHumanHandoff"]["source"], "compaction_handoff")
        self.assertEqual(overview["latestHumanHandoff"]["text"], raw)
        self.assertEqual(overview["latestHumanHandoff"]["offset"], 2)
        self.assertNotIn("Internal graph", str(overview))

    def test_followup_task_waits_for_the_busy_target_and_returns_its_own_reply(self):
        harness = Harness()
        harness.busy.add("offscreen")
        service = harness.service()
        result = service.followup_task({**trusted_context(), "chatId": "offscreen", "message": "Continue with this task."})
        self.assertEqual(result["status"], "queued")
        self.assertFalse(result["completed"])
        self.assertEqual(service.process_pending(), 0)
        self.assertEqual(harness.steers, [])
        lookup = {**trusted_context(action_id="lookup"), "chatId": "offscreen", "clientTurnId": result["clientTurnId"]}
        self.assertEqual(service.read_conversation(lookup)["status"], "queued")

        harness.busy.clear()
        restarted = harness.service()
        self.assertEqual(restarted.process_pending(), 1)
        report = restarted.read_conversation(lookup)
        self.assertEqual(report["status"], "completed")
        self.assertEqual(report["reply"]["text"], "Completed in the offscreen target.")
        self.assertEqual(report["sourceChatId"], "source")
        self.assertEqual(report["clientTurnId"], result["clientTurnId"])
        self.assertEqual(restarted.process_pending(), 0)
        self.assertEqual(len(harness.dispatched), 1)
        with self.assertRaises(CrossSessionConversationError):
            restarted.read_conversation({**lookup, **trusted_context(chat_id="another")})

    def test_followup_report_delivery_is_separate_from_target_task_completion(self):
        harness = Harness()
        service = harness.service()
        queued = service.followup_task({**trusted_context(), "chatId": "offscreen", "message": "Read both files."})
        service._read_runtime_result = lambda *_: {"status": "completed", "response": {
            "status": "completed", "ok": True,
            "plan": {"nextStep": "done", "reply": "Both complete file contents are here.",
                     "task": {"status": "unconfirmed"}},
        }}
        report = service.read_conversation({
            **trusted_context(), "chatId": "offscreen", "clientTurnId": queued["clientTurnId"],
        })
        self.assertEqual(report["status"], "reported")
        self.assertFalse(report["completed"])
        self.assertTrue(report["replyDelivered"])
        self.assertEqual(report["executionStatus"], "completed")
        self.assertEqual(report["taskStatus"], "unconfirmed")
        self.assertEqual(report["reply"]["text"], "Both complete file contents are here.")

        from agent_tool_result_contract import normalize_agent_tool_result

        task = AgentTaskLoop("Obtain the other session's report.")
        for key, tool, receipt in (("launch", "vrcforge_followup_task", queued),
                                   ("report", "vrcforge_read_conversation", report)):
            task.record_action(kind="skill", tool=tool, arguments={}, raw_result=receipt, action_id=key,
                               outcome=normalize_agent_tool_result(receipt, fallback_summary="", write=False))
        actions = {row["actionId"]: row for row in task.snapshot()["actions"]}
        self.assertEqual(actions["launch"]["status"], "completed")
        self.assertEqual(actions["launch"]["runtimeStatus"], "completed")
        self.assertEqual(actions["launch"]["targetTaskStatus"], "unconfirmed")
        self.assertEqual(actions["report"]["status"], "completed")
        self.assertEqual(task.gate_terminal({"nextStep": "done", "reply": "Received."})["nextStep"], "done")

        recovered = Harness()
        recovery_service = recovered.service()
        saved = recovery_service.followup_task({
            **trusted_context(), "chatId": "offscreen", "message": "Read both files.",
        })
        recovery_service._read_runtime_result = lambda *_: {}
        recovered.chats["offscreen"]["items"].append({
            "id": f"runtime-reply-{saved['clientTurnId']}", "type": "agent",
            "response": {"sessionId": "offscreen-session", "clientTurnId": saved["clientTurnId"],
                         "ok": True, "plan": {"nextStep": "done", "reply": "Recovered report.",
                                               "task": {"status": "unconfirmed"}}},
        })
        restored = recovery_service.read_conversation({
            **trusted_context(), "chatId": "offscreen", "clientTurnId": saved["clientTurnId"],
        })
        self.assertEqual(restored["status"], "reported")
        self.assertTrue(restored["replyDelivered"])
        self.assertEqual(restored["reply"]["text"], "Recovered report.")

    def test_followup_blocker_report_is_terminal_but_waiting_tool_is_not(self):
        harness = Harness()
        service = harness.service()
        queued = service.followup_task({**trusted_context(), "chatId": "offscreen", "message": "Read both files."})
        request = {**trusted_context(), "chatId": "offscreen", "clientTurnId": queued["clientTurnId"]}
        service._read_runtime_result = lambda *_: {"status": "waiting_user", "response": {
            "status": "waiting_user", "ok": True,
            "plan": {"nextStep": "paused", "reply": "The required second file is missing.",
                     "task": {"status": "blocked"}},
        }}
        blocked = service.read_conversation(request)
        self.assertEqual(blocked["status"], "paused")
        self.assertFalse(blocked["completed"])
        self.assertTrue(blocked["replyDelivered"])
        self.assertEqual(blocked["taskStatus"], "blocked")

        service._read_runtime_result = lambda *_: {"status": "running", "response": {
            "status": "running", "ok": True,
            "plan": {"nextStep": "waiting_for_tool", "reply": "A tool is still running.",
                     "task": {"status": "running"}},
        }}
        waiting = service.read_conversation(request)
        self.assertEqual(waiting["status"], "running")
        self.assertFalse(waiting.get("replyDelivered", False))

        service._read_runtime_result = lambda *_: {"status": "waiting_user", "response": {
            "status": "waiting_user", "ok": True,
            "plan": {"nextStep": "needs_user_action", "reply": "Question is awaiting the user.",
                     "completionGate": {"status": "pending", "reason": "question_pending"},
                     "publicMessages": [{"phase": "commentary", "text": "Question is awaiting the user."}],
                     "task": {"status": "needs_user_action"}},
        }}
        question = service.read_conversation(request)
        self.assertEqual(question["status"], "needs_user_action")
        self.assertFalse(question.get("replyDelivered", False))
        service._read_runtime_result = lambda *_: {"status": "waiting_user", "response": {
            "ok": True, "plan": {"nextStep": "needs_user_action", "reply": "Choose one option.",
                                 "completionGate": {"status": "pending", "reason": "question_pending"}},
        }}
        self.assertFalse(service.read_conversation(request).get("replyDelivered", False))

    def test_followup_task_queues_when_active_turn_ends_before_delivery(self):
        harness = Harness()
        route = {"provider": "custom", "model": "worker"}
        harness.chats["offscreen"].update(agentMode="orchestrator", subAgentRoute=route)
        harness.busy.add("offscreen")
        harness.accept_steer = False
        service = harness.service()
        service.followup_task({**trusted_context(), "chatId": "offscreen", "message": "Run after the active turn."})
        self.assertEqual(harness.queue[0]["status"], "pending")
        self.assertEqual(harness.queue[0].get("subAgentRoute"), route)
        self.assertEqual(service.process_pending(), 0)

        harness.busy.clear()
        service.notify_runtime_available()
        self.assertEqual(service.process_pending(), 1)
        self.assertEqual(len(harness.dispatched), 1)
        self.assertEqual(harness.dispatched[0]["agentMode"], "orchestrator")
        self.assertEqual(harness.dispatched[0]["subAgentRoute"], route)

    def test_exact_followup_read_after_frontend_persists_the_runtime_turn_id(self):
        harness = Harness()
        service = harness.service()
        receipt = service.followup_task({
            **trusted_context(), "chatId": "offscreen", "message": "Check the fixture.",
        })
        client_turn_id = receipt["clientTurnId"]
        items = harness.chats["offscreen"]["items"]
        items[-1].update(queuedFrom=False, composerQueued=False)
        harness.queue[0]["status"] = "acked"
        from agent_tool_result_contract import normalize_agent_tool_result
        absent = service.read_conversation({**trusted_context(), "chatId": "offscreen", "clientTurnId": client_turn_id})
        self.assertEqual(absent["status"], "result_unavailable")
        self.assertEqual(normalize_agent_tool_result(absent, fallback_summary="", write=False)["status"], "failed")
        for turn_id, client_id, session_id, text in [
            ("actual-runtime-turn", client_turn_id, "offscreen-session", "Exact answer."),
            ("old-session-turn", client_turn_id, "old-session", "Old branch."),
            ("unrelated-runtime-turn", "other-client-turn", "offscreen-session", "Unrelated answer."),
        ]:
            items.append({"id": turn_id, "type": "agent", "response": {
                "turnId": turn_id, "clientTurnId": client_id, "sessionId": session_id,
                "ok": True, "plan": {"nextStep": "done", "reply": text},
            }})
        lookup = {**trusted_context(), "chatId": "offscreen", "clientTurnId": client_turn_id}
        result = harness.service().read_conversation(lookup)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["reply"]["text"], "Exact answer.")
        with self.assertRaises(CrossSessionConversationError):
            harness.service().read_conversation({**lookup, **trusted_context(chat_id="another")})

    def _assert_dispatch_failure_pauses_queue_and_marks_chat_retryable(self, status_after_dispatch):
        harness = Harness()
        service = harness.service()
        params = {**trusted_context(), "chatId": "offscreen", "message": "Retry this task."}
        service.followup_task(params)
        attempts = []

        def rejected(_params):
            attempts.append(1)
            harness.queue[0]["status"] = status_after_dispatch
            raise RuntimeError("temporary runtime admission rejection")

        service._dispatch_runtime = rejected
        self.assertEqual(service.process_pending(), 0)
        self.assertEqual(attempts, [1])
        self.assertEqual(harness.queue[0]["status"], "paused")
        forwarded = harness.chats["offscreen"]["items"][-1]
        self.assertEqual(forwarded["queueStatus"], "paused")
        self.assertTrue(forwarded["queuedFrom"])
        self.assertEqual(forwarded["queueEnvelope"]["queueId"], harness.queue[0]["queueId"])
        retry = service.followup_task(params)
        self.assertEqual(retry["status"], "paused", retry)

    def test_pending_dispatch_failure_pauses_queue_and_marks_chat_retryable(self):
        self._assert_dispatch_failure_pauses_queue_and_marks_chat_retryable("pending")

    def test_already_paused_admission_failure_marks_chat_retryable(self):
        self._assert_dispatch_failure_pauses_queue_and_marks_chat_retryable("paused")

    def test_failed_followup_queue_admission_is_retried_without_duplicate_item(self):
        harness = Harness()
        service = harness.service()
        params = {**trusted_context(), "chatId": "offscreen", "message": "Queue this once."}
        original_enqueue = service._enqueue_followup

        def fail_admission(_params):
            raise RuntimeError("temporary durable queue failure")

        service._enqueue_followup = fail_admission
        with self.assertRaisesRegex(RuntimeError, "temporary durable queue failure"):
            service.followup_task(params)
        saved_items = copy.deepcopy(harness.chats["offscreen"]["items"])
        self.assertEqual(len(saved_items), 2)
        self.assertEqual(harness.queue, [])

        service._enqueue_followup = original_enqueue
        retry = service.followup_task(params)
        self.assertTrue(retry["ok"], retry)
        self.assertEqual(retry["status"], "queued", retry)
        self.assertTrue(retry["deduped"])
        self.assertEqual(len(harness.queue), 1)
        self.assertEqual(harness.chats["offscreen"]["items"], saved_items)

    def test_duplicate_tool_action_is_idempotent(self):
        harness = Harness()
        service = harness.service()
        first = service.followup_task({**trusted_context(), "chatId": "offscreen", "message": "One message."})
        second = service.followup_task({**trusted_context(), "chatId": "offscreen", "message": "One message."})
        self.assertEqual(second["clientTurnId"], first["clientTurnId"])
        self.assertTrue(second["deduped"])
        self.assertEqual(len(harness.queue), 1)

    def test_target_outside_trusted_project_is_rejected(self):
        service = Harness().service()
        with self.assertRaisesRegex(CrossSessionConversationError, "trusted project scope"):
            service.read_conversation({**trusted_context(), "chatId": "foreign"})


if __name__ == "__main__":
    unittest.main()
