import { fetchAgentRuns, fetchAgentRunTimeline, type AgentRuntimeRun, type SubAgentTask } from "../../lib/api";
import type { ChatTimelineEvent } from "../../lib/chat-types";
import { mergeRuntimeTimelines } from "../../lib/chat-timeline-presentation";

export type TurnTimeline = {
  events: ChatTimelineEvent[];
  nextSequence: number;
  run?: AgentRuntimeRun | null;
  continuationCursors?: Record<string, number>;
  detail?: SubAgentTask;
  detailChecked?: string;
};

export function belongsToChildTurn(clientTurnId: string | undefined, taskId: string): boolean {
  if (!clientTurnId || !taskId) return false;
  return clientTurnId === taskId || clientTurnId.startsWith(`${taskId}:`) || clientTurnId.startsWith(`${taskId}~`);
}

function runStartTime(run: Pick<AgentRuntimeRun, "startedAt" | "createdAt">): number {
  const parsed = Date.parse(run.startedAt || run.createdAt || "");
  return Number.isFinite(parsed) ? parsed : Number.MAX_SAFE_INTEGER;
}

async function pageTimeline(
  endpoint: string,
  sessionId: string,
  clientTurnId: string,
  startCursor: number,
  signal: AbortSignal,
  turnId?: string,
): Promise<{ events: ChatTimelineEvent[]; nextSequence: number; run?: AgentRuntimeRun | null }> {
  let events: ChatTimelineEvent[] = [];
  let cursor = startCursor;
  let run: AgentRuntimeRun | null | undefined;
  while (!signal.aborted) {
    const page = await fetchAgentRunTimeline(endpoint, sessionId, clientTurnId, cursor, signal, undefined, turnId);
    if (page.hasMore && page.nextSequence <= cursor) throw new Error("Timeline page did not advance.");
    events = mergeRuntimeTimelines(events, page.events);
    cursor = page.nextSequence;
    run = page.run;
    if (!page.hasMore) break;
  }
  return { events, nextSequence: cursor, run };
}

export async function readChildTimeline(
  endpoint: string, sessionId: string, taskId: string, signal: AbortSignal,
  current: TurnTimeline = { events: [], nextSequence: 0 },
): Promise<TurnTimeline> {
  if (!sessionId) return current;
  const primary = await pageTimeline(endpoint, sessionId, taskId, current.nextSequence, signal);
  current.events = mergeRuntimeTimelines(current.events, primary.events);
  current.nextSequence = primary.nextSequence;
  if (primary.run) current.run = primary.run;
  if (signal.aborted) return current;

  const ledger = await fetchAgentRuns(endpoint, { sessionId, limit: 50 }, signal).catch(() => null);
  if (signal.aborted || !ledger?.runs?.length) return current;

  const continuations = ledger.runs
    .filter((run) => run.sessionId === sessionId && run.clientTurnId && run.clientTurnId !== taskId
      && belongsToChildTurn(run.clientTurnId, taskId))
    .sort((left, right) => runStartTime(left) - runStartTime(right));
  if (!continuations.length) return current;

  const cursors = { ...(current.continuationCursors || {}) };
  const earliestStart = primary.run?.startedAt || current.run?.startedAt;
  let latestRun = current.run;
  for (const run of continuations) {
    if (signal.aborted) break;
    const key = run.turnId ? `${run.clientTurnId}::${run.turnId}` : run.clientTurnId!;
    const page = await pageTimeline(endpoint, sessionId, run.clientTurnId!, cursors[key] ?? 0, signal, run.turnId);
    current.events = mergeRuntimeTimelines(current.events, page.events);
    cursors[key] = page.nextSequence;
    if (page.run) latestRun = page.run;
  }
  current.continuationCursors = cursors;
  if (latestRun) {
    current.run = earliestStart && (!latestRun.startedAt || runStartTime({ startedAt: earliestStart }) < runStartTime(latestRun))
      ? { ...latestRun, startedAt: earliestStart }
      : latestRun;
  }
  return current;
}
