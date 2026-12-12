import type { TFunction } from "i18next";
import type { RuntimePendingItem, RuntimePendingItemTarget } from "../../components/runtime/runtime-pending-items";
import type { AgentApproval, AgentRuntimeRun } from "../../lib/api";
import type { ChatThread } from "../../lib/chat-types";
import { presentApproval } from "../../lib/approval-presentation";
import type { pendingQuestionReviewTargets, runtimeReviewTargets } from "../../lib/runtime-scope";

export function runtimePendingItems({
  t, questions, approvals, runtimeReviews, approvalOwner, openQuestionReview, openPendingApprovalOwner, openRunReview,
}: {
  t: TFunction;
  questions: ReturnType<typeof pendingQuestionReviewTargets>["targets"];
  approvals: readonly AgentApproval[];
  runtimeReviews: ReturnType<typeof runtimeReviewTargets>;
  approvalOwner: (approval: AgentApproval) => ChatThread | undefined;
  openQuestionReview: (chat: ChatThread, questionId: string) => void;
  openPendingApprovalOwner: (approval: AgentApproval) => void;
  openRunReview: (chat: ChatThread, run: AgentRuntimeRun) => void;
}) {
  const pendingItemsByChat = new Map<string, RuntimePendingItem[]>();
  const addPendingItem = (chat: ChatThread, item: RuntimePendingItemTarget) => {
    const items = pendingItemsByChat.get(chat.id) ?? [];
    items.push({ ...item, chatTitle: chat.title || t("header.currentSession") });
    pendingItemsByChat.set(chat.id, items);
  };
  for (const { chat, question } of questions) {
    const kind = question.kind === "visual_checkpoint" ? "acceptance" : question.sourceTool === "call_user" ? "userAction" : "question";
    addPendingItem(chat, {
      id: `question:${question.questionId}`, kind, title: question.question || question.header || t("questionCard.label"),
      onOpen: () => openQuestionReview(chat, question.questionId),
    });
  }
  for (const approval of approvals) {
    const owner = approvalOwner(approval);
    if (owner && !owner.archived) addPendingItem(owner, {
      id: `approval:${approval.id}`, kind: "approval", title: presentApproval(approval, t).title,
      onOpen: () => openPendingApprovalOwner(approval),
    });
  }
  for (const { chat, run, kind } of runtimeReviews) {
    addPendingItem(chat, {
      id: `review:${chat.id}:${run.turnId}`, kind: "runtimeReview", reviewKind: kind,
      onOpen: () => openRunReview(chat, run),
    });
  }
  return [...pendingItemsByChat.values()].flat();
}
