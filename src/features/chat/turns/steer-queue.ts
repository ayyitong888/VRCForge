import type { classifySteerReceipt } from "./turn-receipt";
import type { QueuedTurn } from "./turn-types";

export function queueLane(turn: QueuedTurn): string {
  return turn.queueLaneId || turn.chatId || turn.sessionId || "";
}

// A missing sequence reserves its position. Only reorder numbered rows in
// the same lane, so another chat's snapshot cannot move a task past it.
export function orderQueuedTurns(queue: QueuedTurn[]) {
  const positions = new Map<string, number[]>();
  queue.forEach((turn, index) => {
    if (turn.queueSequence === undefined) return;
    const lane = queueLane(turn);
    const indices = positions.get(lane);
    if (indices) indices.push(index);
    else positions.set(lane, [index]);
  });
  for (const indices of positions.values()) {
    const ordered = indices.map(index => queue[index]).sort((a, b) => a.queueSequence! - b.queueSequence!);
    indices.forEach((index, i) => { queue[index] = ordered[i]; });
  }
}

export function settleSteerQueue(
  steer: ReturnType<typeof classifySteerReceipt>,
  intents: Map<string, QueuedTurn>,
  queue: QueuedTurn[],
) {
  const { consumedSteerInputIds, deferredSteerFollowups, deferredSteerBackpressure, terminalUnverifiedSteerInputIds } = steer;
  for (const inputId of consumedSteerInputIds) intents.delete(inputId);
  for (const inputId of terminalUnverifiedSteerInputIds) intents.delete(inputId);
  let deferredQueueChanged = false;
  for (let i = queue.length - 1; i >= 0 && consumedSteerInputIds.size; i--) {
    const input = queue[i];
    if (input.chatId === steer.chatId && input.sessionId === steer.chatSessionId && consumedSteerInputIds.has(input.id)) {
      queue.splice(i, 1);
      deferredQueueChanged = true;
    }
  }
  for (const [inputId, deferred] of deferredSteerFollowups) {
    const index = queue.findIndex(input => input.id === inputId
      && input.chatId === steer.chatId && input.sessionId === steer.chatSessionId);
    const intent = intents.get(inputId) ?? queue[index];
    if (!intent || (index >= 0 && queue[index].queueStatus !== "delivery_unverified")) continue;
    if (index >= 0) queue.splice(index, 1);
    queue.push({
      ...intent,
      queueActionError: undefined,
      queueId: deferred.queueId,
      queueSequence: deferred.sequence,
      queueStatus: deferred.status === "paused" ? "paused" : "queued",
    });
    intents.delete(inputId);
    deferredQueueChanged = true;
  }
  for (const [inputId, outcome] of deferredSteerBackpressure) {
    const intent = intents.get(inputId);
    if (!intent || queue.some((queuedTurn) => queuedTurn.id === inputId)) continue;
    queue.push({
      ...intent,
      queueStatus: outcome.status === "delivery_unverified" ? "delivery_unverified" : "waiting_for_resources",
    });
    intents.delete(inputId);
    deferredQueueChanged = true;
  }
  if (deferredQueueChanged) orderQueuedTurns(queue);
  return deferredQueueChanged;
}
