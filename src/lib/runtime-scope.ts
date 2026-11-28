import type { AgentApproval, AgentProgress, AgentQuestion, AgentRuntimeRun } from "./api";
import type { ChatThread, ConversationItem } from "./chat-types";
import { normalizeProjectPathKey } from "./project-path";
import { approvalIdFromResponse } from "./runtime-parsing";
import { chatReplyMarker } from "./chat-unread";
import { matchesParentTurn } from "./runtime-run-status";

export type RuntimeScope = {
  sessionId: string;
  projectRoot: string;
};

function sameProject(left?: string, right?: string): boolean {
  return normalizeProjectPathKey(left) === normalizeProjectPathKey(right);
}

export function approvalBelongsToRuntimeScope(
  approval: AgentApproval,
  scope: RuntimeScope,
  options: { requireSession?: boolean } = {},
): boolean {
  const sessionId = scope.sessionId.trim();
  const taskSessionId = approval.taskContext?.sessionId?.trim() || "";
  if (options.requireSession) {
    if (!sessionId || !taskSessionId || taskSessionId !== sessionId) return false;
  }
  if (!sameProject(approval.projectRoot, scope.projectRoot)) return false;
  return true;
}

export function pendingApprovalOwner(approval: AgentApproval, chats: ChatThread[]): ChatThread | undefined {
  if (approval.status !== "pending") return undefined;
  const taskSessionId = approval.taskContext?.sessionId?.trim();
  const candidates = chats.filter((chat) => approvalBelongsToRuntimeScope(
    approval,
    { sessionId: chat.sessionId, projectRoot: chat.projectPath },
    { requireSession: Boolean(taskSessionId) },
  ));
  if (taskSessionId && candidates.length === 1) return candidates[0];

  const receiptOwners = candidates.filter((chat) => chat.items.some((item) => (
    item.type === "agent" && approvalIdFromResponse(item.response) === approval.id
  )));
  return receiptOwners.length === 1 ? receiptOwners[0] : undefined;
}

export function pendingApprovalReviewTarget(approvals: AgentApproval[], chats: ChatThread[], activeChatId: string): AgentApproval | undefined {
  const owners = approvals.flatMap((approval) => {
    const owner = pendingApprovalOwner(approval, chats);
    return owner ? [{ approval, owner }] : [];
  });
  return (owners.find(({ owner }) => owner.id === activeChatId) ?? owners[0])?.approval;
}

export function runtimeProgressOwner(progress: AgentProgress, chats: ChatThread[]): ChatThread | undefined {
  const sessionId = progress.sessionId?.trim();
  if (!sessionId) return undefined;
  const matches = chats.filter((chat) => !chat.archived && chat.sessionId === sessionId
    && (!progress.projectRoot || sameProject(progress.projectRoot, chat.projectPath)));
  return matches.length === 1 ? matches[0] : undefined;
}

export function questionBelongsToRuntimeScope(
  question: AgentQuestion,
  scope: RuntimeScope,
  options: { requireSession?: boolean } = {},
): boolean {
  const sessionId = scope.sessionId.trim();
  const questionSessionId = question.sessionId?.trim() || "";
  if (options.requireSession) {
    if (!sessionId || !questionSessionId || questionSessionId !== sessionId) return false;
  }
  return sameProject(question.projectRoot, scope.projectRoot);
}

export function filterQuestionsForRuntimeScope(
  questions: AgentQuestion[],
  scope: RuntimeScope,
): AgentQuestion[] {
  if (!scope.sessionId.trim()) return [];
  return questions.filter((question) => questionBelongsToRuntimeScope(question, scope, { requireSession: true }));
}

/** A shared session requires durable Question or origin-turn evidence before projecting activity. */
export function questionContinuationOwner(
  chats: ChatThread[],
  question: Pick<AgentQuestion, "questionId" | "sessionId" | "originClientTurnId" | "originTurnId" | "projectRoot" | "runtimeContinuation">,
): ChatThread | undefined {
  const sessionId = question.runtimeContinuation?.sessionId || question.sessionId;
  if (!sessionId) return undefined;
  const candidates = chats.filter((chat) => chat.sessionId === sessionId
    && (!question.projectRoot || sameProject(chat.projectPath, question.projectRoot)));
  if (candidates.length <= 1) return candidates[0];
  const answered = candidates.filter((chat) => chat.items.some((item) =>
    item.type === "question_answer" && item.questionId === question.questionId));
  if (answered.length) return answered.length === 1 ? answered[0] : undefined;
  const { originClientTurnId, originTurnId } = question;
  const origins = candidates.filter((chat) => chat.items.some((item) => {
    if (item.type === "user") return Boolean(originClientTurnId && item.clientTurnId === originClientTurnId);
    if (item.type !== "agent" || !(originClientTurnId || originTurnId)) return false;
    const response = item.response;
    const responseSessionId = response.sessionId || response.session_id;
    return (!responseSessionId || responseSessionId === sessionId)
      && (!originClientTurnId || response.clientTurnId === originClientTurnId)
      && (!originTurnId || (response.turnId || response.turn_id) === originTurnId);
  }));
  if (origins.length) return origins.length === 1 ? origins[0] : undefined;
  const clientTurnId = question.runtimeContinuation?.clientTurnId;
  if (!clientTurnId) return undefined;
  const streamOwners = candidates.filter((chat) => chat.items.some((item) =>
    item.type === "streaming" && item.clientTurnId === clientTurnId));
  return streamOwners.length === 1 ? streamOwners[0] : undefined;
}

