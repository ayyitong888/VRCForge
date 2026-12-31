import { listen } from "@tauri-apps/api/event";
import { useLayoutEffect, useRef } from "react";
import type { RuntimeTurnEvent } from "../hooks/use-runtime-turn-continuation";
import type { useRuntimeWorkspace } from "../hooks/use-runtime-workspace";
import type { AgentQuestion, AppBootstrap, DoctorUnityReadiness } from "../lib/api";
import type { AgentRuntimeDeltaEvent } from "../lib/chat-streaming";

type ConnectionComponent = AppBootstrap["health"]["components"][string];
type BackendEventMessage = { type?: string; originId?: string; payload?: unknown };

type DesktopEventActions = {
  updateAgentConnection(component: ConnectionComponent): void;
  applyRuntimeDelta(delta: AgentRuntimeDeltaEvent): boolean | undefined;
  applyQuestionRuntimeDelta(delta: AgentRuntimeDeltaEvent): void;
  applyExternalRuntimeDelta(delta: AgentRuntimeDeltaEvent): void;
  applyFollowupReceipt(receipt: RuntimeTurnEvent): void;
  patchRuntimeRun: ReturnType<typeof useRuntimeWorkspace>["patchRuntimeRun"];
  deliverRuntimeTurnContinuation(receipt: RuntimeTurnEvent | undefined, live: boolean): void;
  notifyChatStorageChanged(originId?: string): void;
  notifyPendingAgentQuestions(questions: AgentQuestion[]): void;
  upsertAgentQuestion(question: AgentQuestion, notify: boolean): void;
  loadInterruptedRecoveries(): void;
  refreshBootstrap(): void;
  refreshRuntimeRuns(): void;
  refreshRuntimeNotifications(receipt?: RuntimeTurnEvent): void;
  refreshSubAgents(): void;
  backgroundGoalsChanged(): void;
  runtimeQueueChanged(): void;
  memoryReviewChanged(): void;
  resumeContinuations(): void;
  doctorUnityReadiness(payload: DoctorUnityReadiness): void;
};

const runtimeEvents = new Set([
  "agentApprovals",
  "agentDesktopActions",
  "agentGoalBackground",
  "agentGoals",
  "agentMemory",
  "agentMemoryReview",
  "agentProgress",
  "agentQuestions",
  "agentPermission",
  "agentRecoveries",
  "agentRuntimeCancel",
  "agentRuntimeQueue",
  "agentRuntimeRuns",
  "agentRuntimeTurn",
]);
const bootstrapEvents = new Set(["advancedSettings", "agentApprovals", "agentPermission", "agentQuestions", "agentRuntimeCancel", "agentRuntimeTurn", "config", "hello", "projects", "state", "unity_status"]);

function deferredRefresh(delay: number, refresh: () => void) {
  let timer: number | undefined;
  return {
    schedule() {
      window.clearTimeout(timer);
      timer = window.setTimeout(refresh, delay);
    },
    cancel() { window.clearTimeout(timer); },
  };
}

