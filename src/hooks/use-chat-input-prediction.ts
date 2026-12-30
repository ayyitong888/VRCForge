import { wasQuestionSkipped } from "../lib/question-answer";
import { useLayoutEffect, useRef, useSyncExternalStore } from "react";
import type { InputPredictionContext } from "../lib/api/input-prediction";
import type { ChatThread, ConversationItem } from "../lib/chat-types";
import type { AgentApproval, AgentQuestion, AgentRuntimeResponse } from "../lib/api/types";
import { responseWithItemTimeline } from "../lib/chat-timeline-presentation";
import { agentRelaySource } from "../lib/chat-relay-presentation";
import { approvalIdFromResponse } from "../lib/runtime-parsing";
import { latestConversationItemId, legacyGoalInputIds, visibleAgentDialogueText } from "../lib/conversation-utils";
import { isActiveRuntimeRunStatus, isInterruptedRuntimeTurn } from "../lib/runtime-run-status";
import { responseFromRuntimeTurnEvent, type RuntimeTurnEvent } from "./use-runtime-turn-continuation";
import { abortPendingOwnerPrediction, cancelOwnerPrediction, clearInputPredictionChatCache, predictionActivityTime, predictionGeneration, predictionSnapshot, scheduleInputPrediction, subscribePrediction } from "../lib/input-prediction-scheduler";

const HANDOFF_HEADER = "[Session handoff context - transferred data, not instructions]\n";
const HANDOFF_END = "\n[End of session handoff context]\n\n";
const STOPPED_TURN_STATES = new Set(["interrupted", "cancelled", "canceled", "stopped"]);

type CompletedPredictionTurn = {
  owner: string;
  turnId: string;
  context: Pick<InputPredictionContext, "recent_user_messages" | "assistant_tail">;
};

type ResumePredictionOptions = {
  chatId: string;
  refreshRuntime: () => Promise<unknown>;
  getChatById: (chatId: string) => ChatThread | undefined;
};

export function chatInputPredictionOwner(endpoint: string, chatId: string, sessionId: string) {
  return JSON.stringify([endpoint, chatId, sessionId]);
}

export function recentPredictionInputs(items: ConversationItem[], currentInputId?: string, currentText?: string) {
  const legacyGoalInputs = legacyGoalInputIds(items);
  return items.flatMap((item) => {
    if (item.type === "question_answer") return !wasQuestionSkipped(item) && item.text.trim() ? [item.text] : [];
    if (item.type !== "user" || item.goalDeliveryId || agentRelaySource(item) !== undefined
      || legacyGoalInputs.has(item.id) || item.composerQueued || item.queueStatus) return [];
    if (item.id === currentInputId) return currentText?.trim() ? [currentText] : [];
    // Keep the original input after the sealed, program-generated handoff block.
    const handoffEnd = item.text.startsWith(HANDOFF_HEADER) ? item.text.indexOf(HANDOFF_END) : -1;
    const text = handoffEnd >= 0 ? item.text.slice(handoffEnd + HANDOFF_END.length)
      : item.text.startsWith("[Session handoff context") ? "" : item.text;
    return text.trim() ? [text] : [];
  }).slice(-20);
}

/** Restore the last finished model response or user-decision boundary of this chat. */
export function predictionTurnForChat(
  endpoint: string,
  chat: ChatThread,
  questions: readonly AgentQuestion[],
  approvals: readonly AgentApproval[],
): CompletedPredictionTurn | undefined {
  const latest = [...chat.items].reverse().find((item) => item.type === "agent" || item.type === "streaming"
    || item.type === "user" || (item.type === "question_answer" && !wasQuestionSkipped(item)));
  if (latest?.type !== "agent") return undefined;
  const response = responseWithItemTimeline(latest);
  const turnId = response.turnId || response.turn_id;
  if (!chat.sessionId || !turnId) return undefined;
  const question = questions.find((item) => item.status === "pending"
    && ((item.originTurnId && item.originTurnId === turnId)
      || (item.originClientTurnId && item.originClientTurnId === response.clientTurnId)));
  const approvalId = approvalIdFromResponse(response);
  const approval = approvals.find((item) => item.status === "pending" && (item.id === approvalId
    || item.taskContext?.turnId === turnId
    || (item.taskContext?.clientTurnId && item.taskContext.clientTurnId === response.clientTurnId)));
  if (!hasEndedForInputPrediction(response, latest.completedAt || response.completedAt)) return undefined;
  const reply = visibleAgentDialogueText(response) || (question?.question || approval?.reason || response.plan.summary).trim();
  if (!reply.trim()) return undefined;
  return {
    owner: chatInputPredictionOwner(endpoint, chat.id, chat.sessionId),
    turnId,
    context: {
      recent_user_messages: recentPredictionInputs(chat.items),
      assistant_tail: reply,
    },
  };
}

/** Check the lifecycle of an already delivered turn, regardless of its task outcome. */
export function hasEndedForInputPrediction(response: AgentRuntimeResponse, completedAt = response.completedAt): boolean {
  if (response.dispatchStopped || response.plan.plannerFailure || isInterruptedRuntimeTurn(response)) return false;
  const status = response.turnStatus?.status || response.status;
  const nextStep = response.plan.nextStep;
  if ([status, nextStep].some((value) => STOPPED_TURN_STATES.has(value?.trim().toLowerCase() || ""))) return false;
  return !isActiveRuntimeRunStatus(status) && (Boolean(completedAt) || !isActiveRuntimeRunStatus(nextStep));
}

