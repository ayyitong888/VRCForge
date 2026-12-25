import type { AgentRuntimeResponse, AgentRuntimeRun } from "./api/types";
import type { SubAgentTask } from "./api/sub-agents";
import { subAgentTimelineTaskId } from "./chat-timeline-presentation";

/** Runtime lifecycle states shared by transcript recovery and the run ledger. */
const ACTIVE_RUNTIME_RUN_STATUSES = new Set([
  "running", "starting", "queued", "claimed", "cancelling", "cancel_requested",
  "waiting_for_model", "waiting_for_tool", "in_progress", "applying", "dispatching",
]);

export function isActiveRuntimeRunStatus(status?: string): boolean {
  return ACTIVE_RUNTIME_RUN_STATUSES.has(String(status || "").trim().toLowerCase());
}

const ENDED_TURN_STATES = new Set(["done", "completed", "final", "failed", "cancelled", "canceled", "interrupted"]);

export function hasEndedTurn(response: AgentRuntimeResponse) {
  return [response.status, response.turnStatus?.status, response.plan.nextStep]
    .some(status => ENDED_TURN_STATES.has(status?.trim().toLowerCase() || ""));
}

/** Older restart receipts share a source for interrupted work and pending decisions. */
export function isInterruptedRuntimeTurn(response: {
  continuationSource?: string; status?: string; plan?: { taskCompletion?: Record<string, unknown> };
}): boolean {
  if (response.plan?.taskCompletion?.status === "waiting_user") return false;
  return response.status === "interrupted" || response.continuationSource === "foreground_interrupted";
}

export function isWaitingForSubAgent(state: { nextStep?: string; reason?: string }): boolean {
  return state.nextStep === "waiting_for_tool" && state.reason === "sub_agent_pending";
}

export function isAutomaticToolWait(state: { nextStep?: string; reason?: string }, shellStatus?: string): boolean {
  return isWaitingForSubAgent(state) || (state.nextStep === "waiting_for_tool"
    && (!state.reason || state.reason === "action_not_terminal") && shellStatus === "running");
}

export function matchesParentTurn(owner: { clientTurnId?: string; turnId?: string }, client?: string, turn?: string) {
  if (client && owner.clientTurnId && client !== owner.clientTurnId) return false;
  if (turn && owner.turnId && turn !== owner.turnId) return false;
  return Boolean((turn && turn === owner.turnId) || (client && client === owner.clientTurnId));
}

export type AutomaticWaitStage = "waiting" | "handoff" | "shell";

export function automaticTurnWaitStage(
  response: AgentRuntimeResponse, tasks: readonly SubAgentTask[], runs: readonly AgentRuntimeRun[],
): AutomaticWaitStage | null {
  if (response.plan.nextStep !== "waiting_for_tool" || response.dispatchStopped) return null;
  const owner = { clientTurnId: response.clientTurnId, turnId: response.turnId || response.turn_id };
  const session = response.sessionId || response.session_id;
  // Older shell receipts kept the process status only on the exact ledger run.
  const ledger = runs.find(run => session && run.sessionId === session && matchesParentTurn(owner, run.clientTurnId, run.turnId));
  if (ledger?.dispatchStopped) return null;
  const plan = { nextStep: response.plan.nextStep, reason: response.plan.reason || ledger?.reason };
  if (!isAutomaticToolWait(plan, response.shell?.status || ledger?.shellStatus)) return null;
  if (!isWaitingForSubAgent(plan)) return "shell";
  const children = tasks.filter(task => (!task.parentSessionId || !session || task.parentSessionId === session)
    && matchesParentTurn(owner, task.parentClientTurnId, task.parentTurnId));
  if (!children.length) {
    if (runs.some(run => session && run.sessionId === session
      && (run.parentClientTurnId || run.parentTurnId)
      && matchesParentTurn(owner, run.parentClientTurnId, run.parentTurnId))) return null;
    // Before the registry loads on reopen, the archived lifecycle already knows
    // whether delegation finished. Late older events must not bring the wait back.
    const latest = new Map<string, { revision: number; status: string }>();
    for (const event of response.timeline || []) {
      const taskId = subAgentTimelineTaskId(event);
      if (!taskId || !event.id || (event.sessionId && session && event.sessionId !== session)
        || !matchesParentTurn(owner, event.clientTurnId, event.turnId)) continue;
      const revision = Number(event.id.slice(event.id.lastIndexOf("-") + 1));
      if ((latest.get(taskId)?.revision ?? -1) < revision) {
        latest.set(taskId, { revision, status: event.payload?.status || event.payload?.subagentStatus || "" });
      }
    }
    if (latest.size && [...latest.values()].every(({ status }) =>
      ["completed", "failed", "cancelled", "interrupted", "paused"].includes(status))) return "handoff";
    return "waiting";
  }
  if (children.some(task => ["queued", "running", "cancelling", "waiting_for_approval", "waiting_for_continuation"].includes(task.status))) return "waiting";
  if (children.every(task => task.parentContinuationStatus === "interrupted" || task.parentContinuationStatus === "delivered")) return null;
  return "handoff";
}

/** Resolve activity only when this session/CID identifies one ledger run. */
export function runtimeTurnActivityStatus(
  runs: ReadonlyArray<Pick<AgentRuntimeRun, "sessionId" | "clientTurnId" | "turnId" | "status" | "dispatchStopped">>,
  sessionId?: string,
  clientTurnId?: string,
  turnId?: string,
): boolean | undefined {
  if (!sessionId || !clientTurnId) return undefined;
  const matching = runs.filter(run => run.sessionId === sessionId && run.clientTurnId === clientTurnId
    && (!turnId || !run.turnId || run.turnId === turnId));
  if (matching.length !== 1) return undefined;
  return !matching[0].dispatchStopped && isActiveRuntimeRunStatus(matching[0].status);
}
