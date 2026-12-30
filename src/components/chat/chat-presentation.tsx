import type { AnswerFromCard } from "../../features/chat/turns/answer-question";
import { approvalIdFromResponse } from "../../lib/runtime-parsing";
import { HelpCircle } from "lucide-react";
import { useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import type { AgentApproval, AgentQuestion, AgentRuntimeRun } from "../../lib/api";
import type { ConversationItem } from "../../lib/chat-types";
import { AgentQuestionCard, isManualActionQuestion } from "./agent-question-card";
import { projectAgentQuestionContinuation, questionContinuationDisplay } from "../../hooks/use-runtime-turn-continuation";
import { ChatMarkdown } from "./chat-markdown";
import { mergeConversationTimelineItems } from "../../lib/chat-thread";
import { withoutCancelledTurns } from "../../lib/chat-cancellations";
import { projectSubAgentRegistry } from "../../lib/subagent-ui";
import type { SubAgentTask } from "../../lib/api/sub-agents";
import { projectConversationSteeringMessages } from "../../lib/chat-steering-projection";
import { useChatQuestionSources } from "../../hooks/use-chat-question-sources";
import { projectProcessRounds } from "../../lib/chat-process-rounds";
import { projectQuestionVisualOwners } from "../../lib/chat-question-ownership";
import { capturePreviewsForQuestion } from "../../features/chat/questions/capture-previews";
import { runtimePendingQuestionId } from "../../lib/chat-timeline-presentation";
import { runtimeTurnActivityStatus } from "../../lib/runtime-run-status";
import { useQuestionDockPresentation } from "../../lib/chat-question-dock";
import type { ReactNode } from "react";

const NO_APPROVALS: AgentApproval[] = [];
const NO_QUESTIONS: AgentQuestion[] = [];

function useChatPresentation({
  conversation: sourceItems,
  sessionHandoffSourceChatId,
  runtimeRuns,
  agentQuestions,
  scopedPendingApprovals = NO_APPROVALS, approvalReveal,
  resourceImageEndpoint,
  resourceChatId,
  resourceProjectPath,
  runtimeSessionId,
  readOnlyHistory,
  subAgentTasks,
  editingItemId,
  onAnswerQuestion,
  onDismissQuestion,
  onQuestionSpeechDismissed,
  onReopenQuestion,
  reviewQuestionReveal,
  onReplyInChat,
  dismissedQuestionIds,
  pendingReplyQuestionId,
}: {
  conversation: ConversationItem[];
  sessionHandoffSourceChatId: string;
  runtimeRuns: AgentRuntimeRun[];
  agentQuestions: AgentQuestion[];
  scopedPendingApprovals?: AgentApproval[];
  approvalReveal?: { approvalId: string } | null;
  resourceImageEndpoint?: string;
  resourceChatId?: string;
  resourceProjectPath?: string;
  runtimeSessionId?: string;
  readOnlyHistory?: boolean;
  subAgentTasks?: SubAgentTask[];
  editingItemId: string;
  onAnswerQuestion: AnswerFromCard;
  onDismissQuestion: (questionId: string) => void;
  onQuestionSpeechDismissed?: (questionId: string) => void;
  onReopenQuestion?: (questionId: string) => void;
  reviewQuestionReveal?: { questionId: string } | null;
  onReplyInChat?: (questionId: string) => void;
  dismissedQuestionIds?: ReadonlySet<string>;
  pendingReplyQuestionId?: string;
}) {
  const { t } = useTranslation();
  const conversation = useMemo(() => withoutCancelledTurns(sourceItems), [sourceItems]);
  const projectedAgentQuestions = useMemo(
    () =>
      agentQuestions.length ? agentQuestions.map((question) => projectAgentQuestionContinuation(question, runtimeRuns)) : NO_QUESTIONS,
    [agentQuestions, runtimeRuns],
  );
  const pendingAgentQuestions = projectedAgentQuestions.filter((question) => questionContinuationDisplay(question) !== "settled");
  const retiredLoopPauses = new Set(projectedAgentQuestions
    .filter((question) => question.retiredLoopPause)
    .map((question) => question.originClientTurnId));
  const activeQuestionContinuation = pendingAgentQuestions.find(
    (question) => questionContinuationDisplay(question) === "active",
  );
  // The transcript and the question service can refresh in either order.
  const answeredQuestions = new Map<string, number>();
  for (const item of conversation) {
    if (item.type !== "question_answer") continue;
    answeredQuestions.set(item.questionId, Math.max(answeredQuestions.get(item.questionId) ?? -1, item.revision ?? 0));
  }
  const pendingQuestionPrompts = pendingAgentQuestions.filter(question =>
    questionContinuationDisplay(question) === "pending"
    && (answeredQuestions.get(question.questionId) ?? -1) < (question.questionFeedbackRevision ?? 0));
  const pendingReplyQuestion = pendingQuestionPrompts.find((question) => question.questionId === pendingReplyQuestionId);
  const questionReveal = reviewQuestionReveal ?? undefined;
  const [questionCardVisible, setQuestionCardVisible] = useState(false);
  const { items: registryLifecycle, activeEvents: activeSubAgentEvents } = useMemo(() => projectSubAgentRegistry(
    subAgentTasks || [], t("agent.subagentTask"),
  ), [subAgentTasks, t]);
  const historyQuestions = useChatQuestionSources(conversation, agentQuestions, resourceImageEndpoint,
    runtimeSessionId, resourceProjectPath);
  const itemProjections = useMemo(() => new WeakMap<ConversationItem, ConversationItem>(), [sessionHandoffSourceChatId]);
  const steeringProjection = useMemo(() => projectConversationSteeringMessages(mergeConversationTimelineItems(conversation.filter(
    (item) => item.type !== "user" || item.id === editingItemId
      || !(item.composerQueued || (
      item.queuedFrom && (item.queueStatus === "queued" || item.queueStatus === "waiting_for_resources"
        || item.queueStatus === "paused" || item.queueStatus === "cancelled")
    )),
  ), registryLifecycle, itemProjections), historyQuestions, runtimeSessionId), [conversation, editingItemId, registryLifecycle, itemProjections, historyQuestions, runtimeSessionId]);
  const { items: conversationItems, rounds: processRounds } = useMemo(() => projectProcessRounds(steeringProjection.items.map((item) => {
    if (item.type !== "question_answer") return item;
    if (item.question !== undefined && item.answerAction !== undefined) return item;
    const receipt = agentQuestions.find((candidate) => candidate.questionId === item.questionId);
    if (!receipt) return item;
    const sameRevision = item.revision !== undefined && (receipt.questionFeedbackRevision ?? 0) === item.revision;
    const selectedOptionId = item.selectedOptionId ?? (sameRevision ? receipt.selectedOptionId : undefined);
    const answerAction = item.answerAction ?? (sameRevision ? receipt.answerAction : undefined);
    const question = item.question ?? receipt.question;
    return question !== item.question || selectedOptionId !== item.selectedOptionId || answerAction !== item.answerAction
      ? { ...item, question, selectedOptionId, answerAction }
      : item;
  }), runtimeSessionId, new Set([
    ...agentQuestions.flatMap(question => [question.originClientTurnId || "", question.originTurnId || ""]),
    ...scopedPendingApprovals.flatMap(approval => [approval.taskContext?.clientTurnId || "", approval.taskContext?.turnId || "", approval.id]),
  ])), [steeringProjection, agentQuestions, runtimeSessionId, scopedPendingApprovals]);
  const turnOrigins = new Map<string, Extract<ConversationItem, { type: "agent" | "streaming" }>>();
  for (const item of conversationItems) {
    if (item.type === "agent") {
      const { clientTurnId, turnId, turn_id } = item.response;
      if (clientTurnId) turnOrigins.set(clientTurnId, item);
      const backendTurnId = turnId || turn_id;
      if (backendTurnId) turnOrigins.set(backendTurnId, item);
    } else if (item.type === "streaming") {
      turnOrigins.set(item.clientTurnId, item);
      if (item.turnId) turnOrigins.set(item.turnId, item);
    }
  }
  const questionOrigin = (question: AgentQuestion | undefined) => {
    if (!question) return undefined;
    const clientTurnId = question.originClientTurnId || "";
    return turnOrigins.get(clientTurnId)
      || turnOrigins.get(question.originTurnId || "");
  };
  const isLiveTurn = (origin?: Extract<ConversationItem, { type: "agent" | "streaming" }>) => {
    if (!origin) return false;
    if (origin.type === "streaming") {
      return runtimeTurnActivityStatus(runtimeRuns, origin.sessionId || runtimeSessionId, origin.clientTurnId) !== false;
    }
    const { response } = origin;
    return !origin.completedAt && !response.completedAt
      && runtimeTurnActivityStatus(runtimeRuns, response.sessionId || response.session_id || runtimeSessionId, response.clientTurnId) === true;
  };
  const liveQuestions = pendingQuestionPrompts.filter(question => isLiveTurn(questionOrigin(question)));
  const pendingQuestionsByOrigin = new Map<ConversationItem, AgentQuestion[]>();
  const inlineActionQuestionIds = new Set<string>();
  const blockingQuestionIds = new Set<string>();
  for (const question of pendingQuestionPrompts) {
    const origin = questionOrigin(question);
    if (!origin || origin.forkInherited || readOnlyHistory) continue;
    const response = origin.type === "agent" ? origin.response : undefined;
    const isPendingReceipt = response && runtimePendingQuestionId(response) === question.questionId;
    if (question.blocking === true || (question.blocking !== false && (question.needsUserAction || isPendingReceipt))) {
      blockingQuestionIds.add(question.questionId);
    }
    if (isManualActionQuestion(question) && (question.needsUserAction === true || isPendingReceipt)) {
      inlineActionQuestionIds.add(question.questionId);
    }
    const questions = pendingQuestionsByOrigin.get(origin) || [];
    const receiptSummary = isPendingReceipt ? response.plan.businessStatus?.userActionSummary : undefined;
    questions.push(receiptSummary && !question.userActionSummary ? { ...question, userActionSummary: receiptSummary } : question);
    pendingQuestionsByOrigin.set(origin, questions);
  }
  const approvalsByOrigin = new Map<ConversationItem, AgentApproval[]>();
  const attachedApprovalIds = new Set<string>();
  if (!readOnlyHistory && !pendingReplyQuestion) {
    for (const approval of scopedPendingApprovals) {
      if (approval.status !== "pending") continue;
      const owner = approval.taskContext;
      const origin = conversationItems.find(item => item.type === "agent" && approvalIdFromResponse(item.response) === approval.id)
        || turnOrigins.get(owner?.clientTurnId || "") || turnOrigins.get(owner?.turnId || "");
      if (!origin || origin.forkInherited || !processRounds.has(origin)) continue;
      approvalsByOrigin.set(origin, [...(approvalsByOrigin.get(origin) || []), approval]);
      attachedApprovalIds.add(approval.id);
    }
  }
  const dockQuestions = pendingQuestionPrompts.filter((question) => !blockingQuestionIds.has(question.questionId) && !inlineActionQuestionIds.has(question.questionId)
    && !dismissedQuestionIds?.has(question.questionId));
  const renderQuestionEntry = (question: AgentQuestion, showPrompt: boolean) => (
    inlineActionQuestionIds.has(question.questionId)
    || (blockingQuestionIds.has(question.questionId) && !dismissedQuestionIds?.has(question.questionId) && !pendingReplyQuestion)
  ) ? (
    <AgentQuestionCard key={question.questionId} inlineAction={inlineActionQuestionIds.has(question.questionId)}
      questions={[question]} reveal={questionReveal} onAnswerQuestion={onAnswerQuestion}
      onDismissQuestion={onDismissQuestion} onReplyInChat={onReplyInChat}
      capturePreviewsForQuestion={questionCapturePreviews} resourceImageContextForQuestion={questionResourceImageContext} />
  ) : (
    <div key={question.questionId} className="mt-2 space-y-2 text-sm" data-chat-question-prompt={question.questionId}>
      {question.question && showPrompt ? (
        <div data-chat-quote-content><ChatMarkdown text={question.question} /></div>
      ) : null}
      <button type="button" className="inline-flex items-center gap-1.5 rounded-full border border-border px-3 py-1.5 text-sm hover:bg-muted"
        onClick={() => onReopenQuestion?.(question.questionId)} data-chat-answer-question={question.questionId}>
        <HelpCircle className="h-4 w-4" aria-hidden="true" />
        {t("questionCard.answerQuestion")}
      </button>
    </div>
  );
  const conversationRenderScope = sessionHandoffSourceChatId || "chat";
  const questionCapturePreviews = (question: AgentQuestion) => readOnlyHistory ? [] : capturePreviewsForQuestion(question, conversationItems);
  const questionResourceImageContext = (question: AgentQuestion) => {
    const capturePreviews = questionCapturePreviews(question);
    if (!capturePreviews.length || !resourceImageEndpoint || !resourceChatId || !resourceProjectPath) return undefined;
    const ownerTurn = String(question.originClientTurnId || "").trim();
    return {
      endpoint: resourceImageEndpoint,
      chatId: resourceChatId,
      projectPath: resourceProjectPath,
      sessionId: capturePreviews[0].sessionId,
      clientTurnId: ownerTurn,
    };
  };
  const openQuestion = useQuestionDockPresentation({ chatId: sessionHandoffSourceChatId, sessionId: runtimeSessionId || "",
    conversation, questions: dockQuestions, liveQuestions, reveal: questionReveal, onSpeechDismissed: onQuestionSpeechDismissed });
  const questionOwnership = projectQuestionVisualOwners({
    items: conversationItems,
    pendingQuestionPrompts,
    inlineActionQuestionIds,
    openDockQuestionId: openQuestion?.questionId,
    pendingReplyQuestionId: pendingReplyQuestion?.questionId,
    placedQuestionIds: steeringProjection.placedQuestionIds,
    steeringQuestionMessages: steeringProjection.questionMessages,
  });
  for (const id of answeredQuestions.keys()) questionOwnership.suppressedNoticeQuestionIds.add(id);
  for (const question of projectedAgentQuestions) {
    if (questionContinuationDisplay(question) !== "pending") questionOwnership.suppressedNoticeQuestionIds.add(question.questionId);
  }
  const questionDock = (
    <AgentQuestionCard
      questions={openQuestion && !pendingReplyQuestion ? [openQuestion] : []}
      reveal={questionReveal}
      onAnswerQuestion={onAnswerQuestion}
      onDismissQuestion={onDismissQuestion}
      onVisibilityChange={setQuestionCardVisible}
      onReplyInChat={onReplyInChat}
      capturePreviewsForQuestion={questionCapturePreviews}
      resourceImageContextForQuestion={questionResourceImageContext}
    />
  );

  const hasHistory = conversation.length > 0;
  // Both surfaces use the same placement decision. Only the history renderer needs the row indexes.
  const history = {
    conversationRenderScope, hasHistory, readOnlyHistory, resourceImageEndpoint, resourceChatId, resourceProjectPath,
    runtimeRuns, runtimeSessionId, subAgentTasks, editingItemId, activeSubAgentEvents,
    conversationItems, processRounds, steeringProjection, projectedAgentQuestions, retiredLoopPauses,
    turnOrigins, isLiveTurn, pendingQuestionPrompts, questionOwnership, pendingQuestionsByOrigin,
    inlineActionQuestionIds, blockingQuestionIds, renderQuestionEntry, approvalsByOrigin, approvalReveal,
  };
  const dock = {
    hasHistory, pendingReplyQuestion, attachedApprovalIds, questionDock, questionCardVisible, activeQuestionContinuation,
    isLiveApproval: (approval: AgentApproval) => {
      const owner = approval.taskContext;
      return isLiveTurn(turnOrigins.get(owner?.clientTurnId || "") || turnOrigins.get(owner?.turnId || ""));
    },
  };
  const attention = { hasHistory, pendingReplyQuestion, conversation, resourceChatId,
    resourceImageEndpoint, resourceProjectPath, runtimeRuns, readOnlyHistory };
  return { history, dock, attention };
}

type Presentation = ReturnType<typeof useChatPresentation>;
export type AttentionView = Readonly<Presentation["attention"]>;
export type HistoryView = Readonly<Presentation["history"]>;
export type DockView = Readonly<Presentation["dock"]>;

export function ChatPresentation({ children, ...source }: Parameters<typeof useChatPresentation>[0] & {
  children: (view: Presentation) => ReactNode;
}) {
  return children(useChatPresentation(source));
}
