import { runtimeActivityOwner } from "../../../hooks/use-runtime-turn-activity";
import type { useRuntimeWorkspace } from "../../../hooks/use-runtime-workspace";
import { questionContinuationCancelTarget, questionContinuationStatus } from "../../../hooks/use-runtime-turn-continuation";
import { requestAgentRunCancel, type AgentQuestion } from "../../../lib/api";
import type { ChatThread } from "../../../lib/chat-types";
import { finalizeInterruptedStreamingTurn } from "../../../lib/chat-streaming";
import { isExternalRuntimeStream, markRuntimeStreamStopping } from "../../../lib/runtime-stream-owner";

export function createObservedTurnStop({
  endpoint, chats, updateChat, patchRuntimeRun, refreshRuntimeRuns, loadSubAgents, reportFailure, cancelQueuedTurns,
}: {
  endpoint: string;
  chats: ChatThread[];
  updateChat: (chatId: string, change: (chat: ChatThread) => ChatThread) => void;
  patchRuntimeRun: ReturnType<typeof useRuntimeWorkspace>["patchRuntimeRun"];
  refreshRuntimeRuns: (includeEvents: boolean) => void;
  loadSubAgents: (includeEvents: boolean) => void;
  reportFailure: (cause: unknown) => void;
  cancelQueuedTurns: (chatId: string) => Promise<void>;
}) {
  return async function stopObservedRuntimeTurn(
    target: { sessionId?: string; clientTurnId?: string; turnId?: string },
    reason: string,
  ): Promise<{
    ok: boolean;
    dispatchStopped?: boolean;
    alreadyTerminal?: boolean;
    status?: string;
    turnId?: string;
    unityWriteMayHaveExecuted?: boolean;
  }> {
    const { sessionId, clientTurnId, turnId } = target;
    const owner = sessionId && clientTurnId ? runtimeActivityOwner(chats, { sessionId, clientTurnId, turnId }) : undefined;
    if (owner?.items.some((item) => item.type === "streaming" && item.clientTurnId === clientTurnId && item.stopRequested)) {
      return { ok: false };
    }
    if (owner && clientTurnId) {
      updateChat(owner.id, (chat) => markRuntimeStreamStopping(chat, clientTurnId, true));
      void cancelQueuedTurns(owner.id);
    }
    let result: Awaited<ReturnType<typeof requestAgentRunCancel>>;
    try {
      result = await requestAgentRunCancel(endpoint, { sessionId, clientTurnId, turnId, reason });
      if (!result.ok) throw new Error(result.status || "Agent cancellation was not accepted.");
    } catch (cause) {
      if (owner && clientTurnId) updateChat(owner.id, (chat) => markRuntimeStreamStopping(chat, clientTurnId, false));
      reportFailure(cause);
      return { ok: false };
    }
    const resolvedSessionId = result.sessionId || sessionId;
    const resolvedTurnId = result.turnId || turnId || result.event?.turnId;
    const resolvedClientTurnId = result.clientTurnId || clientTurnId;
    const dispatchStopped = Boolean(result.dispatchStopped || result.alreadyTerminal);
    const writeExecuted = result.unityWriteMayHaveExecuted === true;
    if (dispatchStopped) {
      if (resolvedSessionId && (resolvedTurnId || resolvedClientTurnId)) {
        patchRuntimeRun({
          sessionId: resolvedSessionId,
          turnId: resolvedTurnId,
          clientTurnId: resolvedClientTurnId,
          status: result.status === "interrupted" || result.alreadyTerminal && result.status ? result.status : "cancel_requested",
          dispatchStopped: true,
          unityWriteMayHaveExecuted: writeExecuted,
          waitingForStep: result.waitingForStep,
        });
      }
      if (owner && resolvedClientTurnId) {
        updateChat(owner.id, (chat) => {
          const stream = chat.items.find((item) => isExternalRuntimeStream(item)
            && item.clientTurnId === resolvedClientTurnId
            && (!resolvedTurnId || !item.turnId || item.turnId === resolvedTurnId));
          if (stream && stream.type === "streaming") {
            const startedAtMs = stream.createdAt ? Date.parse(stream.createdAt) : NaN;
            const elapsedSeconds = Number.isFinite(startedAtMs)
              ? Math.max(0, Math.round((Date.now() - startedAtMs) / 1000) || 0)
              : 0;
            const stopped = finalizeInterruptedStreamingTurn(
              { ...stream, turnId: resolvedTurnId || stream.turnId },
              {
                sessionId: resolvedSessionId || owner.sessionId,
                elapsedSeconds,
                cancelledText: "",
                stopAcknowledgement: { unityWriteMayHaveExecuted: writeExecuted },
              },
            );
            return { ...chat, items: chat.items.map((item) => item === stream ? stopped : item) };
          }
          let changed = false;
          const items = chat.items.map((item) => {
            if (item.type !== "agent" || item.response.dispatchStopped) return item;
            const itemTurnId = item.response.turnId || item.response.turn_id;
            if (item.response.clientTurnId !== resolvedClientTurnId
              || (resolvedTurnId && itemTurnId && itemTurnId !== resolvedTurnId)) {
              return item;
            }
            changed = true;
            const response = result.status === "interrupted" ? {
              ...item.response,
              status: "interrupted",
              plan: { ...item.response.plan, nextStep: "interrupted", businessStatus: undefined,
                completionGate: { status: "interrupted", reason: "interrupted" },
                taskCompletion: { ...item.response.plan.taskCompletion, status: "interrupted" } },
              unityWriteMayHaveExecuted: writeExecuted,
              dispatchStopped: true,
            } : { ...item.response, dispatchStopped: true };
            return { ...item, response };
          });
          return changed ? { ...chat, items } : chat;
        });
      }
    }
    if (!result.waitingForStep) void refreshRuntimeRuns(false);
    if (result.cancelledSubAgentTaskIds?.length) void loadSubAgents(false);
    return {
      ok: true,
      dispatchStopped,
      alreadyTerminal: result.alreadyTerminal,
      status: result.status,
      turnId: resolvedTurnId,
      unityWriteMayHaveExecuted: writeExecuted,
    };
  };
}

