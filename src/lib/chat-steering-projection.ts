import { steerConsumptionOwner, type ConversationItem, type SteerConsumptionOwner } from "./chat-types";
import type { AgentQuestion } from "./api/types";
import { conversationItemStart as itemStart } from "./chat-process-rounds";

type UserConversationItem = Extract<ConversationItem, { type: "user" }>;
type TurnItem = Extract<ConversationItem, { type: "agent" | "streaming" }>;
type AnswerItem = Extract<ConversationItem, { type: "question_answer" }>;
export type TimelineQuestionMessage = { kind: "ask" | "answer"; answer: AnswerItem; timestamp: string };

export type ConversationSteeringProjection = {
  items: ConversationItem[];
  messagesByTurn: Map<TurnItem, UserConversationItem[]>;
  initialUsersByTurnId: Map<string, UserConversationItem>;
  questionMessages: Map<string, TimelineQuestionMessage[]>;
  placedQuestionIds: Set<string>;
};

/** Attach sent steering messages to the active turn they arrived during. */
export function projectConversationSteeringMessages(items: ConversationItem[], questions: AgentQuestion[] = [], sessionId = ""): ConversationSteeringProjection {
  const messagesByTurn = new Map<TurnItem, UserConversationItem[]>();
  const initialUsersByTurnId = new Map<string, UserConversationItem>();
  const consumed = new Set<string>();
  const turnItems = items
    .map((item, index) => ({ item, index }))
    .filter((entry): entry is { item: TurnItem; index: number } => (
      entry.item.type === "agent" || entry.item.type === "streaming"
    ));

  const confirmed = new Map<string, TurnItem | null>();
  for (const { item } of turnItems) {
    if (item.type !== "agent") continue;
    for (const id of new Set(item.response.consumedSteerInputIds || [])) {
      confirmed.set(id, confirmed.has(id) ? null : item);
    }
  }

  const triggers = new Map<TurnItem, number>();
  for (const { item: turn, index: turnIndex } of turnItems) {
    const run = turn.type === "agent" ? turn.response : turn;
    const cid = run.clientTurnId;
    if (!cid || cid === run.parentClientTurnId || !isInChatSession(turn, sessionId)) continue;
    const userTriggerIndex = items.findIndex((candidate) => (
      candidate.type === "user"
      && (candidate.clientTurnId === cid || candidate.id === `user-${cid}`)
      && !candidate[steerConsumptionOwner] && !confirmed.has(candidate.clientTurnId || "")
    ));
    const trigger = items[userTriggerIndex];
    if (userTriggerIndex < turnIndex && trigger?.type === "user") {
      triggers.set(turn, userTriggerIndex);
      initialUsersByTurnId.set(cid, trigger);
      consumed.add(trigger.id);
    }
  }

  const placeSteer = (user: UserConversationItem, turn: TurnItem) => {
    if (Boolean(user.forkInherited) !== Boolean(turn.forkInherited) || !isInChatSession(turn, sessionId)) return;
    const messages = messagesByTurn.get(turn) || [];
    messages.push(user);
    messagesByTurn.set(turn, messages);
    consumed.add(user.id);
  };
  for (const item of items) {
    if (item.type !== "user" || !isSentFollowup(item) || !Number.isFinite(parseTime(item.createdAt))) continue;
    const id = item.clientTurnId!;
    const receipt = item[steerConsumptionOwner];
    const settled = confirmed.get(id);
    if (settled) placeSteer(item, settled);
    else if (!confirmed.has(id) && receipt) {
      const owners = turnItems.filter(({ item: turn }) => belongsToRun(turn, receipt, sessionId));
      if (owners.length === 1) placeSteer(item, owners[0].item);
    }
  }

  const inferred = new Map<UserConversationItem, TurnItem | null>();
  for (const { item: turn, index: turnIndex } of turnItems) {
    const run = turn.type === "agent" ? turn.response : turn;
    const cid = run.clientTurnId;
    if (!cid || (turn.type === "agent" && turn.response.consumedSteerInputIds !== undefined)) continue;
    const userTriggerIndex = triggers.get(turn) ?? -1;
    // Question replies resume work without appending a new user trigger. The
    // runtime's CID suffix and persisted answer identify the exact revision.
    const question = userTriggerIndex < 0 ? /:question:([^:]+)(?::feedback:([1-9]\d*))?$/.exec(cid) : null;
    const triggerIndex = question ? items.findIndex((candidate) => candidate.type === "question_answer"
      && candidate.questionId === question[1] && (candidate.revision ?? 0) === Number(question[2] || 0))
      : userTriggerIndex;
    const trigger = items[triggerIndex];
    // Older completed turns without a receipt can use their original user
    // boundary; an unconfirmed continuation can only be inferred while live.
    if ((question && trigger?.type !== "question_answer") || (turn.type === "agent" && trigger?.type !== "user")) continue;
    if (!isInChatSession(turn, sessionId) || (!trigger && !run.parentClientTurnId && !run.parentTurnId && !run.turnId)) continue;
    const start = trigger?.type === "user" ? parseTime(trigger.createdAt) : Math.max(
      ...[trigger?.type === "question_answer" ? parseTime(trigger.updatedAt) : Number.NaN, itemStart(turn)].filter(Number.isFinite),
    );
    if (turn.type === "streaming" && !Number.isFinite(start)) continue;
    const terminal = turn.type === "agent" ? terminalEventTime(turn) : Number.POSITIVE_INFINITY;
    const nextTurnIndex = turnItems.find((entry) => entry.index > turnIndex)?.index ?? items.length;
    const endIndex = turn.type === "agent" ? turnIndex : nextTurnIndex;
    for (let index = triggerIndex + 1; index < endIndex; index += 1) {
      const candidate = items[index];
      if (question && turn.type === "streaming" && candidate.type === "question_answer") break;
      if (candidate.type !== "user" || !isSentFollowup(candidate) || consumed.has(candidate.id)
        || confirmed.has(candidate.clientTurnId!) || candidate[steerConsumptionOwner]
        || Boolean(candidate.forkInherited) !== Boolean(turn.forkInherited)
        || (turn.type === "streaming" && candidate.queuedFrom !== true)) continue;
      const createdAt = parseTime(candidate.createdAt);
      if (!Number.isFinite(createdAt) || (Number.isFinite(start) && createdAt < start) || createdAt > terminal) continue;
      inferred.set(candidate, inferred.has(candidate) ? null : turn);
    }
  }
  for (const [message, owner] of inferred) if (owner) placeSteer(message, owner);
  for (const messages of messagesByTurn.values()) messages.sort((left, right) => parseTime(left.createdAt) - parseTime(right.createdAt));

  const questionMessages = new Map<string, TimelineQuestionMessage[]>();
  const placedQuestionIds = new Set<string>();
  const standaloneAnswers = new Map<string, AnswerItem>();
  const place = (owner: TurnItem, message: TimelineQuestionMessage) => {
    const id = owner.type === "agent" ? owner.response.clientTurnId : owner.clientTurnId;
    if (!id) return false;
    const messages = questionMessages.get(id) || [];
    messages.push(message);
    questionMessages.set(id, messages);
    return true;
  };
  for (const item of items) {
    if (item.type !== "question_answer") continue;
    const question = questions.find(q => q.questionId === item.questionId);
    const client = item.originClientTurnId || question?.originClientTurnId;
    const turn = item.originTurnId || question?.originTurnId;
    const askedAt = item.askedAt || question?.createdAt;
    const sameRevision = (item.revision ?? 0) === (question?.questionFeedbackRevision ?? 0);
    const answerTime = (sameRevision && question?.answeredAt) || item.updatedAt;
    if (!(client || turn) || !askedAt || !answerTime) continue;
    let owners = client
      ? turnItems.filter(({ item: entry }) => {
        const run = entry.type === "agent" ? entry.response : entry;
        return run.clientTurnId === client;
      })
      : [];
    if (!owners.length && turn) {
      owners = turnItems.filter(({ item: entry }) => {
        const run = entry.type === "agent" ? entry.response : entry;
        const tid = run.turnId || (entry.type === "agent" ? entry.response.turn_id : "");
        return tid === turn;
      });
    }
    if (owners.length !== 1) continue;
    const askingTurn = owners[0].item;
    const answered = parseTime(answerTime);
    if (!(answered >= parseTime(askedAt))) continue;
    const answer = { ...item, updatedAt: answerTime, question: item.question ?? question?.question };
    if (answer.question && !placedQuestionIds.has(answer.questionId) && hasTimeline(askingTurn)
      && place(askingTurn, { kind: "ask", answer, timestamp: askedAt })) {
      placedQuestionIds.add(answer.questionId);
    }
    // A person can reply while a different run is working. Its timeline owns the
    // position of the answer, while the question stays with the turn that asked.
    const overlapping = turnItems.map(entry => entry.item).filter(turn => turnContainsAnswer(turn, answered));
    const host = overlapping.reduce<TurnItem | undefined>((latest, next) =>
      !latest || itemStart(next) >= itemStart(latest) ? next : latest, undefined);
    if (host && place(host, { kind: "answer", answer, timestamp: answerTime })) consumed.add(item.id);
    else standaloneAnswers.set(item.id, answer);
  }
  const projected = items.filter(item => !consumed.has(item.id)).map(item => standaloneAnswers.get(item.id) || item);
  return { items: projected, messagesByTurn, initialUsersByTurnId, questionMessages, placedQuestionIds };
}

