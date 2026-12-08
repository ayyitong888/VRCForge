"""Telegram's authenticated entry into question, turn and chat workflows."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from agent_question_service import AgentQuestionServiceError
from backend.application.questions import QuestionAnswers
from backend.sessions import transcripts
from backend.tools.contracts import AgentGatewayError
from channel_dashboard_integration import DashboardChannelApprovals, DashboardChannelPermissions
from channel_dashboard_session_controls import compact_chat, has_unresolved_state, model_catalog
from channel_project_selection import bind_channel_project_selection
from dashboard_api_models import AgentApprovalScopeRequest, AgentQuestionAnswerRequest, AgentRuntimeMessageRequest, ChatTranscriptsRequest, ConnectionRequest
from telegram_bot_questions import TelegramQuestionError


if TYPE_CHECKING:
    from backend.application.approvals import ApprovalDecisions
    from backend.approval.transactions import AgentApprovalTransactionService
    from backend.providers.configuration_service import ProviderConfigurationService
    from backend.providers.model_catalog_service import ProviderModelCatalogService
    from telegram_bot_settings import TelegramSettings


def approval_port(transactions: AgentApprovalTransactionService, decisions: ApprovalDecisions) -> DashboardChannelApprovals:
    def scope(project: str) -> AgentApprovalScopeRequest:
        return AgentApprovalScopeRequest(expectedProjectRoot=project, globalOnly=not bool(project))

    return DashboardChannelApprovals(
        list_pending=lambda project: transactions.list_approvals(
            include_expired=False, project_root=project, global_only=not bool(project),
        ),
        approve=lambda approval_id, project: decisions.approve(approval_id, scope(project)),
        reject=lambda approval_id, project: decisions.reject(approval_id, scope(project)),
    )


def permission_port(settings) -> DashboardChannelPermissions:
    return DashboardChannelPermissions(
        read=settings.permissions.permission_state,
        update=lambda mode: settings.update_agentic_app_permission(mode, acknowledge_roslyn_risk=mode == "roslyn_full_auto"),
    )


def monitor_unity_status(read_status, project: str) -> dict[str, Any]:
    return read_status(project_root=Path(project))


@dataclass
class TelegramActions:
    settings: TelegramSettings
    answers: QuestionAnswers
    approvals: DashboardChannelApprovals
    broadcast: Callable[[str, Any], None]
    execute: Callable[..., Awaitable[dict[str, Any]]]
    configuration: ProviderConfigurationService
    catalog: ProviderModelCatalogService
    load_settings: Callable[..., Any]
    request_plan: Callable[..., Any]
    provider_requires_key: Callable[..., bool]
    compact_context: Callable[..., Any]

    def chat_snapshot(self) -> dict[str, Any]:
        projects = self.settings.projection()["projects"]
        snapshot = transcripts.read_full_snapshot(projects)
        if snapshot.get("writeBlocked"):
            raise ValueError("chat_store_recovery_required")
        return {**snapshot, "sourceRevisions": snapshot.get("sources", [])}

    async def pending_questions(self, *, project: str, session: str) -> dict:
        return await asyncio.to_thread(self.answers.questions.list,
            project_root=project, session_id=session, include_answered=False, limit=50)

    async def lookup_question(self, question_id: str, *, project: str, session: str) -> dict | None:
        try:
            return await asyncio.to_thread(self.answers.questions.get_scoped,
                question_id, project_root=project, session_id=session)
        except AgentQuestionServiceError as exc:
            if exc.status_code == 404:
                return None
            raise TelegramQuestionError("question_scope_unavailable") from exc

    async def answer_question(self, question_id: str, params: dict) -> dict:
        try:
            return await self.answers.answer(question_id, AgentQuestionAnswerRequest(**params))
        except (AgentQuestionServiceError, AgentGatewayError) as exc:
            raise TelegramQuestionError("question_answer_unavailable") from exc

    def save_chats(self, chats: list, revisions: list) -> dict:
        result = transcripts.write_chat_transcripts_storage(ChatTranscriptsRequest(chats=chats, sourceRevisions=revisions))
        self.broadcast("chatStorageChanged", {"source": "telegram"})
        return result

    async def runtime_message(self, params: dict) -> dict:
        # The authenticated channel composition owns this capability for one turn.
        # asyncio.to_thread preserves it without a global flag or a model-supplied field.
        with bind_channel_project_selection():
            return await self.execute(AgentRuntimeMessageRequest(**params), human_user_message=True)

    async def model_catalog(self, _project_root: str) -> list[dict[str, Any]]:
        return await model_catalog(configuration=self.configuration, catalog=self.catalog)

    async def compact_chat(self, chat: dict[str, Any], project_root: str, instructions: str) -> dict[str, Any]:
        return await compact_chat(chat=chat, project_root=project_root, instructions=instructions,
            configuration=self.configuration, load_settings=self.load_settings,
            connection_request=ConnectionRequest,
            request_plan=self.request_plan, provider_requires_key=self.provider_requires_key,
            compact_context=self.compact_context)

    async def session_unresolved(self, chat: dict[str, Any], project_root: str) -> bool:
        return await has_unresolved_state(chat=chat, project_root=project_root,
            approval_port=self.approvals, list_questions=self.answers.questions.list)