export function useDesktopEvents(endpoint: string | null, actions: DesktopEventActions) {
  const latest = useRef(actions);
  const disconnected = useRef<string | null>(null);
  // Keep one subscription across renders while delivering to the committed chat and project.
  useLayoutEffect(() => { latest.current = actions; });

  useLayoutEffect(() => {
    if (!endpoint) return;
    if (disconnected.current !== endpoint) disconnected.current = null;
    let active = true;
    const cleanups: Array<() => void> = [];
    const bootstrap = deferredRefresh(200, () => latest.current.refreshBootstrap());
    const runs = deferredRefresh(150, () => latest.current.refreshRuntimeRuns());
    const subAgents = deferredRefresh(200, () => latest.current.refreshSubAgents());

    function subscribe<T>(name: string, receive: (payload: T) => void) {
      void listen<T>(name, ({ payload }) => {
        // Native callbacks may already be queued when unlisten runs.
        if (active) receive(payload);
      }).then((unlisten) => {
        if (active) cleanups.push(unlisten);
        else unlisten();
      }).catch(() => undefined);
    }

    subscribe<BackendEventMessage>("vrcforge-backend-event", (message) => {
      const actions = latest.current;
      const eventType = typeof message?.type === "string" ? message.type : "";
      if (!eventType) {
        return;
      }
      if (eventType === "agentConnection") {
        const { component } = message.payload as { component: ConnectionComponent };
        actions.updateAgentConnection(component);
        return;
      }
      if (eventType === "doctorUnityReadiness") {
        actions.doctorUnityReadiness(message.payload as DoctorUnityReadiness);
        return;
      }
      if (eventType === "agentRuntimeDelta") {
        const delta = message as AgentRuntimeDeltaEvent;
        if (actions.applyRuntimeDelta(delta) && !delta.consumedSteerInputIds?.length) return;
        actions.applyQuestionRuntimeDelta(delta);
        actions.applyExternalRuntimeDelta(delta);
        return;
      }
      if (eventType === "agentRuntimeTurn") {
        const receipt = message?.payload as RuntimeTurnEvent | undefined;
        actions.refreshRuntimeNotifications(receipt);
        if (receipt) {
          actions.applyFollowupReceipt(receipt);
          if (receipt.sessionId && (receipt.turnId || receipt.clientTurnId)) {
            const nextStep = String(receipt.plan?.nextStep || "").toLowerCase();
            const terminalStatus = receipt.status || (nextStep === "cancelled" ? "cancelled" : undefined);
            actions.patchRuntimeRun({
              sessionId: receipt.sessionId,
              turnId: receipt.turnId,
              clientTurnId: receipt.clientTurnId,
              status: terminalStatus,
              nextStep: receipt.plan?.nextStep,
              dispatchStopped: receipt.dispatchStopped,
              unityWriteMayHaveExecuted: receipt.unityWriteMayHaveExecuted,
              completedAt: receipt.completedAt,
            });
          }
        }
        actions.deliverRuntimeTurnContinuation(receipt, true);
      }
      if (eventType === "agentRuntimeRuns") actions.refreshRuntimeNotifications();
      if (eventType === "agentRuntimeCancel") {
        const outer = (message ?? {}) as Record<string, unknown>;
        const nested = (outer.payload && typeof outer.payload === "object" ? outer.payload : outer) as Record<string, unknown>;
        const cancelEvent = (nested.event && typeof nested.event === "object" ? nested.event : nested) as Record<string, unknown>;
        const cancelSessionId = String(cancelEvent.sessionId || nested.sessionId || "").trim();
        const cancelTurnId = String(cancelEvent.turnId || nested.turnId || "").trim();
        const cancelClientTurnId = String(cancelEvent.clientTurnId || nested.clientTurnId || "").trim();
        if (cancelSessionId && (cancelTurnId || cancelClientTurnId)) {
          actions.patchRuntimeRun({
            sessionId: cancelSessionId,
            turnId: cancelTurnId || undefined,
            clientTurnId: cancelClientTurnId || undefined,
            status: String(nested.alreadyTerminal ? nested.status : nested.status || cancelEvent.status || "cancel_requested"),
            dispatchStopped: nested.dispatchStopped === true || cancelEvent.dispatchStopped === true,
            unityWriteMayHaveExecuted: nested.unityWriteMayHaveExecuted === true || cancelEvent.unityWriteMayHaveExecuted === true,
            waitingForStep: nested.waitingForStep === true || cancelEvent.waitingForStep === true,
          });
        }
      }
      if (eventType === "chatStorageChanged") {
        actions.notifyChatStorageChanged(message?.originId);
      }
      if (eventType === "agentQuestions") {
        const payload = message as { question?: AgentQuestion; questions?: AgentQuestion[] } | undefined;
        const questions = Array.isArray(payload?.questions) ? payload.questions : payload?.question ? [payload.question] : [];
        actions.notifyPendingAgentQuestions(questions);
        questions.forEach((question) => actions.upsertAgentQuestion(question, true));
      }
      if (eventType === "agentRecoveries" || eventType === "unity_status") {
        void actions.loadInterruptedRecoveries();
      }
      if (bootstrapEvents.has(eventType)) {
        bootstrap.schedule();
      }
      if (runtimeEvents.has(eventType)) {
        runs.schedule();
      }
      if (eventType === "agentGoalBackground") {
        actions.backgroundGoalsChanged();
      }
      if (eventType === "agentRuntimeQueue") {
        actions.runtimeQueueChanged();
      }
      if (eventType === "agentMemoryReview") {
        actions.memoryReviewChanged();
      }
      if (eventType === "subAgentTasks") {
        subAgents.schedule();
      }
    });

    subscribe<{ status?: string }>("vrcforge-backend-event-status", (message) => {
      const status = message?.status;
      if (status === "disconnected" || status === "connect_failed") disconnected.current = endpoint;
      if (status === "connected") {
        if (disconnected.current === endpoint) {
          disconnected.current = null;
          latest.current.refreshRuntimeNotifications();
          latest.current.resumeContinuations();
        }
        subAgents.schedule();
      }
    });

    return () => {
      active = false;
      cleanups.forEach((unlisten) => unlisten());
      bootstrap.cancel();
      runs.cancel();
      subAgents.cancel();
    };
  }, [endpoint]);
}
