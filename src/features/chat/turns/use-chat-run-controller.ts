import { recordedSteerOutcome, restoreRuntimeFollowup } from "./restore-followup";
import { orderQueuedTurns, queueLane, settleSteerQueue } from "./steer-queue";
import { failTurn, interruptTurn } from "./turn-failure";
import { applyRuntimeResponseToChat, classifySteerReceipt } from "./turn-receipt";
import { plannerRouteForTurn, prepareTurnRequest } from "./prepare-turn-request";
import { followsChatSession, identifyTurnReceipt, questionHoldsFollowups, resolveFollowupRestoreOwner } from "./turn-ownership";
import type { QueuedTurn, CurrentTurn, SubmitTurnOptions, RunSingleTurnOptions, InternalRunSingleTurnOptions, PrepareTurnContextInput, PreparedTurnContext, SubmitTurnResult } from "./turn-types";
import { chatTurnFields } from "../../../lib/chat-timeline-presentation";
import { activeTurn, changesTurnContext, publishRuntimeTurnDelta } from "../../../lib/live-chat-turn";
import { useEffect, useMemo, useRef, useState } from "react";
import { AgentTurnDeliveryUnconfirmedError, ApiError } from "../../../lib/api/http";
import type { AgentRuntimeResponse } from "../../../lib/api/types";
import { normalizeSubAgentRoute, resolveAgentMode, sameSubAgentRoute } from "../../../lib/agent-mode";
import { useTranslation } from "react-i18next";
import { markRuntimeStreamStopping } from "../../../lib/runtime-stream-owner";
import {
  applyAgentRuntimeDeltaToStreamingItem,
  normalizeAgentRuntimePhase,
  normalizeAgentRuntimeTimelineEvent,
  type AgentRuntimeDeltaEvent,
} from "../../../lib/chat-streaming";
import type { ChatThread, ConversationItem } from "../../../lib/chat-types";
import { isCancelledRuntimeResponse } from "../../../lib/chat-cancellations";
import { displayedUserMessageText, isAgentRelayInput, relayAttribution, replayInputIdentity } from "../../../lib/chat-relay-presentation";
import { forgetLocalChatInputs, recordLocalChatInput } from "../../../lib/chat-local-inputs";
import {
  materializeRuntimeTimeline,
  stripTransientConversationItems,
} from "../../../lib/chat-thread";
import { RuntimeQueueArbitrator } from "../../../lib/runtime-queue-arbitration";
import { settleTerminalSteerDelivery } from "../../../lib/chat-steer-delivery";
import {
  persistAttachmentReference,
  resolveAttachmentPayloadReferences,
} from "../../../lib/attachment-payloads";
import {
  collectCompactionRecovery,
  serializeChatAttachments,
  visibleAgentDialogueText,
} from "../../../lib/conversation-utils";
import { isRuntimeSessionVerificationError } from "../../../lib/app-runtime";
import {
  applyContextPressureReceipt,
  contextPressureRatio,
} from "../../../lib/chat-compaction-state";
import { mergeCompactionRecovery } from "../../../lib/context-compaction";
import {
  cancelAgentRunFollowup,
  fetchAgentQuestions,
  listAgentRunFollowups,
  recordAgentRunQueued,
  requestAgentRunCancel,
  requestChatTitle,
  sendAgentMessage,
} from "../../../lib/api";
import { DEFAULT_BACKGROUND_MAX_AGENTIC_TURNS } from "../../../lib/api/agent-runtime";
import { createSteerDeliveryTrace, type SteerDeliveryTraceEvent } from "../../../lib/chat-steer-delivery";
import { hasEndedForInputPrediction } from "../../../hooks/use-chat-input-prediction";
import {
  applyGeneratedChatTitle,
  canRequestChatTitleAfterTurn,
} from "../../../lib/chat-title";

// Keep the client launch cap aligned with RuntimeLaneBudget's 12 background
// slots; the backend retains four interactive slots within the total 16.
export const MAX_BACKGROUND_TURNS = 12;
export const MAX_BACKGROUND_TURNS_PER_SCOPE = 4;

type ForegroundLane = {
  sending: boolean;
  stopping: boolean;
  resuming: boolean;
  resumeRequested: boolean;
  cancellingQueue: boolean;
  cancellationGeneration: number;
  arbitration: RuntimeQueueArbitrator;
  dispatchTail: Promise<void>;
  pendingDispatches: number;
  turn?: CurrentTurn;
  controller?: AbortController;
  dispatched?: DispatchedTurn;
};

type DispatchedTurn = {
  chatId: string;
  clientTurnId: string;
  sessionId: string;
  endpoint: string;
  turnId?: string;
  confirmProviderConnection?: () => void;
  followup?: FollowupAdmission;
  stopAcknowledgement?: { turnId?: string; unityWriteMayHaveExecuted: boolean };
  waitingForStep?: boolean;
};

// Reserve the owner's position before either local persistence or admission can finish out of order.
function dispatchInOrder<T>(lane: ForegroundLane, saved: Promise<void>, submit: () => Promise<T>) {
  const dispatch = lane.dispatchTail.then(() => saved).then(submit);
  lane.dispatchTail = dispatch.then(() => undefined, () => undefined);
  return dispatch;
}

type UseChatRunControllerParams = {
  endpoint: string;
  runtimeConnected: boolean;
  getChatById: (chatId: string) => ChatThread | undefined;
  ensureActiveChat: () => string;
  updateChat: (chatId: string, updater: (chat: ChatThread) => ChatThread) => void;
  touchChat: (chat: ChatThread, timestamp?: string) => ChatThread;
  startRuntime: () => Promise<string | null>;
  refresh: (target?: string) => Promise<void>;
  refreshRuntimeRuns: (includeEvents?: boolean, target?: string) => Promise<void>;
  refreshBackgroundGoals: () => void;
  handleRuntimeSessionFailure: (message: string) => void;
  setError: (message: string, chatId?: string) => void;
  prepareTurnContext?: (input: PrepareTurnContextInput) => Promise<PreparedTurnContext | null>;
  persistChatsNow: (chatId?: string) => Promise<void>;
  reportChatSaveError: (cause: unknown) => void;
  traceSteerDelivery?: (event: SteerDeliveryTraceEvent) => void;
  chats?: ChatThread[];
  sidebarChats?: ChatThread[];
  loadChat?: (chatId: string) => Promise<ChatThread | undefined>;
  readContextChat?: (chatId: string, signal?: AbortSignal) => Promise<ChatThread | undefined>;
  isStoredOwner?: (chatId: string) => boolean;
  markBranchWrite?: (chatId: string, id: string, restore: boolean, prefix: Set<string>) => void;
  chatStorageReady?: boolean;
  runtimeQueueVersion?: number;
  hasPendingChildDelivery?: (sessionId: string) => boolean;
  bindRuntimeProviderConnection?: (endpoint: string, provider: string, model: string) => (() => void) | undefined;
};

type FollowupReceipt = Pick<AgentRuntimeDeltaEvent, "sessionId" | "clientTurnId" | "turnId" | "startedAt">;
type FollowupAdmission = { admitted: boolean };
type QueueEnvelope = Extract<ConversationItem, { type: "user" }>["queueEnvelope"];

