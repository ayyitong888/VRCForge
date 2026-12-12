import type { AgentRuntimeResponse } from "../../../lib/api/types";
import type { AgentRuntimeFollowup } from "../../../lib/api/agent-runtime";
import { AgentTurnDeliveryUnconfirmedError } from "../../../lib/api/http";
import { isUnstartedChat } from "../../../lib/chat-thread";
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
