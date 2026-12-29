import { answerAgentQuestion, type AgentQuestion } from "../../../lib/api";
import type { ChatAttachment, ConversationItem } from "../../../lib/chat-types";
import { questionAnswerItem } from "../../../lib/question-answer";
import { serializeChatAttachments } from "../../../lib/conversation-utils";

type AnswerOwner = { id: string; sessionId?: string; projectPath?: string };
type AnswerReceipt = Awaited<ReturnType<typeof answerAgentQuestion>>;
type AnswerOperation = (questionId: string, optionId: string, value: string, attachments?: ChatAttachment[], displayedCaptureUris?: string[]) => Promise<boolean>;

export function createQuestionAnswerActions(input: {
  endpoint: string;
  getQuestion(questionId: string): AgentQuestion | undefined;
  loadOwner(question: AgentQuestion): Promise<AnswerOwner | undefined>;
  inFlight: Set<string>;
  activateChat(): void;
  updateQuestion(question: AgentQuestion): void;
  persistAnswer(chatId: string, item: Extract<ConversationItem, { type: "question_answer" }>): void;
  refreshContinuations(): void;
  unavailableMessage(): string;
  reportFailure(cause: unknown): string;
}): { answerFromCard: (questionId: string, optionId: string, value: string, displayedCaptureUris?: string[]) => Promise<void>; submitFromComposer: AnswerOperation } {
  const submitAnswer: AnswerOperation = async (questionId, optionId, value, attachments = [], displayedCaptureUris) => {
    input.activateChat();
    const question = input.getQuestion(questionId);
    if (!question || question.status !== "pending") return false;
    const key = `${question.questionId}:${question.questionFeedbackRevision ?? 0}`;
    if (input.inFlight.has(key)) return false;

    input.inFlight.add(key);
    try {
      return await answerQuestion(question, optionId, value, attachments, displayedCaptureUris);
    } catch (cause) {
      throw new Error(input.reportFailure(cause));
    } finally {
      input.inFlight.delete(key);
    }
  };

  const answerFromCard = async (questionId: string, optionId: string, value: string, displayedCaptureUris?: string[]) => {
    if (!await submitAnswer(questionId, optionId, value, [], displayedCaptureUris)) {
      throw new Error(input.unavailableMessage());
    }
  };

  async function answerQuestion(
    question: AgentQuestion,
    optionId: string,
    value: string,
    attachments: ChatAttachment[],
    displayedCaptureUris?: string[],
  ): Promise<boolean> {
    const owner = await input.loadOwner(question);
    const latest = input.getQuestion(question.questionId);
    if (!latest || latest.status !== "pending"
      || latest.questionFeedbackRevision !== question.questionFeedbackRevision) return false;
    const receipt: AnswerReceipt = await answerAgentQuestion(input.endpoint, question.questionId, {
      answer: value,
      selectedOptionId: optionId,
      ...(displayedCaptureUris ? { displayedCaptureUris } : {}),
      ...(attachments.length ? { attachments: serializeChatAttachments(attachments) } : {}),
      sessionId: question.sessionId || owner?.sessionId,
      projectRoot: question.projectRoot || owner?.projectPath || undefined,
    });
    const questionContinuation = receipt.question.runtimeContinuation;
    const receiptContinuation = receipt.runtimeContinuation;
    const runtimeContinuation = questionContinuation || receiptContinuation
      ? {
          ...question.runtimeContinuation,
          ...questionContinuation,
          ...receiptContinuation,
          sessionId: receiptContinuation?.sessionId || questionContinuation?.sessionId || question.sessionId || owner?.sessionId,
        }
      : question.runtimeContinuation;
    input.updateQuestion({
      ...receipt.question,
      runtimeContinuation,
    });
    if (owner) {
      const visualRejection = question.kind === "visual_checkpoint"
        && question.options?.some(option => option.id === optionId && (option.resolution === "fail" || option.id === "fail"));
      input.persistAnswer(owner.id, questionAnswerItem(
        receipt.question,
        visualRejection ? value : receipt.question.answer || value,
        attachments,
      ));
    }
    input.refreshContinuations();
    return true;
  }

  // Card errors drive Retry. The composer retains the draft and already received the shared error notice.
  const submitFromComposer: AnswerOperation = (...args) => submitAnswer(...args).catch(() => false);
  return { answerFromCard, submitFromComposer };
}
