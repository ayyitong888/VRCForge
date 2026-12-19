import { fetchAgentRunTimeline, type AgentRuntimeRun, type SubAgentTask } from "../../lib/api";
import type { ChatTimelineEvent } from "../../lib/chat-types";
import { mergeRuntimeTimelines } from "../../lib/chat-timeline-presentation";

export type TurnTimeline = {
  events: ChatTimelineEvent[];
  nextSequence: number;
  run?: AgentRuntimeRun | null;
  detail?: SubAgentTask;
  detailChecked?: string;
};

export async function readChildTimeline(
  endpoint: string, sessionId: string, taskId: string, signal: AbortSignal,
  current: TurnTimeline = { events: [], nextSequence: 0 },
): Promise<TurnTimeline> {
  if (!sessionId) return current;
  while (!signal.aborted) {
    const page = await fetchAgentRunTimeline(endpoint, sessionId, taskId, current.nextSequence, signal);
    if (page.hasMore && page.nextSequence <= current.nextSequence) throw new Error("Timeline page did not advance.");
    current.events = mergeRuntimeTimelines(current.events, page.events);
    current.nextSequence = page.nextSequence;
    current.run = page.run;
    if (!page.hasMore) break;
  }
  return current;
}
