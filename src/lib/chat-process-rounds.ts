import { approvalIdFromResponse } from "./runtime-parsing";
import { isWaitingForSubAgent } from "./runtime-run-status";
import type { ConversationItem } from "./chat-types";

type Segment = Extract<ConversationItem, { type: "agent" | "streaming" }>;
export type ChatProcessRound = {
  key: string;
  first: Segment;
  last: Segment;
  members: Segment[];
  failures: number;
  elapsedSeconds?: number;
  liveStartedAt?: number;
};

export type ConversationLayoutBlock =
  | { type: "item"; item: ConversationItem; index: number }
  | {
      type: "process_round";
      round: ChatProcessRound;
      entries: Array<{ item: ConversationItem; index: number; segmentIndex?: number }>;
    };

export function processRoundStableKey(segment: Segment): string {
  const run = runOf(segment);
  return run.clientTurnId || run.turnId || (segment.type === "agent" ? segment.response.turn_id : "") || segment.id;
}

// Older archived dispatches stored their parent CID in the continuation key.
// Question answers can also start fresh work, so they require explicit lineage.
const archivedMarkers: Record<string, string> = {
  shell_process_finished: ":shell:", sub_agent_finished: ":subagent:",
  approval_finished: ":approval:", approval_revision_requested: ":revision:",
};

function runOf(item: Segment) {
  return item.type === "agent" ? item.response : item;
}

function orderRoundMembers(
  members: ReadonlySet<Segment>,
  parents: ReadonlyMap<Segment, Segment>,
  positions: ReadonlyMap<ConversationItem, number>,
): Segment[] {
  const children = new Map<Segment, Segment[]>();
  const inDegree = new Map<Segment, number>();
  for (const segment of members) {
    inDegree.set(segment, 0);
    children.set(segment, []);
  }
  for (const segment of members) {
    const parent = parents.get(segment);
    if (parent && members.has(parent) && parent !== segment) {
      children.get(parent)!.push(segment);
      inDegree.set(segment, (inDegree.get(segment) ?? 0) + 1);
    }
  }
  const byPos = (a: Segment, b: Segment) => (positions.get(a) ?? 0) - (positions.get(b) ?? 0);
  const ready = [...members].filter(segment => (inDegree.get(segment) ?? 0) === 0).sort(byPos);
  const ordered: Segment[] = [];
  while (ready.length) {
    const current = ready.shift()!;
    ordered.push(current);
    for (const child of children.get(current) ?? []) {
      const remaining = (inDegree.get(child) ?? 1) - 1;
      inDegree.set(child, remaining);
      if (remaining === 0) {
        ready.push(child);
        ready.sort(byPos);
      }
    }
  }
  if (ordered.length < members.size) {
    const seen = new Set(ordered);
    for (const segment of [...members].filter(s => !seen.has(s)).sort(byPos)) ordered.push(segment);
  }
  return ordered;
}

export function conversationItemStart(item: ConversationItem): number {
  if (item.type === "agent") {
    const firstEventAt = item.timeline?.[0]?.timestamp || item.response.timeline?.[0]?.timestamp;
    return Date.parse(item.response.startedAt || firstEventAt || item.createdAt || "");
  }
  if (item.type === "streaming") return Date.parse(item.createdAt || item.timeline?.[0]?.timestamp || "");
  if (item.type === "question_answer") return Date.parse(item.updatedAt || "");
  if (item.type === "approval_revision") return Date.parse(item.requestedAt || item.createdAt || "");
  if (item.type === "timeline_event") return Date.parse(item.event.timestamp || item.createdAt || "");
  if (item.type === "subagent") return Date.parse(item.task.createdAt || item.task.startedAt || "");
  if ((item.type === "result" || item.type === "error") && !item.createdAt) {
    // The desktop writer stamps these receipts with Date.now() in the last ID component.
    const stamp = /-(\d{13})$/.exec(item.id);
    if (stamp) return Number(stamp[1]);
  }
  return Date.parse(("createdAt" in item && item.createdAt) || "");
}

