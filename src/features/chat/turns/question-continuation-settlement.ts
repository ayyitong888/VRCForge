import { useCallback, useRef } from "react";
import type { AgentQuestion } from "../../../lib/api";
import type { ChatThread } from "../../../lib/chat-types";
import { questionContinuationStatus, runtimeContinuationKey, type RuntimeTurnEvent } from "../../../hooks/use-runtime-turn-continuation";

type QuestionContinuation = NonNullable<AgentQuestion["runtimeContinuation"]>;

export function useQuestionContinuationSettlement(
  updateChat: (chatId: string, updater: (chat: ChatThread) => ChatThread) => boolean,
  updateQuestion: (questionId: string, continuation: QuestionContinuation) => void,
  resumePrediction: (event: RuntimeTurnEvent, chatId: string, liveReceipt: boolean) => void,
) {
  const settledKeys = useRef(new Set<string>());
  const onContinuation = useCallback((event: RuntimeTurnEvent, ownerChat: ChatThread, liveReceipt: boolean) => {
    resumePrediction(event, ownerChat.id, liveReceipt);
    if (event.continuationSource !== "question_answered") return;
    const questionId = event.clientTurnId?.match(/:question:([^:]+)(?::feedback:[1-9]\d*)?$/)?.[1];
    const clientTurnId = event.clientTurnId?.trim();
    if (!questionId || !clientTurnId) return;
    settledKeys.current.add(runtimeContinuationKey(ownerChat.sessionId, clientTurnId));
    const streamId = `question-continuation:${clientTurnId}`;
    updateChat(ownerChat.id, (current) => current.sessionId === event.sessionId
      && current.items.some((item) => item.type === "streaming" && item.id === streamId)
      ? { ...current, items: current.items.filter((item) => item.type !== "streaming" || item.id !== streamId) }
      : current);
    const status = questionContinuationStatus(String(event.status || "delivered").toLowerCase(),
      String(event.plan?.nextStep || "").toLowerCase());
    updateQuestion(questionId, {
      status,
      turnId: event.turnId,
      clientTurnId,
      error: status === "failed" ? event.plan?.reply : undefined,
    });
  }, [resumePrediction, updateChat, updateQuestion]);
  return { settledKeys: settledKeys.current, onContinuation };
}
