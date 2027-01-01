import type { TFunction } from "i18next";
import { ApiError } from "../../../lib/api/http";
import { finalizeCancelledStreamingTurn, finalizeInterruptedStreamingTurn } from "../../../lib/chat-streaming";
import type { ChatThread, ConversationItem } from "../../../lib/chat-types";

// The activity owner reads the original receipt. A lost response never authorizes another send.
export function interruptTurn(
  current: ChatThread, chatSessionId: string, clientTurnId: string, startedAt: number, text: string,
  stopped: { turnId?: string; unityWriteMayHaveExecuted: boolean } | undefined, touchChat: (chat: ChatThread) => ChatThread,
): ChatThread {
  const elapsedSeconds = Math.max(1, Math.round((Date.now() - startedAt) / 1000));
  return current.sessionId !== chatSessionId ? current : ({
    ...touchChat(current),
    items: current.items.map((item) => {
      if (item.type !== "streaming" || item.clientTurnId !== clientTurnId) return item;
      return finalizeInterruptedStreamingTurn({ ...item, turnId: stopped && (stopped.turnId || item.turnId) }, {
        sessionId: chatSessionId,
        cancelledText: text,
        elapsedSeconds,
        stopAcknowledgement: stopped,
      });
    }),
  });
}

export function failTurn(current: ChatThread, {
  chatSessionId, clientTurnId, startedAt, cause, text, runtimeRequestStarted, hideFailure, touchChat, t,
}: {
  chatSessionId: string;
  clientTurnId: string;
  startedAt: number;
  cause: unknown;
  text: string;
  runtimeRequestStarted: boolean;
  hideFailure: boolean;
  touchChat: (chat: ChatThread) => ChatThread;
  t: TFunction;
}): ChatThread {
  const items = current.items.filter((item) => item.type !== "streaming" || item.clientTurnId !== clientTurnId);
  if (hideFailure) return { ...touchChat(current), items };
  const apiFailure = cause instanceof ApiError ? cause : undefined;
  const code = apiFailure?.code || (runtimeRequestStarted ? "request_failed" : "send_not_started");
  const hardError = apiFailure?.failureChannel === "hardError";
  const message = apiFailure?.code
    ? t(`errors.runtime.${code}`, { defaultValue: text })
    : t(runtimeRequestStarted ? "chat.runError" : "chat.sendNotStarted");
  const stream = current.items.find((item): item is Extract<ConversationItem, { type: "streaming" }> =>
    item.type === "streaming" && item.clientTurnId === clientTurnId);
  const finished = finalizeCancelledStreamingTurn(
    stream || { id: clientTurnId, type: "streaming", clientTurnId: clientTurnId, text: "" },
    { sessionId: chatSessionId, cancelledText: "", elapsedSeconds: (Date.now() - startedAt) / 1000 },
  );
  const status = hardError ? "failed" : "blocked";
  return { ...touchChat(current), items: [...items, {
    ...finished,
    id: `request-failed-${clientTurnId}`,
    response: {
      ...finished.response, status,
      plan: {
        ...finished.response.plan, nextStep: status,
        ...(hardError ? { hardError: { code, message } } : { businessStatus: { code, message } }),
      },
    },
  }] };
}
