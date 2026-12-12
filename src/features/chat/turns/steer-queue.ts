import type { classifySteerReceipt } from "./turn-receipt";
import type { QueuedTurn } from "./turn-types";

export function settleSteerQueue(
  steer: ReturnType<typeof classifySteerReceipt>,
  intents: Map<string, QueuedTurn>,
  queue: QueuedTurn[],
) {
  const { consumedSteerInputIds, deferredSteerFollowups, deferredSteerBackpressure, terminalUnverifiedSteerInputIds } = steer;
  for (const inputId of consumedSteerInputIds) intents.delete(inputId);
  for (const inputId of terminalUnverifiedSteerInputIds) intents.delete(inputId);
  let deferredQueueChanged = false;
  for (const [inputId, deferred] of deferredSteerFollowups) {
    const intent = intents.get(inputId);
    if (!intent || queue.some((queuedTurn) => queuedTurn.id === inputId)) continue;
    queue.push({
      ...intent,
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
  if (deferredQueueChanged) {
    queue.sort((left, right) => (
      (left.queueSequence ?? Number.MAX_SAFE_INTEGER) - (right.queueSequence ?? Number.MAX_SAFE_INTEGER)
    ));
  }
  return deferredQueueChanged;
}
