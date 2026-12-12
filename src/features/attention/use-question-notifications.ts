import { useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { isTauriRuntime } from "../../lib/app-runtime";
import type { AgentQuestion } from "../../lib/api";
import { normalizeRuntimeNotificationText } from "../../lib/runtime-attention";
import {
  isBlockingAgentQuestion,
  loadAgentQuestionNotificationIds,
  markAgentQuestionNotificationDelivered,
  normalizeAgentQuestionNotificationBody,
  saveAgentQuestionNotificationIds,
  shouldStartAgentQuestionNotification,
  showAgentQuestionNotification,
} from "../../lib/agent-question-notifications";
import { playNotificationSoundOnce } from "../../lib/notification-sound-delivery";

type ChatLookup = (sessionId: string) => { id: string; title: string } | undefined;

export function useQuestionNotifications(chatForSessionId?: ChatLookup) {
  const { t } = useTranslation();
  const [delivered] = useState(loadAgentQuestionNotificationIds);
  const agentQuestionNotificationInflightRef = useRef<Set<string>>(new Set());
  const agentQuestionNotificationStatusRef = useRef(new Map<string, string>());

  function notifyPendingAgentQuestions(questions: AgentQuestion[]) {
    if (!isTauriRuntime()) return;
    for (const question of questions) {
      const questionId = String(question.questionId || "").trim();
      if (!questionId) continue;
      agentQuestionNotificationStatusRef.current.set(questionId, question.status || "");
      if (question.status !== "pending") {
        delivered.delete(questionId);
      }
    }
    saveAgentQuestionNotificationIds(delivered);
    const pending = questions.filter((question) => question.status === "pending" && question.notifyOnCreate === true);
    for (const question of pending) {
      const questionId = String(question.questionId || "").trim();
      if (!questionId) continue;
      if (
        !shouldStartAgentQuestionNotification(
          questionId,
          delivered,
          agentQuestionNotificationInflightRef.current,
        )
      ) continue;
      const chat = chatForSessionId?.(String(question.sessionId || "").trim());
      const chatId = chat?.id || "";
      const notificationChatId = chatId || `question-${questionId.replace(/[^a-zA-Z0-9_-]+/g, "-").slice(0, 96)}`;
      agentQuestionNotificationInflightRef.current.add(questionId);
      const blocking = question.blocking !== false && isBlockingAgentQuestion(question);
      void playNotificationSoundOnce(`question:${questionId}`, blocking ? "blocking" : "ordinary").then((soundPlayed) => {
        return showAgentQuestionNotification({
          questionId,
          chatId: notificationChatId,
          title: normalizeRuntimeNotificationText(chat?.title, 120) || t("questionCard.label"),
          body: normalizeAgentQuestionNotificationBody(question.question || question.header || questionId),
          silent: soundPlayed,
        });
      }).then(() => {
        if (agentQuestionNotificationStatusRef.current.get(questionId) === "pending") {
          markAgentQuestionNotificationDelivered(questionId, delivered);
        } else {
          delivered.delete(questionId);
          saveAgentQuestionNotificationIds(delivered);
        }
      }).catch(() => {
        delivered.delete(questionId);
        saveAgentQuestionNotificationIds(delivered);
      }).finally(() => {
        agentQuestionNotificationInflightRef.current.delete(questionId);
      });
    }
  }

  return notifyPendingAgentQuestions;
}
