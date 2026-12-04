import { requestInputPrediction, type InputPredictionContext } from "./api/input-prediction";

export type PredictionOwner = { endpoint: string; owner: string; provider: string; model: string; reasoningEffort?: string };
export type ScheduledPrediction = { owner: string; turnId: string; context: Pick<InputPredictionContext, "recent_user_messages" | "assistant_tail"> };
type Prediction = { turnId: string; suggestion?: string; pending: boolean };
type Slot = {
  generation: symbol;
  lastActivity: number;
  cancelledTurn?: string;
  request?: AbortController;
  snapshot?: Prediction;
};

const slots = new Map<string, Slot>();
const listeners = new Map<string, Set<() => void>>();
const cacheKey = (chatId: string) => "vrcforge_input_prediction_result:" + chatId;
const chatOf = (owner: string): string => JSON.parse(owner)[1];
const sessionOf = (owner: string): string => JSON.parse(owner)[2];

function slotFor(owner: string) {
  let slot = slots.get(owner);
  if (!slot) {
    slot = { generation: Symbol(), lastActivity: 0 };
    slots.set(owner, slot);
  }
  return slot;
}

function notify(owner: string) {
  listeners.get(owner)?.forEach(listener => listener());
}

function removeSaved(chatId: string) {
  try { window.localStorage.removeItem(cacheKey(chatId)); } catch { /* Storage can be unavailable. */ }
}

function saved(owner: string) {
  try {
    const value = JSON.parse(window.localStorage.getItem(cacheKey(chatOf(owner))) || "null");
    return value && typeof value.turnId === "string" && typeof value.text === "string"
      && (!value.sessionId || value.sessionId === sessionOf(owner)) ? value as { turnId: string; text: string } : undefined;
  } catch { return undefined; }
}

export function predictionGeneration(owner: string) { return slotFor(owner).generation; }
export function isCurrentPredictionGeneration(owner: string, generation: symbol) {
  return slots.get(owner)?.generation === generation;
}
export function releasePredictionEndpoint(endpoint: string) {
  for (const [owner, slot] of slots) {
    if (JSON.parse(owner)[0] !== endpoint) continue;
    slot.request?.abort();
    slots.delete(owner);
    notify(owner);
  }
}
export function predictionActivityTime(owner: string) { return slots.get(owner)?.lastActivity ?? 0; }
export function predictionSnapshot(owner: string) { return slots.get(owner)?.snapshot; }
export function subscribePrediction(owner: string, listener: () => void) {
  const scoped = listeners.get(owner) ?? new Set();
  listeners.set(owner, scoped);
  scoped.add(listener);
  return () => { scoped.delete(listener); if (!scoped.size) listeners.delete(owner); };
}

export function cancelOwnerPrediction(owner: string, turnId?: string) {
  const slot = slotFor(owner);
  slot.generation = Symbol();
  slot.lastActivity = Date.now();
  slot.cancelledTurn = turnId ?? slot.snapshot?.turnId ?? slot.cancelledTurn ?? saved(owner)?.turnId;
  slot.request?.abort();
  slot.request = undefined;
  slot.snapshot = undefined;
  removeSaved(chatOf(owner));
  notify(owner);
  return slot.generation;
}

export function abortPendingOwnerPrediction(owner: string) {
  const slot = slots.get(owner);
  if (!slot?.request) return;
  slot.request.abort();
  slot.request = undefined;
  slot.snapshot = undefined;
  notify(owner);
}

export function clearInputPredictionChatCache(chatId: string) {
  for (const [owner, slot] of slots) {
    if (chatOf(owner) !== chatId) continue;
    slot.request?.abort();
    slots.delete(owner);
    notify(owner);
  }
  removeSaved(chatId);
}

export function scheduleInputPrediction(options: PredictionOwner, turn: ScheduledPrediction, generation?: symbol) {
  const owner = options.owner;
  if (turn.owner !== owner) return;
  const slot = slotFor(owner);
  if ((generation && slot.generation !== generation) || slot.cancelledTurn === turn.turnId) return;
  if (slot.snapshot?.turnId === turn.turnId) return;
  slot.request?.abort();
  slot.request = undefined;
  slot.cancelledTurn = undefined;
  const cached = saved(owner);
  if (cached?.turnId === turn.turnId) {
    slot.snapshot = { turnId: turn.turnId, suggestion: cached.text, pending: false };
    notify(owner);
    return;
  }
  removeSaved(chatOf(owner));
  const request = new AbortController();
  slot.request = request;
  slot.snapshot = { turnId: turn.turnId, pending: true };
  notify(owner);
  void requestInputPrediction(options.endpoint, { ...turn.context, provider: options.provider, model: options.model,
    reasoning_effort: options.reasoningEffort || undefined }, request.signal).then(result => {
    if (slot.request !== request || request.signal.aborted || !result) return;
    slot.snapshot = { turnId: turn.turnId, suggestion: result.suggestion || undefined, pending: false };
    if (!result.suggestion) return;
    try {
      window.localStorage.setItem(cacheKey(chatOf(owner)), JSON.stringify({
        sessionId: sessionOf(owner), turnId: turn.turnId, text: result.suggestion,
      }));
    } catch { /* Keep the in-memory result available. */ }
  }).catch(() => undefined).finally(() => {
    if (slot.request !== request || request.signal.aborted) return;
    slot.request = undefined;
    if (slot.snapshot?.pending) slot.snapshot = undefined;
    notify(owner);
  });
}