/** Relate dispatches without losing their tool targets or moving intervening user messages. */
export function projectProcessRounds(items: ConversationItem[], sessionId = "", actionTurns?: ReadonlySet<string>) {
  const orderedItems = [...items];
  const dated = items.map((item, index) => ({ item, index, time: conversationItemStart(item) }))
    .filter(entry => Number.isFinite(entry.time));
  // A receipt can be written after the next run starts. Keep undated history in its saved slots.
  const chronological = [...dated].sort((a, b) => a.time - b.time);
  dated.forEach(({ index }, i) => {
    orderedItems[index] = chronological[i].item;
  });
  const segments = orderedItems.filter((item): item is Segment => item.type === "agent" || item.type === "streaming");
  const clients = new Map<string, Segment | null>();
  const turns = new Map<string, Segment | null>();
  const sessionOf = (item: Segment) => runOf(item).sessionId || (item.type === "agent" && item.response.session_id) || sessionId;
  const key = (item: Segment, id: string) => JSON.stringify([sessionOf(item), id]);
  const index = (map: Map<string, Segment | null>, item: Segment, id?: string) => {
    if (id) {
      const scoped = key(item, id);
      map.set(scoped, map.has(scoped) ? null : item);
    }
  };
  for (const item of segments) {
    const run = runOf(item);
    index(clients, item, run.clientTurnId);
    index(turns, item, run.turnId || (item.type === "agent" ? item.response.turn_id : ""));
  }

  const parents = new Map<Segment, Segment>();
  for (const item of segments) {
    const run = runOf(item);
    let parent: Segment | null | undefined;
    if (run.parentTurnId) {
      parent = turns.get(key(item, run.parentTurnId));
      if (parent && run.parentClientTurnId && runOf(parent).clientTurnId !== run.parentClientTurnId) continue;
    } else if (run.parentClientTurnId) {
      parent = clients.get(key(item, run.parentClientTurnId));
    } else if (run.continuationSource && run.clientTurnId) {
      const marker = archivedMarkers[run.continuationSource];
      const offset = marker ? run.clientTurnId.lastIndexOf(marker) : -1;
      if (offset > 0) parent = clients.get(key(item, run.clientTurnId.slice(0, offset)));
      else if (run.continuationSource === "question_answered") {
        const questionOffset = run.clientTurnId.lastIndexOf(":question:");
        if (questionOffset > 0) {
          const origin = clients.get(key(item, run.clientTurnId.slice(0, questionOffset)));
          if (origin?.type === "agent" && isWaitingForSubAgent(origin.response.plan)) parent = origin;
        }
      }
    }
    if (parent && parent !== item) parents.set(item, parent);
  }

  const membersByRoot = new Map<Segment, Set<Segment>>();
  const roots = new Map<Segment, Segment>();
  for (const child of parents.keys()) {
    if (roots.has(child)) continue;
    const chain = new Set<Segment>([child]);
    let ancestor = parents.get(child);
    while (ancestor && !chain.has(ancestor)) {
      chain.add(ancestor);
      const parent = parents.get(ancestor);
      if (!parent || roots.has(ancestor)) {
        const root = roots.get(ancestor) || ancestor;
        const members = membersByRoot.get(root) || new Set<Segment>();
        for (const segment of [...chain].reverse()) {
          members.add(segment);
          roots.set(segment, root);
        }
        membersByRoot.set(root, members);
        break;
      }
      ancestor = parent;
    }
  }

  // Keep the first segment in the same keyed container when its continuation arrives.
  for (const item of segments) {
    if (roots.has(item) || item.forkInherited) continue;
    const reason = item.type === "agent" && item.response.plan?.completionGate?.reason;
    const turnId = runOf(item).turnId;
    const approvalId = item.type === "agent" && approvalIdFromResponse(item.response);
    if (reason === "question_pending" || reason === "approval_pending" || actionTurns?.has(processRoundStableKey(item))
      || (turnId && actionTurns?.has(turnId)) || (approvalId && actionTurns?.has(approvalId))
      || (item.type === "streaming" && item.phase === "waiting_for_approval")) membersByRoot.set(item, new Set([item]));
  }
  const rounds = new Map<ConversationItem, ChatProcessRound>();
  const positions = new Map(orderedItems.map((item, i) => [item, i]));
  for (const [first, members] of membersByRoot) {
    const ordered = orderRoundMembers(members, parents, positions);
    const last = ordered[ordered.length - 1];
    const round: ChatProcessRound = {
      key: processRoundStableKey(ordered[0] ?? first),
      first: ordered[0] ?? first,
      last,
      members: ordered,
      failures: 0,
    };
    // Recovery can fetch a child before its parent. Only reorder that round's own slots.
    const slots = ordered.map(segment => positions.get(segment)!).sort((a, b) => a - b);
    ordered.forEach((segment, i) => {
      orderedItems[slots[i]] = segment;
      rounds.set(segment, round);
      const events = segment.timeline || (segment.type === "agent" ? segment.response.timeline : undefined);
      const recovered = new Set<string>();
      for (const event of events || []) {
        const corrected = event.payload?.correctionForActionId;
        if (corrected) recovered.add(corrected);
      }
      const eventFailures = events?.filter(event => event.kind === "tool_result"
        && ["error", "failed", "denied", "rollback_failed"].includes(event.payload?.status?.toLowerCase() || "")
        && !(event.payload?.actionId && recovered.has(event.payload.actionId))).length || 0;
      const authoritativeFailures = segment.type === "agent" && typeof segment.response.timelineFailureCount === "number"
        ? segment.response.timelineFailureCount : 0;
      round.failures += Math.max(eventFailures, authoritativeFailures);
      const start = Date.parse((segment.type === "agent" && segment.response.startedAt) || segment.createdAt || events?.[0]?.timestamp || "");
      if (segment.type === "agent") {
        const end = Date.parse(segment.completedAt || segment.response.completedAt || events?.[events.length - 1]?.timestamp || "");
        const span = Number.isFinite(start) && Number.isFinite(end) && end >= start ? Math.round((end - start) / 1000) : undefined;
        const duration = segment.elapsedSeconds !== undefined || span !== undefined
          ? Math.max(segment.elapsedSeconds ?? 0, span ?? 0) : undefined;
        if (duration !== undefined && Number.isFinite(duration) && duration >= 0) round.elapsedSeconds = (round.elapsedSeconds || 0) + duration;
      } else if (segment === last && Number.isFinite(start)) round.liveStartedAt = start;
    });
  }
  return { items: orderedItems, rounds };
}

