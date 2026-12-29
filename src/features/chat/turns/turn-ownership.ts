import { asRecord } from "../../../lib/runtime-parsing";
import { questionBelongsToRuntimeScope, type RuntimeScope } from "../../../lib/runtime-scope";
import type { AgentApproval, AgentDesktopAction, AgentQuestion, AgentRuntimeRun, AgentRuntimeResponse } from "../../../lib/api/types";
import type { AgentRuntimeFollowup } from "../../../lib/api/agent-runtime";
import { AgentTurnDeliveryUnconfirmedError } from "../../../lib/api/http";
import { isUnstartedChat } from "../../../lib/chat-thread";
import { isActiveRuntimeRunStatus } from "../../../lib/runtime-run-status";
import type { ChatThread } from "../../../lib/chat-types";

export function identifyTurnReceipt(
  owner: { sessionId: string; clientTurnId: string; turnId?: string },
  response: AgentRuntimeResponse,
) {
  const responseSessionId = response.sessionId || response.session_id;
  const responseTurnId = response.turnId || response.turn_id;
  if (responseSessionId !== owner.sessionId || response.clientTurnId !== owner.clientTurnId
    || (response.session_id && response.session_id !== owner.sessionId)
    || !responseTurnId || (response.turn_id && response.turn_id !== responseTurnId)
    || (owner.turnId && owner.turnId !== responseTurnId)) {
    throw new AgentTurnDeliveryUnconfirmedError("Agent turn response identity did not match the active request.");
  }
  return { responseSessionId, responseTurnId };
}

/** Queue lanes may contain a chat id or an older runtime session id. */
export function resolveFollowupRestoreOwner(
  entry: AgentRuntimeFollowup,
  chats: ChatThread[],
  existingChatId?: string,
): { chat?: ChatThread; staleChat?: ChatThread; allowFallback: boolean } {
  const laneOwner = chats.find((chat) => chat.id === entry.sessionId)
    || chats.find((chat) => chat.id === existingChatId);
  if (laneOwner) return followsChatSession(laneOwner, entry.runtimeSessionId)
    ? { chat: laneOwner, allowFallback: false }
    : { staleChat: laneOwner, allowFallback: false };
  const ownsTurn = (chat: ChatThread, cid: string) => chat.items.some((item) =>
    ((item.type === "user" || item.type === "streaming") && (item.clientTurnId === cid || item.id === `user-${cid}`))
    || (item.type === "agent" && item.response.clientTurnId === cid));
  const runtimeSession = entry.runtimeSessionId || entry.sessionId;
  const sessionOwners = chats.filter((chat) => chat.sessionId === runtimeSession);
  const exactInputOwners = sessionOwners.filter((chat) => ownsTurn(chat, entry.clientTurnId));
  if (exactInputOwners.length === 1) return { chat: exactInputOwners[0], allowFallback: false };
  const targetOwners = entry.targetClientTurnId
    ? sessionOwners.filter((chat) => ownsTurn(chat, entry.targetClientTurnId!)) : [];
  if (targetOwners.length === 1) return { chat: targetOwners[0], allowFallback: false };
  if (sessionOwners.length === 1) return { chat: sessionOwners[0], allowFallback: false };
  return { allowFallback: !sessionOwners.length && !entry.runtimeSessionId && !entry.targetClientTurnId
    && !entry.questionId && entry.continuationSource !== "question_answered"
    && !entry.clientTurnId.startsWith("question-answer:") };
}

export function followsChatSession(chat: ChatThread, queuedSessionId?: string): boolean {
  return !queuedSessionId || queuedSessionId === chat.sessionId || isUnstartedChat(chat);
}

export function questionHoldsFollowups(question: AgentQuestion): boolean {
  const continuation = question.runtimeContinuation;
  const status = continuation?.status || question.runtimeContinuationStatus || "";
  if (["running", "claimed", "cancelling"].includes(status)) return true;
  if (status === "queued" && (continuation?.clientTurnId || continuation?.turnId
    || question.runtimeContinuationClientTurnId || question.runtimeContinuationTurnId)) return true;
  // A non-blocking prompt can still request the user's attention while independent work proceeds.
  return question.status === "pending" && question.blocking !== false;
}

type TurnWork = RuntimeScope & {
  chatId: string;
  agentApprovals: readonly AgentApproval[] | null;
  agentQuestions: readonly AgentQuestion[];
  runtimeRuns: readonly AgentRuntimeRun[];
  activeDesktopActions: readonly AgentDesktopAction[];
  hasRunningChild: (chatId: string, sessionId: string) => boolean;
};

export function hasUnresolvedTurnWork({
  chatId, sessionId: targetSessionId, projectRoot, agentApprovals, agentQuestions,
  runtimeRuns, activeDesktopActions, hasRunningChild,
}: TurnWork, allowPendingApproval = false): boolean {
  const runtimeScope = { sessionId: targetSessionId, projectRoot };
  const matchesOwner = (record: Record<string, unknown> | null) =>
    (Boolean(chatId) && (record?.chatId === chatId || record?.chat_id === chatId))
    || (Boolean(targetSessionId) && (record?.sessionId === targetSessionId || record?.session_id === targetSessionId));
  const owns = (item: unknown) => {
    const record = asRecord(item);
    return matchesOwner(record) || matchesOwner(asRecord(record?.taskContext ?? record?.task_context));
  };
  if ((agentApprovals ?? []).some((item) => (
    item.status === "approved" || item.status === "applying" || (!allowPendingApproval && item.status === "pending")
  ) && owns(item))) return true;
  if (agentQuestions.some((item) => item.status === "pending"
    && questionBelongsToRuntimeScope(item, runtimeScope, { requireSession: true })
    && owns(item))) return true;
  if (runtimeRuns.some(item => !item.dispatchStopped && !item.completedAt && isActiveRuntimeRunStatus(item.status) && owns(item))) return true;
  if (activeDesktopActions.some(owns)) return true;
  return hasRunningChild(chatId, targetSessionId);
}