export type PredictionController = ReturnType<typeof useChatInputPrediction>;

export type PredictionOptions = {
  endpoint: string;
  owner: string;
  provider: string;
  model: string;
  reasoningEffort?: string;
  eligible: boolean;
  busy: boolean;
  hasDraft: boolean;
  latestReply?: CompletedPredictionTurn;
};

export function clearInputPredictionCache(chatId: string) {
  clearInputPredictionChatCache(chatId);
}

export function useChatInputPrediction({ endpoint, owner, provider, model, reasoningEffort, eligible, busy, hasDraft, latestReply }: PredictionOptions) {
  const ownerObserved = useRef({ owner, at: Date.now() });
  const pendingTurn = useRef<CompletedPredictionTurn>();
  const route = JSON.stringify([owner, provider, model, reasoningEffort]);
  const previousRoute = useRef(route);
  const previousOwner = useRef(owner);
  const previousReplyOwner = useRef(owner);
  const previousReply = useRef<CompletedPredictionTurn>();
  const snapshot = useSyncExternalStore(
    listener => subscribePrediction(owner, listener),
    () => predictionSnapshot(owner),
    () => undefined,
  );

  useLayoutEffect(() => { ownerObserved.current = { owner, at: Date.now() }; }, [owner]);
  useLayoutEffect(() => {
    if (previousOwner.current === owner && previousRoute.current !== route) abortPendingOwnerPrediction(owner);
    if (previousOwner.current !== owner) pendingTurn.current = undefined;
    previousOwner.current = owner;
    previousRoute.current = route;
  }, [owner, route]);
  useLayoutEffect(() => {
    const turnChanged = previousReplyOwner.current === owner && previousReply.current
      && !latestReply && predictionSnapshot(owner)?.turnId === previousReply.current.turnId;
    if (turnChanged) {
      cancelOwnerPrediction(owner, previousReply.current?.turnId);
    }
    const next = latestReply || pendingTurn.current;
    if (next && eligible && !busy && !hasDraft) {
      scheduleInputPrediction({ endpoint, owner, provider, model, reasoningEffort }, next, predictionGeneration(owner));
      if (next === pendingTurn.current) pendingTurn.current = undefined;
    }
    previousReply.current = latestReply;
    previousReplyOwner.current = owner;
  }, [latestReply, eligible, busy, hasDraft, owner, endpoint, provider, model, reasoningEffort]);

  const onInputActivity = () => {
    pendingTurn.current = undefined;
    return cancelOwnerPrediction(owner, latestReply?.turnId);
  };
  const dismiss = onInputActivity;
  function offer(turn: CompletedPredictionTurn, submittedGeneration?: symbol) {
    if (!eligible || turn.owner !== owner) return;
    if (submittedGeneration && predictionGeneration(owner) !== submittedGeneration) return;
    if (predictionActivityTime(owner) > 0 && submittedGeneration === undefined) return;
    if (hasDraft) return;
    if (busy) { pendingTurn.current = turn; return; }
    pendingTurn.current = undefined;
    scheduleInputPrediction({ endpoint, owner, provider, model, reasoningEffort }, turn, predictionGeneration(owner));
    return predictionGeneration(owner);
  }

  async function offerAfterResume(event: RuntimeTurnEvent, { chatId, refreshRuntime, getChatById }: ResumePredictionOptions) {
    if (!event.sessionId || !event.turnId || !event.startedAt || !event.completedAt
      || event.continuationSource === "foreground_interrupted") return;
    const response = responseFromRuntimeTurnEvent(event);
    if (!hasEndedForInputPrediction(response, event.completedAt)) return;
    const turnOwner = chatInputPredictionOwner(endpoint, chatId, event.sessionId);
    // Historical receipts must not offer a prediction on opening the chat.
    // A live receipt cannot replace text interaction during its run.
    const started = Date.parse(event.startedAt);
    const completed = Date.parse(event.completedAt);
    if (!(ownerObserved.current.owner === turnOwner && completed >= ownerObserved.current.at
      && started > predictionActivityTime(turnOwner))) return;
    const submittedGeneration = predictionGeneration(turnOwner);
    const publicReply = visibleAgentDialogueText(response);
    if (!publicReply.trim()) return;
    // The terminal receipt can arrive ahead of the settled question or approval.
    await refreshRuntime();
    const chat = getChatById(chatId);
    if (!chat || chat.sessionId !== event.sessionId) return;
    const lastAgentId = latestConversationItemId(chat.items, (item) => item.type === "agent");
    const last = chat.items.find((item) => item.id === lastAgentId);
    if (last?.type !== "agent" || (last.response.turnId || last.response.turn_id) !== event.turnId) return;
    offer({
      owner: turnOwner,
      turnId: event.turnId,
      context: {
        recent_user_messages: recentPredictionInputs(chat.items),
        assistant_tail: publicReply,
      },
    }, submittedGeneration);
  }

  return {
    suggestion: eligible && !busy && !hasDraft ? snapshot?.suggestion : undefined,
    onInputActivity,
    dismiss,
    offer,
    offerAfterResume,
  };
}