/**
 * Group contiguous multi-segment process rounds (including mid-round Q&A and
 * runtime receipts) into unified visual containers without reordering items.
 */
export function projectConversationLayoutBlocks(
  items: ConversationItem[],
  rounds: ReadonlyMap<ConversationItem, ChatProcessRound>,
): ConversationLayoutBlock[] {
  const spanByRound = new Map<ChatProcessRound, { start: number; end: number }>();
  items.forEach((item, index) => {
    const round = rounds.get(item);
    if (!round) return;
    const span = spanByRound.get(round);
    if (span) {
      span.start = Math.min(span.start, index);
      span.end = Math.max(span.end, index);
    } else {
      spanByRound.set(round, { start: index, end: index });
    }
  });

  const blocks: ConversationLayoutBlock[] = [];
  let index = 0;
  while (index < items.length) {
    const item = items[index];
    const round = rounds.get(item);
    const span = round ? spanByRound.get(round) : undefined;
    if (round && span && span.start === index) {
      // The answer may arrive one render before the next dispatch.
      const answer = items[span.end + 1];
      const owner = runOf(round.last);
      if (answer?.type === "question_answer" && (answer.originClientTurnId
        ? answer.originClientTurnId === owner.clientTurnId
        : answer.originTurnId && answer.originTurnId === owner.turnId)) span.end++;
      let cleanSpan = true;
      for (let cursor = span.start + 1; cursor <= span.end; cursor += 1) {
        const candidate = items[cursor];
        const candidateRound = rounds.get(candidate);
        if ((candidate.type === "agent" || candidate.type === "streaming") && candidateRound !== round) {
          cleanSpan = false;
          break;
        }
        if (candidate.type === "user" || candidate.type === "handoff_card") {
          cleanSpan = false;
          break;
        }
      }
      if (cleanSpan) {
        const entries: Array<{ item: ConversationItem; index: number; segmentIndex?: number }> = [];
        let segmentIndex = 0;
        for (let cursor = span.start; cursor <= span.end; cursor += 1) {
          const member = items[cursor];
          const isSegment = rounds.get(member) === round;
          entries.push({
            item: member,
            index: cursor,
            ...(isSegment ? { segmentIndex: segmentIndex++ } : {}),
          });
        }
        blocks.push({ type: "process_round", round, entries });
        index = span.end + 1;
        continue;
      }
    }
    blocks.push({ type: "item", item, index });
    index += 1;
  }
  return blocks;
}