export function pendingQuestionReviewTargets(chats: ChatThread[], questions: AgentQuestion[], activeChatId: string) {
  const targets = questions.filter((question) => question.status === "pending" && question.sourceTool !== "runtime_tool_loop").flatMap((question) => {
    const chat = questionContinuationOwner(chats, question);
    if (!chat || chat.archived || chat.sessionReadOnly
      || chat.items.some((item) => item.type === "question_answer" && item.questionId === question.questionId)) return [];
    return [{ chat, question }];
  });
  const questionIds = new Set(targets.map(({ question }) => question.questionId));
  return {
    questionIds,
    targets: [
      ...targets.filter(({ chat }) => chat.id === activeChatId),
      ...targets.filter(({ chat }) => chat.id !== activeChatId),
    ],
  };
}

export function runtimeTurnItemForChat(chat: ChatThread | undefined, run: Pick<AgentRuntimeRun, "clientTurnId" | "turnId">) {
  return chat?.items.find((item): item is Extract<ConversationItem, { type: "agent" }> => item.type === "agent"
    && matchesParentTurn({ clientTurnId: item.response.clientTurnId, turnId: item.response.turnId || item.response.turn_id },
      run.clientTurnId, run.turnId));
}

function runtimeReviewItemForChat(
  chat: ChatThread | undefined,
  runtimeAttention: AgentRuntimeRun[],
  questions: AgentQuestion[] = [],
) {
  return chat?.items.find((item): item is Extract<ConversationItem, { type: "agent" }> => {
    if (item.type !== "agent" || !runtimeAttention.some(run => matchesParentTurn(
      { clientTurnId: item.response.clientTurnId, turnId: item.response.turnId || item.response.turn_id },
      run.clientTurnId, run.turnId,
    ))) return false;
    const reason = item.response.plan?.completionGate?.reason;
    if (reason === "visual_checkpoint_pending") return false;
    if (reason !== "question_pending") {
      if (reason) return true;
      const originTurnId = item.response.turnId || item.response.turn_id;
      // Older continuation receipts lost their completion gate. The exact
      // Question record still owns its pending/answered state.
      return !questions.some((question) => (
        (Boolean(question.originClientTurnId) && question.originClientTurnId === item.response.clientTurnId)
        || (Boolean(question.originTurnId) && question.originTurnId === originTurnId)
      ) && questionBelongsToRuntimeScope(
        question, { sessionId: chat.sessionId, projectRoot: chat.projectPath }, { requireSession: true },
      ));
    }
    // Channel project selection uses the same gate but has no Question card.
    return item.response.steps?.some((step) => step.tool === "vrcforge_request_project_selection"
      && !("historical" in step && step.historical === true)
      && step.result !== null && typeof step.result === "object"
      && "projectSelectionRequested" in step.result && step.result.projectSelectionRequested === true) ?? false;
  });
}

export type RuntimeReviewKind = "review" | "projectSelection" | "verificationRequired" | "verificationFailed";

function runtimeReviewKind(reason?: string): RuntimeReviewKind {
  switch (reason) {
    case "question_pending": return "projectSelection";
    case "verification_required": return "verificationRequired";
    case "verification_failed": return "verificationFailed";
    default: return "review";
  }
}

export function runtimeReviewTargets(chats: ChatThread[], runs: AgentRuntimeRun[], questions: AgentQuestion[]) {
  return runs.flatMap((run) => {
    if (run.status !== "blocked" || !run.sessionId || !run.clientTurnId || !run.turnId) return [];
    const candidates = chats.filter(chat => !chat.archived && !chat.sessionReadOnly && chat.sessionId === run.sessionId
      && (!run.projectRoot || sameProject(chat.projectPath, run.projectRoot)));
    const exact = candidates.filter(chat => runtimeTurnItemForChat(chat, run));
    const owners = exact.length ? exact : candidates;
    if (owners.length !== 1) return [];
    const chat = owners[0];
    const item = runtimeTurnItemForChat(chat, run);
    const reason = item?.response.plan?.completionGate?.reason || run.completionReason || run.reason;
    if (item && !runtimeReviewItemForChat(chat, [run], questions)) return [];
    if (run.notificationQuestionId || reason === "visual_checkpoint_pending"
      || (reason === "question_pending" && !run.projectSelectionRequested && !item)) return [];
    // Catalog-only histories use the durable notification projection. Old rows
    // without a completion reason need their matching chat receipt to qualify.
    if (!item && !run.completionReason && run.reason !== "tool_poll_timeout") return [];
    const marker = item ? chatReplyMarker(item) : run.completedAt || run.updatedAt;
    const viewed = chat.lastViewedAt;
    const alreadyViewed = Boolean(viewed && (viewed === marker || viewed === run.turnId
      || Date.parse(viewed) >= Date.parse(marker || "")));
    const kind = runtimeReviewKind(reason);
    if (kind === "review" && alreadyViewed) return [];
    return [{ chat, run, kind, unread: !alreadyViewed }];
  });
}
