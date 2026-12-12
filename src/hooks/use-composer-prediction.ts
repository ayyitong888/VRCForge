import { useEffect, useMemo, useRef, useState } from "react";
import type { AgentApproval, AgentQuestion } from "../lib/api/types";
import type { ChatThread } from "../lib/chat-types";
import { loadInputPredictionEnabled, persistInputPredictionEnabled } from "../lib/app-preferences";
import { cancelOwnerPrediction, isCurrentPredictionGeneration, predictionActivityTime, releasePredictionEndpoint, scheduleInputPrediction } from "../lib/input-prediction-scheduler";
import { chatInputPredictionOwner, predictionTurnForChat, type PredictionOptions } from "./use-chat-input-prediction";
import type { ComposerDraft } from "./use-composer-draft";
import type { RuntimeTurnEvent } from "./use-runtime-turn-continuation";

export function usePredictionPreference(endpoint: string) {
  const [inputPredictionEnabled, setEnabled] = useState(loadInputPredictionEnabled);
  function onInputPredictionChange(enabled: boolean) {
    if (!enabled) releasePredictionEndpoint(endpoint);
    setEnabled(enabled);
    persistInputPredictionEnabled(enabled);
  }
  return { inputPredictionEnabled, onInputPredictionChange };
}

type PredictionInputs = Pick<PredictionOptions, "endpoint" | "provider" | "model" | "reasoningEffort" | "busy"> & {
  activeChatId: string;
  chat?: ChatThread | null;
  getChatById: (id: string) => ChatThread | undefined;
  enabled: boolean;
  visible: boolean;
  scopedQuestions: readonly AgentQuestion[];
  scopedApprovals: readonly AgentApproval[];
  questions: readonly AgentQuestion[];
  approvals: readonly AgentApproval[];
  hasQueue: (id: string) => boolean;
  replyChatId?: string;
  editChatId?: string;
  hasPendingFiles: () => boolean;
  readChatDraft: (id: string) => Readonly<ComposerDraft>;
};

export function useComposerPrediction({
  endpoint, activeChatId, chat, getChatById, enabled, visible, busy, provider, model, reasoningEffort,
  scopedQuestions, scopedApprovals, questions, approvals, hasQueue, replyChatId, editChatId,
  hasPendingFiles, readChatDraft,
}: PredictionInputs) {
  useEffect(() => () => releasePredictionEndpoint(endpoint), [endpoint]);
  const startedAt = useMemo(() => Date.now(), [endpoint]);
  const latestReply = useMemo(() => chat && enabled
    ? predictionTurnForChat(endpoint, chat, scopedQuestions, scopedApprovals) : undefined,
  [chat, endpoint, enabled, scopedQuestions, scopedApprovals]);
  const blocked = (id: string) => hasQueue(id) || replyChatId === id || editChatId === id
    || (activeChatId === id && hasPendingFiles());
  const owner = chatInputPredictionOwner(endpoint, activeChatId, chat?.sessionId || "");
  const predictionOptions = {
    endpoint, owner, provider, model, reasoningEffort, busy, latestReply,
    eligible: enabled && visible && Boolean(chat?.sessionId) && !blocked(activeChatId),
  };

  // Completion can arrive after another render or a switch to a different chat.
  function completed(chatId: string, sessionId: string, turnId: string, since: number) {
    if (!enabled || blocked(chatId)) return;
    const source = getChatById(chatId);
    if (!source || source.sessionId !== sessionId || source.compaction?.status === "compacting") return;
    const target = chatInputPredictionOwner(endpoint, chatId, sessionId);
    if (since < predictionActivityTime(target)) return;
    const draft = readChatDraft(chatId);
    if (draft.input || draft.attachments.length) return;
    const turn = predictionTurnForChat(endpoint, source, questions, approvals);
    if (turn?.turnId === turnId) scheduleInputPrediction({ endpoint, owner: target, provider, model, reasoningEffort }, turn);
  }
  const latestCompletion = useRef(completed);
  latestCompletion.current = completed;

  function onPredictionResume(event: RuntimeTurnEvent, chatId: string, liveReceipt: boolean) {
    if (!event.sessionId || !event.turnId || event.dispatchStopped || event.continuationSource === "foreground_interrupted") return;
    if (!liveReceipt && !(Date.parse(event.completedAt || "") >= startedAt)) return;
    completed(chatId, event.sessionId, event.turnId, Date.parse(event.startedAt || ""));
  }

  const cancelPrediction = () => cancelOwnerPrediction(owner, latestReply?.turnId);
  function beginPredictionSubmission() {
    const generation = cancelPrediction();
    const since = predictionActivityTime(owner);
    return (chatId: string) => (_reply: string, sessionId: string, turnId: string) => {
      if (isCurrentPredictionGeneration(owner, generation)) latestCompletion.current(chatId, sessionId, turnId, since);
    };
  }
  return { predictionOptions, beginPredictionSubmission, cancelPrediction, onPredictionResume };
}
