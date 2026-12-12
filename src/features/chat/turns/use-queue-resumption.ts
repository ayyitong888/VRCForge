import { useEffect, useMemo, useRef } from "react";
import { projectAgentQuestionContinuation, questionContinuationDisplay } from "../../../hooks/use-runtime-turn-continuation";
import type { AgentQuestion, AgentRuntimeRun } from "../../../lib/api";
import type { SubAgentTask } from "../../../lib/api/sub-agents";
import type { ChatThread } from "../../../lib/chat-types";
import { isParentDeliveryPending } from "../../../lib/subagent-merge";
import type { QueuedTurn } from "./turn-types";

// A snapshot can precede the restored queue. Reconcile again when that queue arrives.
export function useFollowupReceipts(
  runtimeRuns: readonly AgentRuntimeRun[],
  queued: readonly QueuedTurn[],
  applyFollowupReceipt: (run: AgentRuntimeRun) => void,
) {
  const applyFollowupReceiptRef = useRef(applyFollowupReceipt);
  applyFollowupReceiptRef.current = applyFollowupReceipt;
  useEffect(() => {
    for (const run of runtimeRuns) applyFollowupReceiptRef.current(run);
  }, [runtimeRuns, queued]);
}

export function useQueueResumption({
  queued, chats, agentQuestions, runtimeRuns, tasks, resumeQueuedTurns,
}: {
  queued: readonly QueuedTurn[];
  chats: readonly Pick<ChatThread, "id" | "sessionId">[];
  agentQuestions: readonly AgentQuestion[];
  runtimeRuns: AgentRuntimeRun[];
  tasks?: readonly SubAgentTask[];
  resumeQueuedTurns: (manual: boolean, chatId: string) => Promise<void>;
}) {
  const pendingParentWorkSessionIds = useMemo(() => new Set([
    ...(tasks || []).flatMap((task) => (
      task.parentSessionId && isParentDeliveryPending(task) ? [task.parentSessionId] : []
    )),
    ...agentQuestions.flatMap((question) => {
      const projected = projectAgentQuestionContinuation(question, runtimeRuns);
      const status = questionContinuationDisplay(projected);
      const questionSessionId = projected.runtimeContinuation?.sessionId || projected.sessionId || "";
      return questionSessionId && status !== "settled" ? [questionSessionId] : [];
    }),
  ]), [agentQuestions, runtimeRuns, tasks]);
  const previousPendingParentWorkSessionIdsRef = useRef(new Set<string>());
  useEffect(() => {
    const previous = previousPendingParentWorkSessionIdsRef.current;
    previousPendingParentWorkSessionIdsRef.current = pendingParentWorkSessionIds;
    if (!previous.size) return;
    const owners = new Set<string>();
    for (const turn of queued) {
      if (!turn.chatId || turn.staleBranch) continue;
      const sessionId = turn.sessionId || chats.find(chat => chat.id === turn.chatId)?.sessionId;
      if (sessionId && previous.has(sessionId) && !pendingParentWorkSessionIds.has(sessionId)) owners.add(turn.chatId);
    }
    for (const chatId of owners) void resumeQueuedTurns(false, chatId);
  }, [chats, queued, pendingParentWorkSessionIds, resumeQueuedTurns]);
  return pendingParentWorkSessionIds;
}
