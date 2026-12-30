import { wasQuestionSkipped } from "./question-answer";
import type { AgentQuestion } from "./api/types";
import type { TimelineQuestionMessage } from "./chat-steering-projection";
import type { ConversationItem } from "./chat-types";

export type QuestionVisualOwner =
  | "interactive_card"
  | "settled_qa"
  | "process_timeline"
  | "transient_heartbeat";

export type QuestionVisualOwnership = {
  ownersByQuestionId: Map<string, QuestionVisualOwner>;
  activeInteractiveCardIds: Set<string>;
  pendingPromptQuestionIds: Set<string>;
  settledQuestionIds: Set<string>;
  hasVisibleInteractiveQuestionCard: boolean;
  suppressedNoticeQuestionIds: Set<string>;
  shouldSuppressStreamingHeartbeat: (turnPendingQuestionId?: string) => boolean;
  shouldRenderStandalonePrompt: (
    questionId: string,
    alreadyRenderedStandalone: ReadonlySet<string>,
  ) => boolean;
};

/**
 * Resolve a single authoritative visual owner per `questionId` using the
 * priority order:
 *   interactive card (dock / inline / reply) > settled Q&A > process timeline > transient heartbeat.
 */
export function projectQuestionVisualOwners({
  items,
  pendingQuestionPrompts,
  inlineActionQuestionIds,
  openDockQuestionId,
  pendingReplyQuestionId,
  placedQuestionIds,
  steeringQuestionMessages,
}: {
  items: readonly ConversationItem[];
  pendingQuestionPrompts: readonly AgentQuestion[];
  inlineActionQuestionIds: ReadonlySet<string>;
  openDockQuestionId?: string;
  pendingReplyQuestionId?: string;
  placedQuestionIds: ReadonlySet<string>;
  steeringQuestionMessages?: ReadonlyMap<string, TimelineQuestionMessage[]>;
}): QuestionVisualOwnership {
  const ownersByQuestionId = new Map<string, QuestionVisualOwner>();
  const activeInteractiveCardIds = new Set<string>(inlineActionQuestionIds);
  if (openDockQuestionId && !pendingReplyQuestionId) {
    activeInteractiveCardIds.add(openDockQuestionId);
  }
  if (pendingReplyQuestionId) {
    activeInteractiveCardIds.add(pendingReplyQuestionId);
  }

  const pendingPromptQuestionIds = new Set<string>();
  for (const question of pendingQuestionPrompts) {
    if (question.questionId) {
      pendingPromptQuestionIds.add(question.questionId);
    }
  }

  const settledQuestionIds = new Set<string>(placedQuestionIds);
  const recordSettledAnswer = (answer: Pick<Extract<ConversationItem, { type: "question_answer" }>, "questionId" | "answerAction" | "selectedOptionId" | "question" | "attachments">) => {
    if (!answer.questionId) return;
    if (wasQuestionSkipped(answer) && !(answer.attachments?.length)) return;
    if (answer.question) {
      settledQuestionIds.add(answer.questionId);
    }
  };
  for (const item of items) {
    if (item.type === "question_answer") {
      recordSettledAnswer(item);
    }
  }
  if (steeringQuestionMessages) {
    for (const messages of steeringQuestionMessages.values()) {
      for (const message of messages) {
        if (message.kind === "answer") {
          recordSettledAnswer(message.answer);
        } else if (message.kind === "ask" && message.answer.questionId) {
          settledQuestionIds.add(message.answer.questionId);
        }
      }
    }
  }

  for (const questionId of settledQuestionIds) {
    ownersByQuestionId.set(questionId, "settled_qa");
  }
  for (const questionId of pendingPromptQuestionIds) {
    ownersByQuestionId.set(questionId, "interactive_card");
  }
  for (const questionId of activeInteractiveCardIds) {
    ownersByQuestionId.set(questionId, "interactive_card");
  }

  const suppressedNoticeQuestionIds = new Set<string>([
    ...activeInteractiveCardIds,
    ...pendingPromptQuestionIds,
    ...settledQuestionIds,
  ]);

  const hasVisibleInteractiveQuestionCard = activeInteractiveCardIds.size > 0;

  return {
    ownersByQuestionId,
    activeInteractiveCardIds,
    pendingPromptQuestionIds,
    settledQuestionIds,
    hasVisibleInteractiveQuestionCard,
    suppressedNoticeQuestionIds,
    shouldSuppressStreamingHeartbeat(turnPendingQuestionId?: string): boolean {
      if (hasVisibleInteractiveQuestionCard) return true;
      return Boolean(turnPendingQuestionId && suppressedNoticeQuestionIds.has(turnPendingQuestionId));
    },
    shouldRenderStandalonePrompt(
      questionId: string,
      alreadyRenderedStandalone: ReadonlySet<string>,
    ): boolean {
      if (!questionId) return false;
      if (placedQuestionIds.has(questionId)) return false;
      if (activeInteractiveCardIds.has(questionId)) return false;
      if (pendingPromptQuestionIds.has(questionId)) return false;
      if (alreadyRenderedStandalone.has(questionId)) return false;
      return true;
    },
  };
}