export function useChatRunController({
  endpoint,
  runtimeConnected,
  getChatById,
  ensureActiveChat,
  updateChat,
  touchChat,
  startRuntime,
  refresh,
  refreshRuntimeRuns,
  refreshBackgroundGoals,
  handleRuntimeSessionFailure,
  setError,
  prepareTurnContext,
  persistChatsNow,
  reportChatSaveError,
  traceSteerDelivery,
  chats,
  sidebarChats,
  loadChat,
  readContextChat,
  isStoredOwner,
  markBranchWrite,
  chatStorageReady = true,
  runtimeQueueVersion = 0,
  hasPendingChildDelivery,
  bindRuntimeProviderConnection,
}: UseChatRunControllerParams) {
  const { t } = useTranslation();
  const [, refreshForeground] = useState(0);
  const [queued, setQueued] = useState<QueuedTurn[]>([]);
  const [queueTransitions, setQueueTransitions] = useState<QueuedTurn[]>([]);
  const visibleQueue = useMemo(() => {
    if (!queueTransitions.length) return queued;
    return [
      ...queueTransitions.filter((turn) => turn.queueTransition === "dispatch"),
      ...queued.filter((turn) => !queueTransitions.some((transition) => transition.id === turn.id)),
      ...queueTransitions.filter((turn) => turn.queueTransition === "enqueue"),
    ];
  }, [queued, queueTransitions]);
  const queueRef = useRef<QueuedTurn[]>([]);
  const lanesRef = useRef(new Map<string, ForegroundLane>());
  const steerIntentRef = useRef(new Map<string, QueuedTurn>());
  const steeringQueuedIdsRef = useRef(new Set<string>());
  const backgroundTurnAbortRefs = useRef(new Map<string, AbortController>());
  const titleGenerationAttemptedRef = useRef(new Set<string>());
  const rehydratedRef = useRef(false);

  useEffect(() => {
    for (const [inputId, intent] of steerIntentRef.current) {
      const item = chats?.find((chat) => chat.id === intent.chatId)?.items.find(
        (candidate) => candidate.type === "user" && candidate.clientTurnId === inputId,
      );
      if (item?.type === "user" && item.queuedFrom === false && item.queueStatus === undefined) {
        steerIntentRef.current.delete(inputId);
      }
    }
  }, [chats]);

  useEffect(() => {
    if (!chatStorageReady || !chats) return;
    let cancelled = false;
    const restored: QueuedTurn[] = [];
    let interruptedSteerRecovered = false;
    const initialRestore = !rehydratedRef.current;
    if (initialRestore) {
      rehydratedRef.current = true;
    for (const chat of chats) for (const item of chat.items) {
      if (item.type !== "user" || !item.clientTurnId || !item.queueEnvelope) continue;
      if (item.queueStatus === "steering") {
        interruptedSteerRecovered = true;
        updateChat(chat.id, (current) => ({
          ...touchChat(current),
          items: current.items.map((candidate) => candidate.id === item.id
            ? { ...candidate, queueStatus: "delivery_unverified" }
            : candidate),
        }));
        continue;
      }
      const unconfirmedFollowup = item.queueStatus === "delivery_unverified" && item.composerQueued === true;
      if (!unconfirmedFollowup && !["queued", "waiting_for_resources", "paused"].includes(item.queueStatus || "")) continue;
      const env = item.queueEnvelope;
      const staleBranch = !followsChatSession(chat, env.sessionId);
      if (staleBranch && !env.queueId) continue;
      const agentMode = resolveAgentMode(item.agentMode ?? env.agentMode, item.planMode ?? env.planMode);
      restored.push({
        agentMode, subAgentRoute: normalizeSubAgentRoute(item.subAgentRoute ?? env.subAgentRoute),
        planMode: agentMode === "plan", unityCaptureRequested: item.unityCaptureRequested,
        id: item.clientTurnId, text: item.text, relayAttribution: relayAttribution(item), attachments: item.attachments || [],
        provider: env.provider || "", providerLabel: env.providerLabel || env.provider || "",
        model: env.model || "", thinkingLevel: env.thinkingLevel, contextLimit: env.contextLimit, chatId: chat.id, sessionId: env.sessionId || chat.sessionId,
        projectPath: env.projectPath || chat.projectPath, projectType: env.projectType || chat.projectType,
        computerUseVisualTheme: env.computerUseVisualTheme,
        computerUseVisualAccent: env.computerUseVisualAccent, queuedFrom: true, queueId: env.queueId,
        queueLaneId: env.laneId || chat.id, queueSequence: env.sequence, staleBranch,
        queueStatus: staleBranch ? "paused" : item.queueStatus as QueuedTurn["queueStatus"],
      });
    }
    queueRef.current = restored;
    setQueued(restored);
    if (interruptedSteerRecovered) void persistChatsNow?.().catch(() => undefined);
    }

    const generations = new Map([...lanesRef.current].map(([id, lane]) => [id, lane.cancellationGeneration]));
    void listAgentRunFollowups(endpoint, { includeTerminal: false }).then(async ({ items }) => {
      if (cancelled) return;
      const original = queueRef.current;
      const next = [...original];
      const returned: QueuedTurn[] = [];
      for (const entry of items || []) {
        if (!entry.queueId || !entry.clientTurnId || !entry.sessionId) continue;
        if (entry.questionId || entry.continuationSource === "question_answered"
          || entry.clientTurnId.startsWith("question-answer:")) continue;
        // A live claim belongs to an in-flight dispatch whose turn stream
        // already owns the UI; re-syncing it would resurrect a ghost copy.
        if (!initialRestore && (entry.status === "claimed"
          || findDispatched(entry.runtimeSessionId, entry.clientTurnId))) continue;
        const existingTurn = next.find((candidate) => candidate.queueId === entry.queueId
          || (candidate.id === entry.clientTurnId && candidate.queueLaneId === entry.sessionId
            && (!entry.runtimeSessionId || candidate.sessionId === entry.runtimeSessionId)));
        const laneId = entry.sessionId;
        const candidates = loadChat ? (sidebarChats || []).filter((candidate) =>
          candidate.id === entry.sessionId || candidate.id === existingTurn?.chatId
          || candidate.sessionId === (entry.runtimeSessionId || entry.sessionId)) : [];
        const hydrated = await Promise.all(candidates.map((candidate) => loadChat!(candidate.id).catch(() => undefined)));
        if (cancelled) return;
        if (hydrated.some((candidate) => !candidate)) continue;
        const owners = new Map((chats || []).map((chat) => [chat.id, chat]));
        for (const candidate of hydrated) if (candidate) owners.set(candidate.id, candidate);
        const owner = resolveFollowupRestoreOwner(entry, [...owners.values()], existingTurn?.chatId);
        let chat = owner.chat || owner.staleChat;
        if (!chat && owner.allowFallback) {
          const createdChatId = ensureActiveChat();
          chat = getChatById(createdChatId);
        }
        if (chat) chat = getChatById(chat.id);
        if (!chat) {
          if (existingTurn) next.splice(next.indexOf(existingTurn), 1);
          setError(t("chat.queueOwnerNotFound"));
          continue;
        }
        const lane = lanesRef.current.get(chat.id);
        const pausedSteer = entry.status === "paused" && entry.steerNeedsConfirmation && !isAgentRelayInput(entry.clientTurnId);
        if (!pausedSteer && (lane?.cancellingQueue || lane?.stopping
          || (lane?.cancellationGeneration ?? 0) !== (generations.get(chat.id) ?? 0))) continue;
        const restoredTurn = restoreRuntimeFollowup(entry, chat, existingTurn);
        if (!restoredTurn) continue;
        const { turn, savedItem, runtimeSessionId, staleBranch, status, agentMode, subAgentRoute, attachments } = restoredTurn;
        const oldIndex = existingTurn ? next.indexOf(existingTurn) : -1;
        if (oldIndex >= 0) next[oldIndex] = turn;
        else next.push(turn);
        if (staleBranch) continue;
        if (pausedSteer) returned.push(turn);
        const queueEnvelope = {
          ...savedItem?.queueEnvelope,
          agentMode: turn.agentMode,
          subAgentRoute: turn.subAgentRoute,
          planMode: turn.planMode === true,
          provider: turn.provider,
          providerLabel: turn.providerLabel,
          model: turn.model,
          thinkingLevel: turn.thinkingLevel,
          projectPath: turn.projectPath,
          projectType: turn.projectType,
          sessionId: turn.sessionId,
          laneId,
          queueId: turn.queueId,
          sequence: turn.queueSequence,
        };
        if (savedItem && (savedItem.composerQueued !== true || savedItem.queueStatus !== status || savedItem.text !== turn.text
          || savedItem.queueEnvelope?.queueId !== entry.queueId || savedItem.agentMode !== agentMode
          || !sameSubAgentRoute(savedItem.subAgentRoute, subAgentRoute))) {
          updateChat(chat.id, (current) => !followsChatSession(current, runtimeSessionId) ? current : ({
            ...touchChat(current),
            items: current.items.map((item) => item.type === "user" && item.clientTurnId === turn.id
              ? { ...item, text: turn.text, attachments, agentMode, subAgentRoute, planMode: turn.planMode,
                  queuedFrom: true, composerQueued: true, queueStatus: status, queueEnvelope }
              : item),
          }));
        } else if (!savedItem) {
          updateChat(chat.id, (current) => !followsChatSession(current, runtimeSessionId) ? current : ({
            ...touchChat(current),
            sessionId: turn.sessionId || current.sessionId,
            items: [...current.items, {
              id: `user-${turn.id}`,
              type: "user",
              text: turn.text,
              ...turn.relayAttribution,
              agentMode,
              subAgentRoute,
              planMode: turn.planMode === true,
              attachments,
              queuedFrom: true,
              composerQueued: true,
              queueStatus: status,
              clientTurnId: turn.id,
              queueEnvelope,
              createdAt: new Date().toISOString(),
            }],
          }));
        }
      }
      if (queueRef.current !== original) return;
      orderQueuedTurns(next);
      queueRef.current = next;
      setQueued(next);
      for (const turn of returned) {
        if (!await removeQueuedTurn(turn.id, turn.chatId, "remove", true)) setError(t("chat.queueCancellationFailed"), turn.chatId);
      }
      if (next.some((turn) => turn.queueStatus === "queued")) {
        void persistChatsNow?.().catch(() => undefined);
        queueMicrotask(() => void resumeQueuedTurns());
      }
    }).catch(() => {
      if (!cancelled) queueMicrotask(() => void resumeQueuedTurns());
    });
    return () => { cancelled = true; };
    // runtimeQueueVersion bumps on backend agentRuntimeQueue events so entries
    // enqueued after mount (e.g. externally queued followups) reach the pending
    // queue instead of silently waiting for the next app restart.
  }, [chatStorageReady, runtimeQueueVersion]);

  function foregroundLane(chatId: string): ForegroundLane {
    let lane = lanesRef.current.get(chatId);
    if (!lane) {
      lane = {
        sending: false, stopping: false, resuming: false, resumeRequested: false,
        cancellingQueue: false, cancellationGeneration: 0, arbitration: new RuntimeQueueArbitrator(),
        dispatchTail: Promise.resolve(), pendingDispatches: 0,
      };
      lanesRef.current.set(chatId, lane);
    }
    return lane;
  }

  function findDispatched(sessionId: string | undefined, clientTurnId: string, turnId?: string): DispatchedTurn | undefined {
    for (const lane of lanesRef.current.values()) {
      const owner = lane.dispatched;
      if (!owner || owner.sessionId !== sessionId || owner.clientTurnId !== clientTurnId) continue;
      // Explicit retries reuse the input ID. A previously settled attempt must
      // not bind its run ID to this dispatch before the new stream starts.
      if (turnId && owner.followup && !owner.turnId && getChatById(owner.chatId)?.items.some(item =>
        item.type === "agent" && item.response.clientTurnId === clientTurnId
        && (item.response.turnId || item.response.turn_id) === turnId)) return;
      return owner;
    }
    return undefined;
  }

  function foregroundChanged() {
    refreshForeground((revision) => revision + 1);
  }

  function isRunning(chatId?: string) {
    return chatId ? Boolean(lanesRef.current.get(chatId)?.sending)
      : [...lanesRef.current.values()].some((lane) => lane.sending);
  }

  function nextQueueTurn(chatId: string): QueuedTurn | undefined {
    const blockedLanes = new Set<string>();
    for (const turn of queueRef.current) {
      if (turn.chatId !== chatId) continue;
      const lane = queueLane(turn);
      if (turn.staleBranch) blockedLanes.add(lane);
      else if (!blockedLanes.has(lane)) return turn;
    }
    return undefined;
  }

  function dequeueTurn(turn: QueuedTurn): void {
    queueRef.current = queueRef.current.filter((candidate) => candidate !== turn);
  }

  function waitingForEarlierAdmission(turn: QueuedTurn, steering = false): boolean {
    for (const prior of queueRef.current) {
      if (prior.chatId !== turn.chatId || prior.sessionId !== turn.sessionId || prior.staleBranch) continue;
      if (prior.id === turn.id) break;
      if (!prior.queueId && (!steering || prior.deferredSteer)) return true;
    }
    return false;
  }

  async function maybeGenerateChatTitle(
    targetEndpoint: string,
    chatId: string,
    chatSessionId: string,
    turn: QueuedTurn,
    fallbackTitle: string,
  ): Promise<void> {
    const ownsTitleInput = (chat: ChatThread) => chat.sessionId === chatSessionId
      && chat.items.some((item) => item.type === "user" && item.clientTurnId === turn.id && item.text === turn.text);
    const current = getChatById(chatId);
    if (!current || current.titleSource === "manual" || current.title !== fallbackTitle || !ownsTitleInput(current)) {
      return;
    }
    if (titleGenerationAttemptedRef.current.has(chatId)) return;
    titleGenerationAttemptedRef.current.add(chatId);
    try {
      const result = await requestChatTitle(targetEndpoint, turn.text, turn.provider, turn.model);
      const generatedTitle = result.ok ? result.title.trim() : "";
      if (!generatedTitle) return;
      updateChat(chatId, (current) => ownsTitleInput(current)
        ? applyGeneratedChatTitle(current, fallbackTitle, generatedTitle) : current);
      await persistChatsNow?.().catch(() => undefined);
    } catch {
      // The first-message title remains the durable fallback when this
      // independent, best-effort request cannot complete.
    }
  }

  function markQueuedTurnStatus(owner: QueuedTurn, status: QueuedTurn["queueStatus"], queueEnvelope?: QueueEnvelope): void {
    const retained = status !== "delivery_unverified" || queueRef.current.includes(owner);
    queueRef.current = queueRef.current.map((turn) => turn.id === owner.id && turn.chatId === owner.chatId
      && turn.sessionId === owner.sessionId ? { ...turn, queueStatus: status } : turn);
    setQueued([...queueRef.current]);
    if (owner.chatId) {
      updateChat(owner.chatId, (current) => !followsChatSession(current, owner.sessionId)
        || !current.items.some((item) => item.type === "user" && item.clientTurnId === owner.id) ? current : ({
        ...touchChat(current),
        items: current.items.map((item) => item.type === "user" && item.clientTurnId === owner.id
          ? {
            ...item,
            ...(queueEnvelope && { queueEnvelope }),
            queueStatus: status,
            composerQueued: retained,
            queuedFrom: retained,
          }
          : item),
      }));
    }
    void persistChatsNow?.().catch(() => undefined);
  }

  function queueFailure(cause: unknown) {
    return cause instanceof ApiError && cause.code === "runtime_transport_timeout" ? "timed_out" as const : "failed" as const;
  }

  function rejectedEnqueue(result: { status?: string } | null, cause: unknown, action: "enqueue" | "steer") {
    if (result?.status === "backpressure") return { queueStatus: "waiting_for_resources" as const, queueActionError: undefined };
    // A lost response may conceal an accepted enqueue. Wait for reconciliation
    // or an explicit retry with the same client turn ID.
    const rejected = result || (cause instanceof ApiError && cause.status >= 400 && cause.status < 500);
    return { queueStatus: rejected ? "paused" as const : "delivery_unverified" as const,
      queueActionError: { action, failure: queueFailure(cause) } };
  }

  function markQueueActionError(owner: QueuedTurn, action: "enqueue" | "steer" | "edit" | "remove", cause?: unknown): void {
    const failure = queueFailure(cause);
    queueRef.current = queueRef.current.map((turn) => turn.id === owner.id && turn.chatId === owner.chatId
      && turn.sessionId === owner.sessionId ? { ...turn, queueActionError: { action, failure } } : turn);
    setQueued([...queueRef.current]);
  }

  function clearQueueActionError(owner: QueuedTurn): void {
    queueRef.current = queueRef.current.map((turn) => {
      if (turn.id !== owner.id || turn.chatId !== owner.chatId || turn.sessionId !== owner.sessionId) return turn;
      const { queueActionError: _queueActionError, ...rest } = turn;
      return rest;
    });
    setQueued([...queueRef.current]);
  }

  async function resumeQueuedTurns(manual = false, chatId?: string): Promise<void> {
    if (!chatId) {
      const owners = new Set(queueRef.current.map((turn) => turn.chatId).filter((id): id is string => Boolean(id)));
      await Promise.all([...owners].map((id) => resumeQueuedTurns(manual, id)));
      return;
    }
    const lane = foregroundLane(chatId);
    if (lane.resuming) {
      lane.resumeRequested = true;
      return;
    }
    if (lane.sending || lane.stopping || lane.cancellingQueue || queueRef.current.length === 0) return;
    lane.resuming = true;
    try {
      const head = nextQueueTurn(chatId);
      if (!head || (!manual && (head.queueStatus === "paused" || head.queueStatus === "delivery_unverified"))) return;
      const owner = head.chatId ? getChatById(head.chatId) : undefined;
      if (!owner || !followsChatSession(owner, head.sessionId)) {
        head.staleBranch = true;
        markQueuedTurnStatus(head, "paused");
        if (nextQueueTurn(chatId)?.queueStatus === "queued") lane.resumeRequested = true;
        return;
      }
      if (await hasPendingParentWorkForTurn(head) || lane.sending || lane.cancellingQueue || nextQueueTurn(chatId) !== head) return;
      if (head.queueStatus === "waiting_for_resources" || head.queueStatus === "delivery_unverified" || !head.queueId) {
        let requestError: unknown;
        const result = await recordAgentRunQueued(endpoint, {
          chatId: head.chatId || chatId,
          sessionId: head.sessionId,
          laneId: head.queueLaneId || head.chatId,
          clientTurnId: head.id,
          agentMode: head.agentMode,
          subAgentRoute: head.subAgentRoute,
          planMode: head.planMode === true,
          message: head.text,
          attachments: serializeChatAttachments(head.attachments),
          provider: head.provider,
          providerLabel: head.providerLabel,
          model: head.model,
          thinkingLevel: head.thinkingLevel,
          projectPath: head.projectPath,
          projectRoot: head.projectPath,
          projectType: head.projectType,
        }).catch((cause) => {
          requestError = cause;
          return null;
        });
        if (lane.sending || lane.cancellingQueue || nextQueueTurn(chatId) !== head) return;
        if (!result?.accepted || result.mode !== "followup" || !result.queueId) {
          const feedback = rejectedEnqueue(result, requestError, "enqueue");
          head.queueActionError = feedback.queueActionError;
          markQueuedTurnStatus(head, feedback.queueStatus);
          return;
        }
        if (head.queueStatus === "delivery_unverified" && (result.status === "acked" || result.status === "claimed")) {
          // The first admission reply may have been lost. Restore its identity
          // before applying the matching run receipt, without starting another turn.
          if (!head.queueId) {
            const saved = owner.items.find(item => item.type === "user" && item.clientTurnId === head.id);
            head.queueId = result.queueId;
            head.queueSequence = result.sequence;
            markQueuedTurnStatus(head, head.queueStatus, {
              ...(saved?.type === "user" && saved.queueEnvelope), queueId: result.queueId, sequence: result.sequence,
            });
          }
          await refreshRuntimeRuns(false);
          return;
        }
        if (result.status === "acked") {
          dequeueTurn(head);
          markQueuedTurnStatus(head, "delivery_unverified");
          setQueued([...queueRef.current]);
          if (nextQueueTurn(chatId)?.queueStatus === "queued") queueMicrotask(() => void resumeQueuedTurns(false, chatId));
          return;
        }
        if (result.status === "cancelled") {
          dequeueTurn(head);
          markQueuedTurnStatus(head, "cancelled");
          setQueued([...queueRef.current]);
          if (nextQueueTurn(chatId)?.queueStatus === "queued") queueMicrotask(() => void resumeQueuedTurns(false, chatId));
          return;
        }
        if (result.status === "claimed") return;
        head.queueId = result.queueId;
        head.queueSequence = result.sequence;
        if (result.status === "paused") {
          // Recovered an abandoned claim. Keep the receipt so the next explicit
          // retry dispatches this row instead of repeating queue admission.
          const saved = owner.items.find(item => item.type === "user" && item.clientTurnId === head.id);
          markQueuedTurnStatus(head, "paused", {
            ...(saved?.type === "user" && saved.queueEnvelope), queueId: result.queueId, sequence: result.sequence,
          });
          return;
        }
      }
      dequeueTurn(head);
      markQueuedTurnStatus(head, "queued");
      setQueued([...queueRef.current]);
      void submitTurn({ ...head, queueStatus: "queued" });
    } finally {
      lane.resuming = false;
      if (lane.resumeRequested) {
        lane.resumeRequested = false;
        if (!lane.sending && !lane.stopping && queueRef.current.length > 0) {
          queueMicrotask(() => void resumeQueuedTurns(false, chatId));
        }
      }
    }
  }

  async function hasPendingParentWorkForTurn(turn: QueuedTurn): Promise<boolean> {
    const targetSessionId = turn.sessionId || getChatById(turn.chatId || "")?.sessionId;
    if (!targetSessionId) return false;
    if (hasPendingChildDelivery?.(targetSessionId)) return true;
    try {
      const result = await fetchAgentQuestions(endpoint, {
        sessionId: targetSessionId,
        projectRoot: turn.projectPath || undefined,
        activeOnly: true,
      });
      return result.questions.some((question) => {
        if ((question.runtimeContinuation?.sessionId || question.sessionId) !== targetSessionId) return false;
        return questionHoldsFollowups(question);
      });
    } catch {
      // Do not start another native turn when question state cannot be verified.
      return true;
    }
  }

  async function cancelQueuedTurns(chatId?: string): Promise<void> {
    if (!chatId) {
      const owners = new Set([
        ...lanesRef.current.keys(),
        ...queueRef.current.map((turn) => turn.chatId).filter((id): id is string => Boolean(id)),
      ]);
      await Promise.all([...owners].map((id) => cancelQueuedTurns(id)));
      return;
    }
    const lane = foregroundLane(chatId);
    if (lane.cancellingQueue) return;
    lane.cancellingQueue = true;
    const pending = queueRef.current.filter((turn) => turn.chatId === chatId);
    lane.cancellationGeneration += 1;
    lane.arbitration.stop();
    if (!pending.length) {
      lane.cancellingQueue = false;
      return;
    }
    // Stop local draining while cancellation is pending. Only an authoritative
    // cancelled receipt may remove a durable follow-up from the visible queue.
    for (const turn of pending) {
      if (turn.queueStatus !== "delivery_unverified") markQueuedTurnStatus(turn, "paused");
    }
    let failed = false;
    try {
      for (const turn of pending) {
        if (!await removeQueuedTurn(turn.id, turn.chatId, "remove", true)) failed = true;
      }
      if (failed) setError(t("chat.queueCancellationFailed"), chatId);
      await persistChatsNow?.().catch(reportChatSaveError);
    } finally {
      lane.cancellingQueue = false;
    }
  }

  async function withdrawLateAdmission(
    turn: QueuedTurn, ownerChatId: string, result: Awaited<ReturnType<typeof recordAgentRunQueued>> | null,
    attempted: boolean,
  ): Promise<SubmitTurnResult> {
    // An accepted steer belongs to its owner's consumption receipt, never to a new send.
    if (result?.accepted && result.mode === "steer") return "steered";
    steerIntentRef.current.delete(turn.id);
    const pending: QueuedTurn = {
      ...turn, queueId: result?.queueId, queueSequence: result?.sequence,
      queueStatus: attempted && !result ? "delivery_unverified" : "paused",
    };
    queueRef.current = [...queueRef.current.filter(item => item.id !== turn.id || item.chatId !== ownerChatId), pending];
    setQueued([...queueRef.current]);
    updateChat(ownerChatId, current => ({
      ...touchChat(current),
      items: current.items.map(item => item.type === "user" && item.clientTurnId === turn.id
        ? { ...item, composerQueued: true, queueStatus: pending.queueStatus,
            queueEnvelope: { ...item.queueEnvelope, queueId: pending.queueId, sequence: pending.queueSequence } }
        : item),
    }));
    if (!await removeQueuedTurn(turn.id, ownerChatId, "remove", true)) setError(t("chat.queueCancellationFailed"), ownerChatId);
    return "queued";
  }

  function applyFollowupReceipt(receipt: FollowupReceipt) {
    const { clientTurnId, sessionId, startedAt, turnId } = receipt;
    if (!clientTurnId || !sessionId || !startedAt || !turnId) return;
    const owner = findDispatched(sessionId, clientTurnId, turnId);
    if (owner?.turnId && owner.turnId !== turnId) return;
    if (owner) owner.turnId = turnId;
    const queued = queueRef.current.find((turn) => turn.id === clientTurnId && turn.sessionId === sessionId && turn.queueId);
    // A runtime snapshot still contains the start of a failed attempt waiting for explicit retry.
    if (queued?.queueStatus === "paused") return;
    const chatId = owner?.followup ? owner.chatId : queued?.chatId;
    const chat = chatId ? getChatById(chatId) : undefined;
    if (!chat || chat.sessionId !== sessionId) return;
    const item = chat.items.find((candidate) => candidate.type === "user"
      && candidate.clientTurnId === clientTurnId && candidate.composerQueued && candidate.queueEnvelope?.queueId);
    if (!item) return;
    if (owner?.followup) owner.followup.admitted = true;
    updateChat(chat.id, (current) => current.sessionId !== sessionId ? current : ({
      ...touchChat(current),
      items: current.items.map((candidate) => candidate.type === "user" && candidate.id === item.id
        ? { ...candidate, createdAt: startedAt, queuedFrom: false, composerQueued: undefined, queueStatus: undefined, queueEnvelope: undefined }
        : candidate.type === "streaming" && candidate.clientTurnId === clientTurnId
          ? { ...candidate, createdAt: startedAt }
          : candidate),
    }));
    if (queued) {
      queueRef.current = queueRef.current.filter((turn) => turn !== queued);
      setQueued([...queueRef.current]);
    }
    setQueueTransitions((current) => current.filter((turn) => turn.id !== clientTurnId || turn.queueTransition !== "dispatch"));
    void persistChatsNow().catch(reportChatSaveError);
    if (queued?.chatId) queueMicrotask(() => void resumeQueuedTurns(false, queued.chatId));
  }

  function applyRuntimeDelta(delta: AgentRuntimeDeltaEvent) {
    if (delta.phase === "preparing") applyFollowupReceipt(delta);
    const clientTurnId = String(delta.clientTurnId || "").trim();
    const phase = normalizeAgentRuntimePhase(delta.phase);
    const timelineEvent = normalizeAgentRuntimeTimelineEvent(delta.timelineEvent);
    if (!clientTurnId || (!delta.contextUsage && !delta.textDelta && !phase && !timelineEvent && delta.activity !== true)) {
      return;
    }
    const owner = findDispatched(delta.sessionId, clientTurnId, delta.turnId);
    const chat = owner && getChatById(owner.chatId);
    if (!owner || (owner.turnId && owner.turnId !== delta.turnId)
      || (lanesRef.current.get(owner.chatId)?.stopping && timelineEvent?.kind !== "reasoning")
      || chat?.sessionId !== owner.sessionId) {
      return;
    }
    if (delta.turnId) owner.turnId = delta.turnId;
    // The backend's provider activity or an accepted model message proves the
    // connection. Local phase changes, retries and tool receipts don't.
    if ((delta.activity === true && (phase === "waiting_for_model" || phase === "compacting_context"))
      || (timelineEvent?.kind === "assistant" && timelineEvent.payload?.messageId && timelineEvent.payload.summary?.trim())) {
      owner.confirmProviderConnection?.();
    }
    const item = chat && activeTurn(chat.items, clientTurnId);
    if (!item) return false;
    // Context and lineage receipts also drive the workspace meter and round ownership.
    if (changesTurnContext(item, delta)) {
      updateChat(owner.chatId, (current) => {
        const stream = activeTurn(current.items, clientTurnId);
        if (!stream) return current;
        const next = applyAgentRuntimeDeltaToStreamingItem(stream, delta);
        return next === stream ? current : { ...current, items: current.items.map(entry => entry === stream ? next : entry) };
      });
    } else publishRuntimeTurnDelta(item, delta);
    return true;
  }

  function clearTurnTransientItems(chatId: string, clientTurnId: string, userItemId: string): boolean {
    const chat = getChatById(chatId);
    if (!chat?.items.some(
      (item) => item.id === userItemId
        || (item.type === "streaming" && item.clientTurnId === clientTurnId),
    )) {
      return false;
    }
    updateChat(chatId, (current) => ({
      ...touchChat(current),
      items: current.items.filter(
        (item) => item.id !== userItemId
          && !(item.type === "streaming" && item.clientTurnId === clientTurnId),
      ),
    }));
    return true;
  }

  async function submitTurn(turn: QueuedTurn, options: SubmitTurnOptions = {}): Promise<SubmitTurnResult> {
    if (loadChat && turn.chatId && !getChatById(turn.chatId)) {
      try {
        if (!await loadChat(turn.chatId)) throw new Error(t("chat.sessionRestoreFailed"));
      } catch {
        setError(t("chat.sessionRestoreFailed"), turn.chatId);
        return "not_accepted";
      }
    }
    if (options.deliveryMode === "queue") return enqueueFollowupTurn(turn);
    const visibleOwnerChatId = turn.chatId && getChatById(turn.chatId) ? turn.chatId : ensureActiveChat();
    const visibleOwnerChat = getChatById(visibleOwnerChatId);
    if (visibleOwnerChat && !followsChatSession(visibleOwnerChat, turn.sessionId)) return "not_accepted";
    const targetSessionId = turn.sessionId || visibleOwnerChat?.sessionId;
    if (!turn.queueId && targetSessionId && hasPendingChildDelivery?.(targetSessionId)) {
      return enqueueFollowupTurn({ ...turn, deferredSteer: true });
    }
    const continuedTurn = [...(visibleOwnerChat?.items || [])].reverse().find(
      (item): item is Extract<ConversationItem, { type: "streaming" }> => item.type === "streaming" && Boolean(item.clientTurnId),
    );
    const trace = createSteerDeliveryTrace(traceSteerDelivery, {
      chatId: turn.chatId,
      sessionId: turn.sessionId,
      clientTurnId: turn.id,
    });
    const lane = foregroundLane(visibleOwnerChatId);
    trace("submit_received", { pendingDispatches: lane.pendingDispatches, requestedDeliveryMode: options.deliveryMode || "steer" });
    if ((lane.sending || continuedTurn || nextQueueTurn(visibleOwnerChatId))
      && (!turn.queueId || options.deliveryMode === "steer")) {
      const reservation = lane.arbitration.reserve(turn.id, queueRef.current.length);
      if (!reservation) {
        trace("reservation_rejected");
        return "queued";
      }
      const cancellationGeneration = lane.cancellationGeneration;
      const ownerChatId = visibleOwnerChatId;
      const ownerChat = getChatById(ownerChatId);
      const projectPath = ownerChat?.projectPath || undefined;
      const queuedTurn = {
        ...turn,
        queuedFrom: true,
        deferredSteer: true,
        chatId: ownerChatId,
        sessionId: turn.sessionId || ownerChat?.sessionId || lane.turn?.sessionId || `session-${lane.turn?.clientTurnId || turn.id}`,
        projectPath,
        projectType: ownerChat?.projectType || (projectPath ? "unity" : "general"),
        queueLaneId: ownerChatId,
      };
      trace("reservation_acquired", { chatId: ownerChatId, sessionId: queuedTurn.sessionId });
      trace("steer_context_resolved", { chatId: ownerChatId, sessionId: queuedTurn.sessionId });
      const existing = ownerChat?.items.some(
        (item) => item.type === "user" && item.clientTurnId === turn.id,
      );
      if (!existing) {
        updateChat(ownerChatId, (current) => {
          const attachmentPayloads = { ...(current.attachmentPayloads || {}) };
          const storedAttachments = turn.attachments.map((attachment) => (
            persistAttachmentReference(attachment, attachmentPayloads)
          ));
          return {
            ...touchChat(current),
            sessionId: queuedTurn.sessionId || current.sessionId,
            attachmentPayloads: Object.keys(attachmentPayloads).length ? attachmentPayloads : undefined,
            items: [...current.items, {
              id: `user-${turn.id}`,
              type: "user",
              text: turn.text,
              ...turn.relayAttribution,
              agentMode: resolveAgentMode(turn.agentMode, turn.planMode),
              plannerRoute: plannerRouteForTurn(turn),
              subAgentRoute: normalizeSubAgentRoute(turn.subAgentRoute),
              planMode: turn.planMode === true,
              attachments: storedAttachments,
              unityCaptureRequested: turn.unityCaptureRequested,
              queuedFrom: true,
              queueStatus: "steering",
              clientTurnId: turn.id,
               queueEnvelope: { agentMode: resolveAgentMode(turn.agentMode, turn.planMode), subAgentRoute: normalizeSubAgentRoute(turn.subAgentRoute), planMode: turn.planMode === true, provider: turn.provider, providerLabel: turn.providerLabel, model: turn.model, thinkingLevel: turn.thinkingLevel, contextLimit: turn.contextLimit, projectPath: queuedTurn.projectPath, projectType: queuedTurn.projectType, sessionId: queuedTurn.sessionId, laneId: queuedTurn.queueLaneId, computerUseVisualTheme: turn.computerUseVisualTheme, computerUseVisualAccent: turn.computerUseVisualAccent },
              createdAt: new Date().toISOString(),
            }],
          };
        });
      }
      const saved = preserveLocalInput(endpoint, ownerChatId, turn.id);
      const active = lane.dispatched;
      const localOwner = active?.chatId === ownerChatId && active.sessionId === queuedTurn.sessionId ? active : undefined;
      const current = lane.turn;
      const localPreparing = current?.chatId === ownerChatId && current.clientTurnId === continuedTurn?.clientTurnId;
      const requestedMode = resolveAgentMode(turn.agentMode, turn.planMode);
      const target = localOwner || (!localPreparing ? continuedTurn : undefined);
      const originId = continuedTurn?.parentClientTurnId || continuedTurn?.clientTurnId;
      const ownerTurn = localOwner ? current : originId ? visibleOwnerChat?.items.find(
        (item): item is Extract<ConversationItem, { type: "user" }> =>
          item.type === "user" && item.clientTurnId === originId,
      ) : undefined;
      const ownerModeMatches = resolveAgentMode(ownerTurn?.agentMode, ownerTurn?.planMode) === requestedMode;
      const routeMatches = requestedMode === "plan" || sameSubAgentRoute(ownerTurn?.subAgentRoute, turn.subAgentRoute);
      const targetClientTurnId = target && ownerModeMatches && routeMatches ? target.clientTurnId : undefined;
      const queueEndpoint = localOwner?.endpoint || endpoint;
      const stoppingOwner = () => lane.stopping
        && lane.turn?.chatId === ownerChatId
        && lane.turn.sessionId === queuedTurn.sessionId;
      const dispatchQueuedAt = performance.now();
      const pendingDispatches = ++lane.pendingDispatches;
      trace("dispatch_wait_started", { targetClientTurnId, pendingDispatches });
      let dispatchError: unknown;
      let attempted = false;
      let heldLocally = false;
      const queueResult = await dispatchInOrder(lane, saved, async () => {
          lane.pendingDispatches = Math.max(0, lane.pendingDispatches - 1);
          trace("dispatch_wait_resolved", {
            targetClientTurnId,
            waitMs: performance.now() - dispatchQueuedAt,
            pendingDispatches: lane.pendingDispatches,
          });
          if (stoppingOwner() || cancellationGeneration !== lane.cancellationGeneration) {
            trace("dispatch_skipped_stop", { targetClientTurnId });
            return null;
          }
          const latest = getChatById(ownerChatId);
          if (latest?.sessionId !== queuedTurn.sessionId) return null;
          heldLocally = waitingForEarlierAdmission(queuedTurn, Boolean(targetClientTurnId));
          if (heldLocally) return null;
          steerIntentRef.current.set(turn.id, queuedTurn);
          trace("rpc_started", { targetClientTurnId });
          const rpcStartedAt = performance.now();
          attempted = true;
          try {
            const result = await recordAgentRunQueued(queueEndpoint, {
              chatId: ownerChatId,
              sessionId: queuedTurn.sessionId,
              laneId: queuedTurn.queueLaneId,
              clientTurnId: turn.id,
              targetClientTurnId,
              agentMode: requestedMode,
              subAgentRoute: turn.subAgentRoute,
              planMode: turn.planMode === true,
              message: turn.text,
              attachments: serializeChatAttachments(turn.attachments),
              provider: turn.provider,
              providerLabel: turn.providerLabel,
              model: turn.model,
              thinkingLevel: turn.thinkingLevel,
              projectPath: queuedTurn.projectPath,
              projectRoot: queuedTurn.projectPath,
              projectType: queuedTurn.projectType,
            });
            trace("rpc_ack", {
              targetClientTurnId,
              durationMs: performance.now() - rpcStartedAt,
              accepted: result?.accepted === true,
              mode: result?.mode,
            });
            if (result?.accepted !== true) trace("rpc_rejected", { targetClientTurnId });
            return result;
          } catch (cause) {
            dispatchError = cause;
            trace("rpc_failed", {
              targetClientTurnId,
              durationMs: performance.now() - rpcStartedAt,
              errorType: cause instanceof Error ? cause.name : typeof cause,
            });
            return null;
          }
        });
       const recorded = queueResult?.accepted ? undefined
         : recordedSteerOutcome(getChatById(ownerChatId), turn.id, targetClientTurnId);
       if (cancellationGeneration !== lane.cancellationGeneration) {
         if (recorded) return recorded;
         return withdrawLateAdmission(queuedTurn, ownerChatId, queueResult, attempted);
       }
       const admitted = queueResult?.accepted === true;
       lane.arbitration.settle(turn.id, {
         acceptedSteer: recorded === "steered" || (queueResult?.accepted === true && queueResult.mode === "steer"),
         stopRequested: stoppingOwner(),
       }, lane.sending || lane.stopping || Boolean(nextQueueTurn(visibleOwnerChatId)));
      const arbitration = await reservation.decision;
       if (recorded === "queued") return recorded;
       if (arbitration === "steered") {
          if (existing) {
            queueRef.current = queueRef.current.filter((item) => item.id !== turn.id || item.chatId !== ownerChatId);
            setQueued([...queueRef.current]);
            updateChat(ownerChatId, (current) => ({
              ...touchChat(current),
              items: current.items.map((item) => item.type === "user" && item.clientTurnId === turn.id && item.composerQueued
                ? { ...item, composerQueued: undefined, queueStatus: "steering",
                    queueEnvelope: { ...item.queueEnvelope, queueId: undefined, sequence: undefined } }
                : item),
            }));
          }
          const persistStartedAt = performance.now();
          trace("persist_started");
          void persistChatsNow?.().then(() => {
            trace("persist_resolved", { waitMs: performance.now() - persistStartedAt });
          }).catch((cause) => {
           trace("persist_rejected", { waitMs: performance.now() - persistStartedAt, errorType: cause instanceof Error ? cause.name : typeof cause });
           // Runtime admission already succeeded. A transcript save failure
           // cannot retract the input or turn an accepted steer into a retry.
           reportChatSaveError(cause);
         });
         return "steered";
       }
       if (arbitration === "drop") {
         steerIntentRef.current.delete(turn.id);
         return "failed";
       }
       const durableTurn: QueuedTurn = {
         ...queuedTurn,
         queueId: queueResult?.queueId ?? turn.queueId,
         queueSequence: queueResult?.sequence ?? turn.queueSequence,
         ...(!admitted && !stoppingOwner() && !heldLocally
           ? rejectedEnqueue(queueResult, dispatchError, targetClientTurnId ? "steer" : "enqueue")
           : { queueStatus: stoppingOwner() || queueResult?.status === "paused" ? "paused" as const : "queued" as const }),
        };
       steerIntentRef.current.delete(turn.id);
       const existingQueuedIndex = queueRef.current.findIndex((candidate) => candidate.id === turn.id && candidate.chatId === ownerChatId);
       if (existingQueuedIndex >= 0) queueRef.current[existingQueuedIndex] = durableTurn;
       else queueRef.current.push(durableTurn);
       orderQueuedTurns(queueRef.current);
       updateChat(ownerChatId, (current) => ({
         ...touchChat(current),
         items: current.items.map((item) => item.type === "user" && item.clientTurnId === turn.id
           ? { ...item, composerQueued: true, queueStatus: durableTurn.queueStatus,
               queueEnvelope: { ...item.queueEnvelope, queueId: durableTurn.queueId, sequence: durableTurn.queueSequence } }
           : item),
       }));
       setQueued([...queueRef.current]);
       void persistChatsNow?.().catch(reportChatSaveError);
      void refreshRuntimeRuns(false).catch(() => undefined);
      // The active run may have reached its finally block while the queue
      // request was in flight. In that race, take ownership of this queued
      // turn immediately if this chat no longer has a foreground runner.
       if (admitted && !(options.deliveryMode === "steer" && queueResult?.mode !== "steer")
         && !lane.stopping && !lane.sending && nextQueueTurn(visibleOwnerChatId) === durableTurn) {
         dequeueTurn(durableTurn);
        setQueued([...queueRef.current]);
        lane.arbitration.runnerStarted();
         void submitTurn(durableTurn);
       } else if (!lane.sending && !lane.stopping && nextQueueTurn(visibleOwnerChatId)?.queueStatus === "queued") {
         void resumeQueuedTurns(false, visibleOwnerChatId);
      }
      return "queued";
    }

    trace("submit_direct");
    const chatId = visibleOwnerChatId;
    if (lane.sending) return "not_accepted";
    lane.sending = true;
    lane.stopping = false;
    foregroundChanged();
    let waitingSessionId = "";
    try {
       let next: QueuedTurn | undefined = turn;
      let initialTurnSucceeded = false;
      let isInitialTurn = true;
      while (next !== undefined) {
         const succeeded = await runSingleTurn(
          next.chatId || chatId,
          next,
          { sessionId: next.sessionId, onPendingChild: next.queueId ? undefined : (id) => { waitingSessionId = id; } },
         );
         if (waitingSessionId) break;
         if (!succeeded && next.queueStatus === "waiting_for_resources") {
           if (!queueRef.current.some((item) => item.id === next?.id)) queueRef.current.unshift(next);
           setQueued([...queueRef.current]);
           break;
         }
        if (isInitialTurn) {
          initialTurnSucceeded = succeeded;
          isInitialTurn = false;
        }
        if (lane.stopping) {
          break;
        }
        const queuedCandidate = nextQueueTurn(visibleOwnerChatId);
        if (queuedCandidate?.queueStatus === "queued" && !queuedCandidate.queueId) {
          queueMicrotask(() => void resumeQueuedTurns(false, visibleOwnerChatId));
          break;
        }
        if (queuedCandidate?.queueStatus === "queued" && (await hasPendingParentWorkForTurn(queuedCandidate)
          || lane.stopping || nextQueueTurn(visibleOwnerChatId) !== queuedCandidate)) {
          break;
        }
        next = queuedCandidate?.queueStatus === "queued" ? queuedCandidate : undefined;
        if (next) dequeueTurn(next);
        setQueued([...queueRef.current]);
      }
      if (!waitingSessionId) {
        if (initialTurnSucceeded || lane.stopping) return "started";
        const inputRetained = getChatById(chatId)?.items.some((item) => item.type === "user" && item.clientTurnId === turn.id);
        return inputRetained ? "failed" : "not_accepted";
      }
    } finally {
      setQueued([...queueRef.current]);
      lane.sending = false;
      lane.stopping = false;
      foregroundChanged();
    }
    // Release the rejected foreground turn before the existing queue checks whether it can drain.
    return enqueueFollowupTurn({ ...turn, chatId, sessionId: waitingSessionId, deferredSteer: true });
  }

  async function enqueueFollowupTurn(turn: QueuedTurn): Promise<SubmitTurnResult> {
    const ownerChatId = turn.chatId || ensureActiveChat();
    const ownerChat = getChatById(ownerChatId);
    if (!ownerChat || !followsChatSession(ownerChat, turn.sessionId)) return "not_accepted";
    const active = lanesRef.current.get(ownerChatId)?.turn;
    const projectPath = ownerChat?.projectPath || undefined;
    const queuedTurn: QueuedTurn = {
      ...turn,
      queuedFrom: true,
      chatId: ownerChatId,
      sessionId: turn.sessionId || ownerChat?.sessionId || active?.sessionId || `session-${active?.clientTurnId || turn.id}`,
      projectPath,
      projectType: ownerChat?.projectType || (projectPath ? "unity" : "general"),
      queueLaneId: ownerChatId,
      queueStatus: "queued",
    };
    // Show the composer row during persistence and queue admission. The
    // runnable queue still only receives the result of admission below.
    setQueueTransitions((current) => [...current, { ...queuedTurn, queueTransition: "enqueue" }]);
    try {
      return await persistQueuedFollowup(turn, queuedTurn, ownerChatId);
    } finally {
      setQueueTransitions((current) => current.filter((item) => item.id !== turn.id || item.queueTransition !== "enqueue"));
    }
  }

  async function persistQueuedFollowup(
    turn: QueuedTurn, queuedTurn: QueuedTurn, ownerChatId: string,
  ): Promise<SubmitTurnResult> {
    const lane = foregroundLane(ownerChatId);
    const generation = lane.cancellationGeneration;
    const trace = createSteerDeliveryTrace(traceSteerDelivery, {
      chatId: ownerChatId,
      sessionId: queuedTurn.sessionId,
      clientTurnId: turn.id,
    });
    trace("submit_received", { pendingDispatches: foregroundLane(ownerChatId).pendingDispatches, requestedDeliveryMode: "queue" });
    updateChat(ownerChatId, (current) => {
      const attachmentPayloads = { ...(current.attachmentPayloads || {}) };
      const storedAttachments = turn.attachments.map((attachment) => persistAttachmentReference(attachment, attachmentPayloads));
      const existing = current.items.find((item) => item.type === "user" && item.clientTurnId === turn.id);
      const queuedItem: ConversationItem = {
        ...(existing?.type === "user" ? existing : {}),
        id: existing?.id || `user-${turn.id}`,
        type: "user",
        text: turn.text,
        ...turn.relayAttribution,
        unityCaptureRequested: turn.unityCaptureRequested,
        agentMode: resolveAgentMode(turn.agentMode, turn.planMode),
        plannerRoute: plannerRouteForTurn(turn),
        subAgentRoute: normalizeSubAgentRoute(turn.subAgentRoute),
        planMode: turn.planMode === true,
        attachments: storedAttachments,
        queuedFrom: true,
        composerQueued: true,
        queueStatus: "delivery_unverified",
        clientTurnId: turn.id,
        queueEnvelope: {
          agentMode: resolveAgentMode(turn.agentMode, turn.planMode),
          subAgentRoute: normalizeSubAgentRoute(turn.subAgentRoute),
          planMode: turn.planMode === true,
          provider: turn.provider,
          providerLabel: turn.providerLabel,
          model: turn.model,
          thinkingLevel: turn.thinkingLevel,
          contextLimit: turn.contextLimit,
          projectPath: queuedTurn.projectPath,
          projectType: queuedTurn.projectType,
          sessionId: queuedTurn.sessionId,
          laneId: queuedTurn.queueLaneId,
          computerUseVisualTheme: turn.computerUseVisualTheme,
          computerUseVisualAccent: turn.computerUseVisualAccent,
        },
        createdAt: existing?.type === "user" && existing.createdAt ? existing.createdAt : new Date().toISOString(),
      };
      return {
        ...touchChat(current),
        sessionId: queuedTurn.sessionId || current.sessionId,
        attachmentPayloads: Object.keys(attachmentPayloads).length ? attachmentPayloads : undefined,
        items: existing ? current.items.map((item) => item === existing ? queuedItem : item) : [...current.items, queuedItem],
      };
    });

    const saved = preserveLocalInput(endpoint, ownerChatId, turn.id);
    let enqueueError: unknown;
    let attempted = false;
    const result = await dispatchInOrder(lane, saved, async () => {
      if (generation !== lane.cancellationGeneration || lane.stopping) return null;
      if (waitingForEarlierAdmission(queuedTurn)) return null;
      trace("rpc_started", { requestedDeliveryMode: "queue" });
      const rpcStartedAt = performance.now();
      attempted = true;
      const result = await recordAgentRunQueued(endpoint, {
        chatId: ownerChatId,
        sessionId: queuedTurn.sessionId,
        laneId: queuedTurn.queueLaneId,
        clientTurnId: queuedTurn.id,
        agentMode: queuedTurn.agentMode,
        subAgentRoute: queuedTurn.subAgentRoute,
        planMode: queuedTurn.planMode === true,
        message: queuedTurn.text,
        attachments: serializeChatAttachments(queuedTurn.attachments),
        provider: queuedTurn.provider,
        providerLabel: queuedTurn.providerLabel,
        model: queuedTurn.model,
        thinkingLevel: queuedTurn.thinkingLevel,
        projectPath: queuedTurn.projectPath,
        projectRoot: queuedTurn.projectPath,
        projectType: queuedTurn.projectType,
      }).catch((cause) => {
        enqueueError = cause;
        trace("rpc_failed", {
          requestedDeliveryMode: "queue",
          durationMs: performance.now() - rpcStartedAt,
          errorType: cause instanceof Error ? cause.name : typeof cause,
        });
        return null;
      });
      trace("rpc_ack", {
        requestedDeliveryMode: "queue",
        durationMs: performance.now() - rpcStartedAt,
        accepted: result?.accepted === true,
        mode: result?.mode,
      });
      return result;
    });
    if (generation !== lane.cancellationGeneration || lane.stopping) {
      return withdrawLateAdmission(queuedTurn, ownerChatId, result, attempted);
    }
    if (!attempted) {
      queuedTurn.queueStatus = "queued";
    } else if (!result?.accepted || result.mode !== "followup" || !result.queueId) {
      trace("rpc_rejected", { requestedDeliveryMode: "queue" });
      Object.assign(queuedTurn, rejectedEnqueue(result, enqueueError, "enqueue"));
    } else {
      queuedTurn.queueId = result.queueId;
      queuedTurn.queueSequence = result.sequence;
      queuedTurn.queueStatus = "queued";
    }
    queueRef.current = queueRef.current.filter((candidate) => candidate.id !== queuedTurn.id);
    queueRef.current.push(queuedTurn);
    orderQueuedTurns(queueRef.current);
    setQueued([...queueRef.current]);
    updateChat(ownerChatId, (current) => ({
      ...touchChat(current),
      items: current.items.map((item) => item.type === "user" && item.clientTurnId === queuedTurn.id
        ? {
          ...item,
          queuedFrom: true,
          queueStatus: queuedTurn.queueStatus,
          queueEnvelope: {
            ...item.queueEnvelope,
            queueId: queuedTurn.queueId,
            sequence: queuedTurn.queueSequence,
          },
        }
        : item),
    }));
    const persistStartedAt = performance.now();
    trace("persist_started", { requestedDeliveryMode: "queue" });
    void persistChatsNow?.().then(() => {
      trace("persist_resolved", { requestedDeliveryMode: "queue", waitMs: performance.now() - persistStartedAt });
    }).catch((cause) => {
      trace("persist_rejected", {
        requestedDeliveryMode: "queue",
        waitMs: performance.now() - persistStartedAt,
        errorType: cause instanceof Error ? cause.name : typeof cause,
      });
      // The durable follow-up and in-memory queue row remain authoritative;
      // transcript failure must never erase or relabel accepted work.
      reportChatSaveError(cause);
    });
    if (!isRunning(ownerChatId) && nextQueueTurn(ownerChatId) === queuedTurn) {
      void resumeQueuedTurns(false, ownerChatId);
    }
    // This row owns retries under the original ID, including when the acknowledgement was lost.
    return "queued";
  }

  async function preserveLocalInput(targetEndpoint: string, chatId: string, clientTurnId: string) {
    const owner = getChatById(chatId);
    if (owner) await recordLocalChatInput(targetEndpoint, owner, clientTurnId, isStoredOwner?.(chatId)).catch(reportChatSaveError);
  }

  async function removeQueuedTurn(
    turnId: string, ownerChatId?: string, action: "remove" | "edit" | "steer" = "remove", returnDraft = false,
  ): Promise<boolean> {
    const turn = queueRef.current.find((candidate) => candidate.id === turnId
      && (!ownerChatId || candidate.chatId === ownerChatId));
    if (!turn) return false;
    clearQueueActionError(turn);
    if (!turn.queueId && turn.queueStatus === "delivery_unverified") {
      markQueueActionError(turn, action);
      return false;
    }
    if (turn.queueId) {
      let cancelled: Awaited<ReturnType<typeof cancelAgentRunFollowup>> | null;
      try {
        cancelled = await cancelAgentRunFollowup(endpoint, turn.queueId, {
          sessionId: turn.queueLaneId || turn.chatId || "",
        });
      } catch (cause) {
        markQueueActionError(turn, action, cause);
        return false;
      }
      if (cancelled.status !== "cancelled") {
        markQueueActionError(turn, action);
        return false;
      }
    }
    queueRef.current = queueRef.current.filter((candidate) => candidate.id !== turnId || candidate.chatId !== turn.chatId
      || candidate.sessionId !== turn.sessionId || candidate.queueId !== turn.queueId);
    setQueued([...queueRef.current]);
    const chatId = turn.chatId || turn.queueLaneId;
    if (chatId) {
      updateChat(chatId, (current) => {
        const ownsInput = (item: ConversationItem): item is Extract<ConversationItem, { type: "user" }> =>
          item.type === "user" && item.clientTurnId === turnId && (turn.staleBranch
            ? item.queueEnvelope?.sessionId === turn.sessionId && item.queueEnvelope?.queueId === turn.queueId
            : followsChatSession(current, turn.sessionId));
        if (!current.items.some(ownsInput)) return current;
        return {
          ...touchChat(current),
          items: returnDraft
            ? current.items.map(item => ownsInput(item) ? { ...item, composerQueued: true, queueStatus: "cancelled" } : item)
            : current.items.filter(item => !ownsInput(item)),
        };
      });
      const owner = getChatById(chatId);
      if (!returnDraft && owner) await forgetLocalChatInputs(endpoint, owner, new Set([turnId])).catch(reportChatSaveError);
      const saved = persistChatsNow?.().catch(reportChatSaveError);
      if (action === "steer") await saved;
    }
    if (turn.staleBranch && turn.chatId) void resumeQueuedTurns(false, turn.chatId);
    return true;
  }

  async function editQueuedTurn(turnId: string, ownerChatId?: string): Promise<QueuedTurn | null> {
    const current = queueRef.current.find((candidate) => candidate.id === turnId
      && (!ownerChatId || candidate.chatId === ownerChatId));
    if (!current || !await removeQueuedTurn(turnId, ownerChatId, "edit")) return null;
    // Editing withdraws the queued send; only a new composer submission sends it again.
    return current;
  }

  async function steerQueuedTurn(turnId: string, ownerChatId?: string): Promise<SubmitTurnResult> {
    const current = queueRef.current.find((candidate) => candidate.id === turnId
      && (!ownerChatId || candidate.chatId === ownerChatId));
    if (!current || current.staleBranch) return "failed";
    const chatId = current.chatId || current.queueLaneId;
    const actionKey = `${chatId || ""}\n${turnId}`;
    if (!chatId || steeringQueuedIdsRef.current.has(actionKey)) return "failed";
    steeringQueuedIdsRef.current.add(actionKey);
    try {
      const owner = getChatById(chatId);
      const saved = owner?.items.find(item => item.type === "user" && item.clientTurnId === turnId);
      if (!owner || !followsChatSession(owner, current.sessionId) || saved?.type !== "user"
        || (saved.queueEnvelope?.sessionId && saved.queueEnvelope.sessionId !== current.sessionId)) return "failed";
      const attachments = resolveAttachmentPayloadReferences(current.attachments, owner.attachmentPayloads);
      // A cross-chat agent relay is replayed with its attribution and authorization boundary.
      // Normal user inputs stay on the original durable row until the current turn accepts them.
      if (relayAttribution(saved)) {
        if (!await removeQueuedTurn(turnId, ownerChatId, "steer")) return "failed";
        return submitTurn({
          ...current, ...replayInputIdentity(saved, "retry"), text: displayedUserMessageText(saved), attachments,
          queueId: undefined, queueSequence: undefined, queueStatus: undefined, queuedFrom: false,
        }, { deliveryMode: "steer" });
      }
      return await submitTurn({ ...current, attachments, queuedFrom: false }, { deliveryMode: "steer" });
    } finally {
      steeringQueuedIdsRef.current.delete(actionKey);
    }
  }

  async function runTurnNow(chatId: string, turn: QueuedTurn, options?: RunSingleTurnOptions) {
    const lane = foregroundLane(chatId);
    if (lane.sending) {
      setError(t("chat.cannotActionWhileRunning"), chatId);
      return false;
    }
    lane.sending = true;
    lane.stopping = false;
    foregroundChanged();
    try {
      return await runSingleTurn(chatId, turn, options);
    } finally {
       setQueued([...queueRef.current]);
      lane.sending = false;
      lane.stopping = false;
      foregroundChanged();
    }
  }

  async function runBackgroundTurn(chatId: string, turn: QueuedTurn): Promise<boolean> {
    const chat = getChatById(chatId);
    const scopeKey = `${turn.sessionId || chat?.sessionId || ""}:${turn.projectPath || chat?.projectPath || ""}`;
    const scopeCount = [...backgroundTurnAbortRefs.current.keys()].filter((id) => id.startsWith(`${scopeKey}:`)).length;
    if (
      !turn.goalDelivery?.deliveryId
      || [...backgroundTurnAbortRefs.current.keys()].some((id) => id.endsWith(`:${turn.id}`))
      || backgroundTurnAbortRefs.current.size >= MAX_BACKGROUND_TURNS
      || scopeCount >= MAX_BACKGROUND_TURNS_PER_SCOPE
    ) {
      return false;
    }
    const abortController = new AbortController();
    backgroundTurnAbortRefs.current.set(`${scopeKey}:${turn.id}`, abortController);
    try {
      return await runSingleTurn(chatId, turn, {
        background: true,
        abortController,
        baseItems: readContextChat ? undefined : stripTransientConversationItems(chat?.items || []),
        sessionId: turn.sessionId || chat?.sessionId || undefined,
      });
    } finally {
      backgroundTurnAbortRefs.current.delete(`${scopeKey}:${turn.id}`);
    }
  }

  async function runSingleTurn(chatId: string, turn: QueuedTurn, options?: InternalRunSingleTurnOptions): Promise<boolean> {
    const startedAt = Date.now();
    const background = options?.background === true;
    const lane = background ? undefined : foregroundLane(chatId);
    const presentingFollowup = !background && Boolean(turn.queueId);
    const finishPresentation = () => {
      if (presentingFollowup) setQueueTransitions((current) => current.filter(
        (item) => item.id !== turn.id || item.queueTransition !== "dispatch",
      ));
    };
    if (presentingFollowup) {
      setQueueTransitions((current) => [...current, { ...turn, chatId, queueTransition: "dispatch" }]);
    }
    const abortController = options?.abortController || new AbortController();
    let userItemId = "";
    let chatSessionId = "";
    let runtimeRequestStarted = false;
    let savingBeforeDispatch = false;
    let followup: FollowupAdmission | undefined;
    let retryEnvelope: QueueEnvelope;
    let completedPublicReply: AgentRuntimeResponse | undefined;
    if (lane) {
      lane.controller = abortController;
      lane.turn = {
        chatId,
        clientTurnId: turn.id,
        text: turn.text,
        agentMode: resolveAgentMode(turn.agentMode, turn.planMode),
        subAgentRoute: normalizeSubAgentRoute(turn.subAgentRoute),
        planMode: turn.planMode === true,
        startedAt,
        providerLabel: turn.providerLabel,
        model: turn.model,
      };
      foregroundChanged();
    }
    try {
      if (loadChat && !getChatById(chatId) && !await loadChat(chatId)) {
        throw new Error(t("chat.sessionRestoreFailed"));
      }
      let targetEndpoint = endpoint;
      if (!runtimeConnected) {
        const readyEndpoint = await startRuntime();
        if (!readyEndpoint) {
          if (background) throw new Error(t("agent.coreDisconnectedSend"));
          if (turn.queueId) turn.queueStatus = "waiting_for_resources";
          return false;
        }
        targetEndpoint = readyEndpoint;
      }
      // A durable queue row owns its native branch. Let the runtime compact
      // that branch rather than resetting the session during preparation.
      const pinnedQueueSession = presentingFollowup ? turn.sessionId : undefined;
      const backgroundContext = background && readContextChat ? await readContextChat(chatId, abortController.signal) : undefined;
      const prepared = backgroundContext ? { baseItems: stripTransientConversationItems(backgroundContext.items),
        sessionId: options?.sessionId || backgroundContext.sessionId,
        attachmentPayloads: backgroundContext.attachmentPayloads, compactedAttachmentRefs: backgroundContext.compactedAttachmentRefs }
        : !options?.baseItems && prepareTurnContext
        ? await prepareTurnContext({
            endpoint: targetEndpoint,
            chatId,
            turn,
            signal: abortController.signal,
            pinnedSessionId: pinnedQueueSession,
          })
        : null;
      if (abortController.signal.aborted) throw new Error("Request cancelled.");
      const chat = getChatById(chatId);
      if (pinnedQueueSession && (!chat || !followsChatSession(chat, pinnedQueueSession))) {
        throw new ApiError("Queued work could not be matched to one existing chat.", 409, {
          code: "followup_admission_rejected",
        });
      }
      const request = prepareTurnRequest({
        chat, chatId, turn, startedAt, background, pinnedQueueSession, prepared, options, t,
      });
      const { baseItems, shouldGenerateTitle, chatAgentName, history, requestAttachments,
        messageForModel, inputItem, storeInputItem } = request;
      chatSessionId = request.chatSessionId;
      if (presentingFollowup) followup = { admitted: false };
      userItemId = inputItem.id;
      const streamingItem: ConversationItem = {
        id: `stream-${turn.id}`,
        type: "streaming",
        clientTurnId: turn.id,
        text: "",
        phase: "preparing",
        providerLabel: turn.providerLabel,
        model: turn.model,
        createdAt: new Date(startedAt).toISOString(),
      };
      const message = turn.text;
      const inputTitle = turn.goalDelivery ? t("chat.backgroundGoalResumed")
        : message.length > 24 ? `${message.slice(0, 24)}...` : message;
      if (!background) {
        const prefix = options?.baseItems && new Set(options.baseItems.map(item => item.id));
        updateChat(chatId, (current) => {
          const attachmentPayloads = { ...(current.attachmentPayloads || {}) };
          const storedInputItem = storeInputItem(attachmentPayloads);
          const items = stripTransientConversationItems(prefix && markBranchWrite ? current.items.filter(item => prefix.has(item.id))
            : options?.baseItems ?? current.items).filter(
            (item) => item.id !== inputItem.id && item.id !== turn.goalDelivery?.agentItemId,
          );
          // A failed admission must leave the head ahead of later local inputs,
          // even when none of them has received a server sequence yet.
          const pending = presentingFollowup ? items.filter(item => item.type === "user" && item.composerQueued) : [];
          return {
            ...touchChat(current),
            sessionId: chatSessionId,
            title: current.title || inputTitle,
            titleSource: current.title ? current.titleSource : "auto",
            attachmentPayloads: Object.keys(attachmentPayloads).length ? attachmentPayloads : undefined,
            items: [
              ...(pending.length ? items.filter(item => item.type !== "user" || !item.composerQueued) : items),
              storedInputItem,
              streamingItem,
              ...pending,
            ],
          };
        });
        if (options?.baseItems) {
          // A historical edit or retry replaces the chat branch.
          if (options.restoreOnFailure && prefix) markBranchWrite?.(chatId, turn.id, false, prefix);
          savingBeforeDispatch = true;
          await persistChatsNow(chatId);
          savingBeforeDispatch = false;
        } else {
          await preserveLocalInput(targetEndpoint, chatId, turn.id);
          void persistChatsNow().catch(reportChatSaveError);
        }
      }
      if (abortController.signal.aborted) throw new Error("Request cancelled.");
      if (!background && getChatById(chatId)?.sessionId !== chatSessionId) {
        throw new AgentTurnDeliveryUnconfirmedError("The chat changed before the Agent turn could start.");
      }
      runtimeRequestStarted = true;
      // Only orchestrated work keeps the original planner through queue replay.
      const useCurrentModel = !background && turn.agentMode !== "orchestrator" && Boolean(turn.queuedFrom || turn.queueId);
      const confirmProviderConnection = useCurrentModel ? undefined
        : bindRuntimeProviderConnection?.(targetEndpoint, turn.provider, turn.model);
      const owner: DispatchedTurn = { chatId, clientTurnId: turn.id, sessionId: chatSessionId,
        endpoint: targetEndpoint, confirmProviderConnection, followup };
      if (lane) {
        const activeTurn = lane.turn;
        if (activeTurn?.clientTurnId === turn.id && activeTurn.sessionId !== chatSessionId) {
          lane.turn = { ...activeTurn, sessionId: chatSessionId };
          foregroundChanged();
        }
        lane.dispatched = owner;
      }
      const resolvedMode = resolveAgentMode(turn.agentMode, turn.planMode);
      const effectiveSubAgentRoute = resolvedMode === "plan"
        ? undefined
        : normalizeSubAgentRoute(turn.subAgentRoute);
      if (presentingFollowup && inputItem.type === "user") retryEnvelope = inputItem.queueEnvelope;
      const response = await sendAgentMessage(targetEndpoint, messageForModel, chatSessionId || undefined, history, chatAgentName, {
        signal: abortController.signal,
        agentMode: resolvedMode,
        subAgentRoute: effectiveSubAgentRoute,
        thinkingLevel: turn.thinkingLevel,
        planMode: resolvedMode === "plan",
        attachments: serializeChatAttachments(requestAttachments),
        chatId,
        projectPath: chat?.projectPath || undefined,
        projectType: chat?.projectType || (chat?.projectPath ? "unity" : "general"),
        ...(!useCurrentModel && {
          provider: turn.provider, providerLabel: turn.providerLabel, model: turn.model, contextLimit: turn.contextLimit,
        }),
        maxAgenticTurns: background ? DEFAULT_BACKGROUND_MAX_AGENTIC_TURNS : undefined,
        clientTurnId: turn.id,
        goalDeliveryId: turn.goalDelivery?.deliveryId,
        computerUseVisualTheme: turn.computerUseVisualTheme,
         computerUseVisualAccent: turn.computerUseVisualAccent,
         followupQueueId: turn.queueId,
         followupLaneId: turn.queueLaneId || turn.chatId,
         compactionRecovery: collectCompactionRecovery(baseItems),
         compactionRecoveryRefs: [
           ...(chat?.compactionRecoveryRefs || []),
           ...baseItems.flatMap(item => item.type === "agent" && item.response.contextCompaction?.recoveryTurn
             ? [item.response.contextCompaction.recoveryTurn] : []),
         ],
        });
      if (isCancelledRuntimeResponse(response) || (response.ok && !response.plan.plannerFailure
        && response.plan.nextStep !== "planner_failed")) retryEnvelope = undefined;
      const { responseSessionId, responseTurnId } = identifyTurnReceipt(owner, response);
      owner.turnId = responseTurnId;
      if (!background && getChatById(chatId)?.sessionId !== owner.sessionId) return false;
      if (followup && !followup.admitted) {
        applyFollowupReceipt({
          sessionId: responseSessionId,
          clientTurnId: response.clientTurnId,
          turnId: responseTurnId,
          startedAt: response.startedAt,
        });
        if (!followup.admitted) throw new AgentTurnDeliveryUnconfirmedError("Follow-up delivery could not be confirmed.");
      }
      if (response.ok && response.plan?.planner === "llm" && !response.plan.plannerFailure) {
        confirmProviderConnection?.();
      }
      const steer = classifySteerReceipt(response, steerIntentRef.current, chatId, chatSessionId);
      if (settleSteerQueue(steer, steerIntentRef.current, queueRef.current)) setQueued([...queueRef.current]);
      const providerUnavailable = response.backgroundGoalSkipped === true
        && response.status === "provider_unreachable"
        && Boolean(response.providerWarningKey);
      const backgroundCapacityDeferred = response.backgroundGoalDeferred === true
        && response.status === "background_capacity";
      if (
        (providerUnavailable || backgroundCapacityDeferred)
        && Boolean(turn.goalDelivery?.deliveryId)
        && response.goalDeliveryId === turn.goalDelivery?.deliveryId
      ) {
        const transientRemoved = clearTurnTransientItems(chatId, turn.id, inputItem.id);
        if (transientRemoved && persistChatsNow) {
          await persistChatsNow().catch(() => undefined);
        }
        refreshBackgroundGoals();
        await Promise.allSettled([
          refresh(targetEndpoint),
          refreshRuntimeRuns(false, targetEndpoint),
        ]);
        return false;
      }
      const elapsedSeconds = Math.max(1, Math.round((Date.now() - startedAt) / 1000));
      const contextUnderPressure = contextPressureRatio(response.contextCompaction) !== undefined;
      if (background) {
        const responseRecovery = mergeCompactionRecovery(response.contextCompaction?.recovery);
        // Persist runtime facts and its original reply; localization belongs to the card.
        const durableTimeline = materializeRuntimeTimeline(response);
        const durableFields = chatTurnFields(response, durableTimeline);
        const responseItemId = turn.goalDelivery?.agentItemId || response.turnId || response.turn_id;
        updateChat(chatId, (current) => {
          if (current.sessionId && current.sessionId !== chatSessionId) return current;
          const attachmentPayloads = { ...(current.attachmentPayloads || {}) };
          const storedInputItem = storeInputItem(attachmentPayloads);
          return {
            ...touchChat(applyContextPressureReceipt(current, response.contextCompaction, responseTurnId)),
            sessionId: chatSessionId,
            title: current.title || inputTitle,
            titleSource: current.title ? current.titleSource : "auto",
            attachmentPayloads: Object.keys(attachmentPayloads).length ? attachmentPayloads : undefined,
            items: [
              ...current.items.filter(
                (item) => item.id !== inputItem.id
                  && item.id !== responseItemId
                  && !(item.type === "streaming" && item.clientTurnId === turn.id),
              ),
              storedInputItem,
              {
                id: responseItemId,
                type: "agent",
                ...durableFields,
                elapsedSeconds,
                providerLabel: turn.providerLabel,
                model: turn.model,
                compactionRecovery: responseRecovery,
                ...(response.completedAt ? { completedAt: response.completedAt } : {}),
              },
            ],
          };
        });
        if (contextUnderPressure) void persistChatsNow?.().catch(reportChatSaveError);
        await Promise.allSettled([
          refresh(targetEndpoint),
          refreshRuntimeRuns(false, targetEndpoint),
        ]);
        return true;
      }
      let midTurnCompactionApplied = false;
      const compactSource = response.contextCompaction?.applied && readContextChat
        ? await readContextChat(chatId).catch(() => undefined) : undefined;
      updateChat(chatId, (current) => {
        const result = applyRuntimeResponseToChat(current, {
          turn, response, responseTurnId, startedAt, elapsedSeconds, request, steer, compactSource, touchChat, t,
        });
        midTurnCompactionApplied = result.midTurnCompactionApplied;
        return result.chat;
      });
      if (lane?.stopping && steer.deferredSteerFollowups.size) void cancelQueuedTurns(chatId);
      if (!contextUnderPressure && shouldGenerateTitle && !abortController.signal.aborted && !owner.stopAcknowledgement
        && canRequestChatTitleAfterTurn(response)) {
        const fallbackTitle = message.length > 24 ? `${message.slice(0, 24)}...` : message;
        void maybeGenerateChatTitle(targetEndpoint, chatId, chatSessionId, turn, fallbackTitle);
      }
      if ((midTurnCompactionApplied || contextUnderPressure) && persistChatsNow) {
        void persistChatsNow().catch(reportChatSaveError);
      }
      if (response.dispatchStopped) {
        void Promise.allSettled([refresh(targetEndpoint), refreshRuntimeRuns(false, targetEndpoint)]);
        return false;
      }
      await refresh(targetEndpoint);
      await refreshRuntimeRuns(false, targetEndpoint);
      if (!contextUnderPressure && turn.onCompletedReply && !lane?.stopping && !abortController.signal.aborted
        && !owner.stopAcknowledgement && hasEndedForInputPrediction(response)) {
        completedPublicReply = response;
      }
      return true;
    } catch (cause) {
      const text = cause instanceof Error ? cause.message : String(cause);
      // A broken/aborted response channel does not prove backend cancellation.
      // Preserve its accepted dialogue as an interrupted transport placeholder;
      // the exact runtime receipt owns the eventual execution status.
      const interrupted = cause instanceof AgentTurnDeliveryUnconfirmedError
        || abortController.signal.aborted || text === "Request cancelled.";
      const stopped = lane?.dispatched?.clientTurnId === turn.id && lane.dispatched.sessionId === chatSessionId
        ? lane.dispatched.stopAcknowledgement : undefined;
      const deferredCode = "sub_agent_parent_delivery_pending";
      if (options?.onPendingChild && runtimeRequestStarted && !abortController.signal.aborted
        && (cause === deferredCode || (cause instanceof ApiError && cause.status === 409
          && (cause.code === deferredCode || cause.detail === deferredCode)))) {
        options.onPendingChild(chatSessionId);
        return false;
      }
      const queueFailure = cause instanceof ApiError
        ? cause.code || (cause.detail as { code?: string } | undefined)?.code : undefined;
      if (!runtimeRequestStarted && lane?.stopping && !presentingFollowup) {
        if (clearTurnTransientItems(chatId, turn.id, userItemId)) {
          const chat = getChatById(chatId);
          if (chat) await forgetLocalChatInputs(endpoint, chat, new Set([turn.id])).catch(reportChatSaveError);
          void persistChatsNow().catch(reportChatSaveError);
        }
        return false;
      }
      if (presentingFollowup && !followup?.admitted) {
        const rejected = queueFailure === "followup_admission_rejected";
        const notReady = queueFailure === "followup_queue_not_ready" || text.includes("followup_queue_not_ready");
        const status = rejected || (!runtimeRequestStarted && abortController.signal.aborted) ? "paused"
          : !runtimeRequestStarted || notReady ? "waiting_for_resources" : "delivery_unverified";
        turn.queueStatus = status;
        const queueOwner = getChatById(chatId);
        const staleBranch = !queueOwner || !followsChatSession(queueOwner, turn.sessionId);
        queueRef.current = [{ ...turn, chatId, staleBranch }, ...queueRef.current.filter((item) => item.id !== turn.id
          || item.chatId !== chatId || item.sessionId !== turn.sessionId)];
        setQueued([...queueRef.current]);
        updateChat(chatId, (current) => !followsChatSession(current, turn.sessionId) ? current : ({
          ...touchChat(current),
          items: current.items.map((item) => item.type === "user" && item.clientTurnId === turn.id
            ? { ...item, queuedFrom: true, composerQueued: true, queueStatus: status }
            : item),
        }));
        if (lane?.stopping && !runtimeRequestStarted) {
          if (!await removeQueuedTurn(turn.id, chatId, "remove", true)) setError(t("chat.queueCancellationFailed"), chatId);
          return false;
        }
        if (savingBeforeDispatch) reportChatSaveError(cause);
        else if (!abortController.signal.aborted && !notReady) {
          setError(t(rejected ? "chat.queuedMessagePaused" : "chat.queuedDeliveryUnconfirmed"), chatId);
        }
        void persistChatsNow().catch(reportChatSaveError);
        return false;
      }
      if (!background) {
        const chat = getChatById(chatId);
        const settlement = settleTerminalSteerDelivery(
          chat?.items || [],
          steerIntentRef.current,
          { chatId, sessionId: chatSessionId || turn.sessionId },
        );
        if (settlement.settledIds.length) {
          const unverifiedIds = new Set(settlement.settledIds);
          updateChat(chatId, (current) => ({
            ...touchChat(current),
            items: current.items.map((item) => item.type === "user" && unverifiedIds.has(item.clientTurnId || "")
              ? { ...item, queuedFrom: true, queueStatus: "delivery_unverified" }
              : item),
          }));
          if (persistChatsNow && !stopped) await persistChatsNow().catch(() => undefined);
        }
      }
      if (background) {
        const transientRemoved = clearTurnTransientItems(chatId, turn.id, userItemId);
        if (transientRemoved && persistChatsNow) {
          await persistChatsNow().catch(() => undefined);
        }
        refreshBackgroundGoals();
        await Promise.allSettled([
          refresh(endpoint),
          refreshRuntimeRuns(false, endpoint),
        ]);
        return false;
      }
      if (interrupted) {
        updateChat(chatId, (current) => interruptTurn(current, chatSessionId, turn.id, startedAt, text, stopped, touchChat));
        if (persistChatsNow) {
          if (stopped) void persistChatsNow().catch(reportChatSaveError);
          else await persistChatsNow().catch(() => undefined);
        }
        if (isRuntimeSessionVerificationError(text)) handleRuntimeSessionFailure(text);
        return false;
      }
      const sessionFailure = isRuntimeSessionVerificationError(text);
      if (savingBeforeDispatch) reportChatSaveError(cause);
      if (options?.restoreOnFailure) {
        const snapshot = options.restoreOnFailure;
        const prefix = new Set(options.baseItems?.map(item => item.id));
        markBranchWrite?.(chatId, turn.id, true, prefix);
        updateChat(chatId, (current) => current.sessionId !== chatSessionId ? current : ({
          ...current,
          sessionId: snapshot.sessionId,
          title: snapshot.title || current.title,
          updatedAt: snapshot.updatedAt || current.updatedAt,
          items: markBranchWrite ? [...stripTransientConversationItems(current.items).filter(item => prefix.has(item.id)),
            ...snapshot.items.filter(item => !prefix.has(item.id))] : stripTransientConversationItems(snapshot.items),
        }));
        if (!savingBeforeDispatch && !sessionFailure) {
          if (options.onFailure) options.onFailure(text);
          else setError(t(runtimeRequestStarted ? "chat.runError" : "chat.sendNotStarted"), chatId);
        }
      } else {
        updateChat(chatId, (current) => {
          return failTurn(current, {
            chatSessionId, clientTurnId: turn.id, startedAt, cause, text, runtimeRequestStarted,
            hideFailure: savingBeforeDispatch || sessionFailure, touchChat, t,
          });
        });
      }
      if (sessionFailure) handleRuntimeSessionFailure(text);
      return false;
    } finally {
      updateChat(chatId, (current) => {
        if (current.sessionId !== chatSessionId) return current;
        const items = current.items.filter(
          (item) => item.type !== "streaming" || item.clientTurnId !== turn.id,
        );
        return items.length === current.items.length ? current : { ...current, items };
      });
      // A run can start without the model accepting its input. Only the original
      // paused queue entry authorizes a manual retry, not a generic turn error.
      if (retryEnvelope && !lane?.stopping && !abortController.signal.aborted) {
        const result = await listAgentRunFollowups(endpoint, { sessionId: retryEnvelope.laneId, includeTerminal: false })
          .catch(() => undefined);
        const chat = getChatById(chatId);
        if (!lane?.stopping && !abortController.signal.aborted && chat?.sessionId === chatSessionId
          && result?.items.some(entry => entry.queueId === turn.queueId && entry.clientTurnId === turn.id
            && entry.status === "paused" && entry.runtimeSessionId === chatSessionId)) {
          const paused = { ...turn, chatId, queueStatus: "paused" as const };
          queueRef.current = [paused, ...queueRef.current.filter(item => item.queueId !== turn.queueId)];
          markQueuedTurnStatus(paused, "paused", retryEnvelope);
        }
      }
      if (lane?.controller === abortController) {
        lane.controller = undefined;
        lane.dispatched = undefined;
        lane.turn = undefined;
        foregroundChanged();
      }
      finishPresentation();
      if (completedPublicReply && turn.onCompletedReply) {
        const response = completedPublicReply;
        const onCompletedReply = turn.onCompletedReply;
        // Let the owning lane settle before running the independent suggestion.
        void Promise.resolve().then(() => {
          const publicReply = visibleAgentDialogueText(response);
          if (publicReply.trim()) onCompletedReply(publicReply, chatSessionId, response.turnId || response.turn_id);
        }).catch(() => undefined);
      }
    }
  }

  function stopCurrentRun(ownerChatId?: string): boolean {
    const active = [...lanesRef.current.values()].filter((lane) => lane.turn);
    const lane = ownerChatId ? lanesRef.current.get(ownerChatId) : active.length === 1 ? active[0] : undefined;
    const current = lane?.turn;
    if (!lane || !current) return false;
    if (lane.stopping) return true;
    lane.stopping = true;
    foregroundChanged();
    void cancelQueuedTurns(current.chatId);
    // React state can lag while a send completes; the ref is the CAS owner
    // for the currently active turn and avoids cancelling a stale turn.
    const controller = lane.controller;
    if (controller && !lane.dispatched) {
      // No backend turn has been dispatched yet. Stop local preparation and
      // let the pre-dispatch signal check prevent admission after pending I/O.
      controller.abort();
      return true;
    }
    const owner = lane.dispatched;
    if (owner && owner.chatId === current.chatId && owner.clientTurnId === current.clientTurnId) {
      const { chatId, clientTurnId, sessionId } = owner;
      const showStopping = (stopping: boolean) => updateChat(chatId, (chat) => chat.sessionId === sessionId
        ? markRuntimeStreamStopping(chat, clientTurnId, stopping) : chat);
      showStopping(true);
      const rejectStop = () => {
        if (lane.dispatched !== owner) return;
        lane.stopping = false;
        foregroundChanged();
        showStopping(false);
        setError(t("chat.stopUnconfirmed"), chatId);
      };
      void requestAgentRunCancel(owner.endpoint, {
        sessionId,
        clientTurnId,
        ...(owner.turnId ? { turnId: owner.turnId } : {}),
        reason: "user_stop",
      })
        .then((result) => {
          if (!result.ok) {
            rejectStop();
          } else if (result.dispatchStopped && lane.dispatched === owner) {
            owner.stopAcknowledgement = {
              turnId: owner.turnId || result.turnId || result.event?.turnId,
              unityWriteMayHaveExecuted: result.unityWriteMayHaveExecuted === true,
            };
            if (result.waitingForStep) {
              owner.waitingForStep = true;
              foregroundChanged();
            } else {
              controller?.abort();
            }
          }
          void refreshRuntimeRuns(false, owner.endpoint).catch(() => undefined);
        }, rejectStop);
    }
    return true;
  }

  const foreground = [...lanesRef.current.values()].flatMap((lane) =>
    lane.turn ? [{ turn: lane.turn, stopRequested: lane.stopping, waitingForStep: lane.dispatched?.waitingForStep }] : []);
  return {
    sending: isRunning(),
    queued: visibleQueue,
    foreground,
    isRunning,
    submitTurn,
    editQueuedTurn,
    removeQueuedTurn,
    steerQueuedTurn,
    runTurnNow,
    runBackgroundTurn,
    stopCurrentRun,
    resumeQueuedTurns,
    cancelQueuedTurns,
    applyRuntimeDelta,
    applyFollowupReceipt,
  };
}
