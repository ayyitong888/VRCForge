import type { AgentRuntimeResponse } from "./api";
import type { ConversationItem } from "./chat-types";
import { isInterruptedRuntimeTurn } from "./runtime-run-status";

export function isCancelledRuntimeResponse(response: AgentRuntimeResponse): boolean {
  return String(response?.status || "").trim().toLowerCase() === "cancelled"
    || String(response?.plan?.nextStep || "").trim().toLowerCase() === "cancelled";
}

export function isStoppedRuntimeResponse(response: AgentRuntimeResponse): boolean {
  return isCancelledRuntimeResponse(response) || (response.dispatchStopped === true && isInterruptedRuntimeTurn(response));
}

/** A transport interruption alone cannot retract a submitted message. */
export function withoutCancelledTurns(items: ConversationItem[], source = items) {
  const stopped = new Set<string>();
  let removed = false;
  for (const item of source) {
    if (item.type === "agent" && isStoppedRuntimeResponse(item.response)) {
      if (item.response.clientTurnId) stopped.add(item.response.clientTurnId);
      removed = true;
    } else if (item.type === "user" && item.queueStatus === "cancelled") removed = true;
  }
  if (!removed) return items;
  return items.filter(item => {
    if (item.type === "agent") return !isStoppedRuntimeResponse(item.response);
    if (item.type === "user" && item.queueStatus === "cancelled") return false;
    return (item.type !== "user" && item.type !== "streaming") || !item.clientTurnId || !stopped.has(item.clientTurnId);
  });
}