function isInChatSession(item: TurnItem, sessionId: string): boolean {
  const session = item.type === "agent" ? item.response.sessionId || item.response.session_id : item.sessionId;
  return Boolean(item.forkInherited || !session || !sessionId || session === sessionId);
}

function belongsToRun(item: TurnItem, owner: SteerConsumptionOwner, sessionId: string): boolean {
  const run = item.type === "agent" ? item.response : item;
  const session = run.sessionId || (item.type === "agent" ? item.response.session_id : undefined) || sessionId;
  const turnId = run.turnId || (item.type === "agent" ? item.response.turn_id : undefined);
  return (!session || session === owner.sessionId) && run.clientTurnId === owner.clientTurnId
    && (!owner.turnId || !turnId || owner.turnId === turnId);
}

function hasTimeline(turn: TurnItem) {
  return Boolean((turn.timeline || (turn.type === "agent" ? turn.response.timeline : undefined))?.length);
}

function turnContainsAnswer(owner: TurnItem, answered: number) {
  const timeline = owner.timeline || (owner.type === "agent" ? owner.response.timeline : undefined);
  const startedAt = owner.type === "streaming" ? owner.createdAt : owner.response.startedAt;
  if (!Number.isFinite(answered)
    || !(parseTime(startedAt) < answered || timeline?.some(event => parseTime(event.timestamp) <= answered))) return false;
  return owner.type === "streaming" || terminalEventTime(owner) >= answered
    || timeline?.some(event => parseTime(event.timestamp) >= answered);
}

/** Historical attribution is looked up only for question IDs present in the selected chat. */
export function missingTimelineAnswerSources(items: ConversationItem[], known: AgentQuestion[]) {
  const knownIds = new Set(known.filter(question => question.createdAt && (question.originClientTurnId || question.originTurnId))
    .map(question => question.questionId));
  if (!items.some(item => item.type === "agent" || item.type === "streaming")) return [];
  return [...new Set(items.flatMap(item => {
    if (item.type !== "question_answer" || knownIds.has(item.questionId)
      || (item.askedAt && (item.originClientTurnId || item.originTurnId))) return [];
    return Number.isFinite(parseTime(item.updatedAt)) ? [item.questionId] : [];
  }))];
}

function isSentFollowup(item: UserConversationItem): boolean {
  return Boolean(item.clientTurnId)
    && item.composerQueued !== true
    && !item.queueStatus;
}

function terminalEventTime(turn: Extract<ConversationItem, { type: "agent" }>): number {
  return parseTime(turn.completedAt || turn.response.completedAt);
}

function parseTime(value?: string): number {
  if (!value) return Number.NaN;
  const timestamp = Date.parse(value);
  return Number.isFinite(timestamp) ? timestamp : Number.NaN;
}