export function createQuestionContinuationStop(
  stopObservedRuntimeTurn: ReturnType<typeof createObservedTurnStop>,
  updateAgentQuestionContinuation: ReturnType<typeof useRuntimeWorkspace>["updateAgentQuestionContinuation"],
) {
  return async function stopRuntimeQuestionContinuation(question: AgentQuestion) {
    const continuation = question.runtimeContinuation;
    if (!continuation || !["queued", "running"].includes(String(continuation.status || "").toLowerCase())) return;
    const target = questionContinuationCancelTarget(question);
    if (!target) return;
    const previousStatus = String(question.runtimeContinuationStatus || continuation.status || "").toLowerCase();
    updateAgentQuestionContinuation(question.questionId, {
      status: "cancelling",
      turnId: target.turnId,
      clientTurnId: target.clientTurnId,
    });
    const result = await stopObservedRuntimeTurn(target, "user_stop_question_continuation");
    if (!result.ok) {
      if (previousStatus) {
        updateAgentQuestionContinuation(question.questionId, {
          status: previousStatus,
          turnId: target.turnId,
          clientTurnId: target.clientTurnId,
        });
      }
      return;
    }
    if (result.dispatchStopped || result.alreadyTerminal) {
      const settledStatus = result.alreadyTerminal && result.status
        ? questionContinuationStatus(String(result.status).toLowerCase())
        : "cancelled";
      updateAgentQuestionContinuation(question.questionId, {
        status: settledStatus,
        turnId: result.turnId || target.turnId,
        clientTurnId: target.clientTurnId,
      });
    }
  };
}
