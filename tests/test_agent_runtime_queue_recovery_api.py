import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from backend.host import composition
from backend.host.gateway import AgentGateway


class AgentRuntimeQueueRecoveryApiTests(unittest.TestCase):
    def test_steer_rejects_wrong_chat_for_active_session_turn(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gateway = AgentGateway(Path(tmp) / "config.json", Path(tmp) / "audit")
            gateway.runtime_sessions.begin_turn(
                session_id="session", turn_id="running-turn", client_turn_id="active-input", chat_id="owner-chat",
            )
            original_gateway = composition.AGENT_GATEWAY
            composition.AGENT_GATEWAY = gateway
            self.enterContext(patch.object(composition, "RUNTIME_QUEUE_PORT", gateway.turns.steering))
            try:
                with TestClient(composition.app) as client:
                    response = client.post("/api/app/agent/runs/queue", json={
                        "sessionId": "session", "chatId": "other-chat", "laneId": "other-chat",
                        "clientTurnId": "steer-input", "targetClientTurnId": "active-input", "message": "wrong owner",
                    })
                self.assertEqual(response.status_code, 200, response.text)
                self.assertFalse(response.json()["accepted"])
                self.assertEqual(response.json()["reason"], "chat_mismatch")
                self.assertEqual(gateway.turns.steering.list_runtime_followups(session_id="other-chat"), [])
            finally:
                composition.AGENT_GATEWAY = original_gateway

    def test_plain_queue_promotes_same_input_to_live_turn_only_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gateway = AgentGateway(Path(tmp) / "config.json", Path(tmp) / "audit")
            gateway.runtime_sessions.begin_turn(
                session_id="session", turn_id="running-turn", client_turn_id="active-input", chat_id="chat",
            )
            self.enterContext(patch.object(composition, "RUNTIME_QUEUE_PORT", gateway.turns.steering))
            path = "/api/app/agent/runs/queue"
            body = {"sessionId": "session", "chatId": "chat", "laneId": "chat",
                    "clientTurnId": "original-client-id", "message": "user instruction"}
            with TestClient(composition.app) as client:
                queued = client.post(path, json=body).json()
                self.assertEqual(queued["mode"], "followup")
                steer = {**body, "targetClientTurnId": "active-input"}
                promoted = client.post(path, json=steer).json()
                self.assertEqual(promoted["mode"], "steer", promoted)
                self.assertEqual(promoted["queueId"], queued["queueId"])
                self.assertEqual(promoted["sequence"], queued["sequence"])
                self.assertTrue(client.post(path, json=steer).json()["deduped"])
            [received] = gateway.runtime_sessions.drain_steer(session_id="session", client_turn_id="active-input")
            self.assertEqual(received["inputId"], body["clientTurnId"])
            self.assertEqual(received["message"], body["message"])
            self.assertEqual(gateway.turns.steering.list_runtime_followups(session_id="chat"), [])

    def test_ended_target_keeps_existing_queue_row_without_duplicate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gateway = AgentGateway(Path(tmp) / "config.json", Path(tmp) / "audit")
            gateway.runtime_sessions.begin_turn(
                session_id="session", turn_id="running-turn", client_turn_id="active-input", chat_id="chat",
            )
            queued = gateway.turns.steering._runtime_followup_queue.enqueue(
                session_id="chat", client_turn_id="same-input", target_client_turn_id="active-input",
                message="preserve while target ends", envelope={"chatId": "chat", "runtimeSessionId": "session"},
            )
            gateway.runtime_sessions.finish_turn(session_id="session", turn_id="running-turn", client_turn_id="active-input")
            original_gateway = composition.AGENT_GATEWAY
            composition.AGENT_GATEWAY = gateway
            self.enterContext(patch.object(composition, "RUNTIME_QUEUE_PORT", gateway.turns.steering))
            try:
                with TestClient(composition.app) as client:
                    response = client.post("/api/app/agent/runs/queue", json={
                        "sessionId": "session", "chatId": "chat", "laneId": "chat",
                        "clientTurnId": "same-input", "targetClientTurnId": "active-input",
                        "message": "preserve while target ends",
                    })
                self.assertEqual(response.status_code, 200, response.text)
                self.assertTrue(response.json()["accepted"], response.text)
                self.assertEqual(response.json()["mode"], "followup")
                self.assertEqual(response.json()["queueId"], queued["queueId"])
                [row] = gateway.turns.steering.list_runtime_followups(session_id="chat")
                self.assertEqual(row["queueId"], queued["queueId"])
                self.assertEqual(row["status"], "pending")
            finally:
                composition.AGENT_GATEWAY = original_gateway

    def test_steer_delivers_quote_image_and_file_to_exact_active_turn(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gateway = AgentGateway(Path(tmp) / "config.json", Path(tmp) / "audit")
            gateway.runtime_sessions.begin_turn(
                session_id="session", turn_id="running-turn", client_turn_id="active-input", chat_id="chat",
            )
            original_gateway = composition.AGENT_GATEWAY
            composition.AGENT_GATEWAY = gateway
            self.enterContext(patch.object(composition, "RUNTIME_QUEUE_PORT", gateway.turns.steering))
            try:
                attachments = [
                    {"id": "selection", "name": "Selected text", "type": "text/plain",
                     "payloadKind": "text", "text": "执行前会创建检查点。"},
                    {"id": "image", "name": "layout.png", "type": "image/png",
                     "payloadKind": "data_url", "dataUrl": "data:image/png;base64,AAAA"},
                    {"id": "file", "name": "materials.zip", "type": "application/zip",
                     "payloadKind": "vault_file", "payloadHash": "a" * 64},
                    {"id": "att-filename-collision", "name": "Selected text", "payloadKind": "metadata"},
                    *({"id": f"file-{i}", "name": f"file-{i}.bin", "payloadKind": "metadata"} for i in range(7)),
                    *({"id": f"selection-{i}", "name": "Selected text", "payloadKind": "text",
                       "text": f"quote {i}"} for i in range(4)),
                ]
                with TestClient(composition.app) as client:
                    response = client.post("/api/app/agent/runs/queue", json={
                        "sessionId": "session", "chatId": "chat", "laneId": "chat", "clientTurnId": "steer-input",
                        "targetClientTurnId": "active-input", "message": "不用创建", "attachments": attachments,
                    })
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["mode"], "steer")
                [steer] = gateway.runtime_sessions.drain_steer(session_id="session", client_turn_id="active-input")
                self.assertEqual(steer["message"], "不用创建")
                self.assertEqual(steer["attachments"][0]["text"], attachments[0]["text"])
                self.assertEqual(steer["attachments"][1]["dataUrl"], attachments[1]["dataUrl"])
                self.assertEqual(steer["attachments"][2]["payloadHash"], attachments[2]["payloadHash"])
                self.assertEqual([attachment["id"] for attachment in steer["attachments"]],
                                 [attachment["id"] for attachment in attachments])
                self.assertEqual(gateway.turns.steering.list_runtime_followups(session_id="chat"), [])
                with TestClient(composition.app) as client:
                    queued = client.post("/api/app/agent/runs/queue", json={
                        "sessionId": "session", "chatId": "chat", "laneId": "chat", "clientTurnId": "queued-input",
                        "message": "later", "attachments": attachments,
                    })
                self.assertEqual(queued.status_code, 200, queued.text)
                self.assertTrue(queued.json()["accepted"])
                [pending] = gateway.turns.steering.list_runtime_followups(session_id="chat")
                self.assertEqual([attachment["id"] for attachment in pending["attachments"]],
                                 [attachment["id"] for attachment in attachments])
            finally:
                composition.AGENT_GATEWAY = original_gateway

    def test_internal_queue_rejects_oversized_attachment_list_without_dropping_its_tail(self):
        with tempfile.TemporaryDirectory() as tmp:
            gateway = AgentGateway(Path(tmp) / "config.json", Path(tmp) / "audit")
            queue = gateway._runtime_followup_queue
            receipt = queue.enqueue(session_id="session", client_turn_id="input", message="Read all files.",
                                    attachments=[{"name": str(n)} for n in range(queue.MAX_ATTACHMENTS + 1)])
            self.assertEqual(receipt.get("reason"), "attachments_oversize")
            self.assertEqual(queue.list(), [])

    def test_message_endpoints_reject_independent_attachment_overflow(self) -> None:
        files = [{"id": f"file-{i}", "name": f"file-{i}.txt"} for i in range(11)]
        quotes = [{"id": f"selection-{i}", "name": "Selected text", "text": "quote"} for i in range(6)]
        with (
            patch.object(composition.APP_TURNS, "execute", new=AsyncMock(return_value={"ok": True})),
            patch.object(composition, "RUNTIME_QUEUE_PORT"),
            TestClient(composition.app) as client,
        ):
            for path, message in (
                ("/api/app/agent/message", {"message": "demo"}),
                ("/api/app/agent/runs/queue", {"clientTurnId": "demo", "laneId": "demo", "message": "demo"}),
                ("/api/app/agent/questions/nonexistent/answer", {"answer": "demo"}),
            ):
                for attachments, expected in (
                    (files + quotes[:4], "10 file attachments"),
                    (files[:9] + quotes, "5 quoted selections"),
                ):
                    with self.subTest(path=path, expected=expected):
                        response = client.post(path, json={**message, "attachments": attachments})
                        self.assertEqual(response.status_code, 422, response.text)
                        self.assertIn(expected, response.json()["detail"][0]["msg"])

    def test_queue_list_without_lane_returns_recoverable_followups(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gateway = AgentGateway(Path(tmp) / "config.json", Path(tmp) / "audit")
            original_gateway = composition.AGENT_GATEWAY
            composition.AGENT_GATEWAY = gateway
            self.enterContext(patch.object(composition, "RUNTIME_QUEUE_PORT", gateway.turns.steering))
            try:
                with TestClient(composition.app) as client:
                    queued = client.post(
                        "/api/app/agent/runs/queue",
                        json={
                            "sessionId": "runtime-session-recovered",
                            "laneId": "chat-lane-recovered",
                            "clientTurnId": "client-turn-recovered",
                            "message": "recover the pending turn",
                            "provider": "fixture",
                            "providerLabel": "Fixture",
                            "model": "fixture-model",
                        },
                    )
                    self.assertEqual(queued.status_code, 200)
                    self.assertTrue(queued.json()["accepted"])

                    recovered = client.get(
                        "/api/app/agent/runs/queue",
                        params={"includeTerminal": False},
                    )
                self.assertEqual(recovered.status_code, 200)
                items = recovered.json()["items"]
                self.assertEqual(len(items), 1)
                self.assertEqual(items[0]["clientTurnId"], "client-turn-recovered")
                self.assertEqual(items[0]["sessionId"], "chat-lane-recovered")
                self.assertEqual(items[0]["runtimeSessionId"], "runtime-session-recovered")
            finally:
                composition.AGENT_GATEWAY = original_gateway

