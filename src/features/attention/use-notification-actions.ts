import { useLayoutEffect, useRef } from "react";
import { listen } from "@tauri-apps/api/event";
import { useTranslation } from "react-i18next";
import { fetchAgentApprovals, fetchAgentQuestions, type AgentApproval, type AgentQuestion } from "../../lib/api";
import type { ChatThread } from "../../lib/chat-types";
import { isTauriRuntime } from "../../lib/app-runtime";
import { parseApprovalNotificationAction } from "../../lib/approval-notifications";
import { AGENT_QUESTION_NOTIFICATION_ACTION_EVENT, parseAgentQuestionNotificationAction } from "../../lib/agent-question-notifications";
import { questionContinuationOwner } from "../../lib/runtime-scope";

type NotificationTargets = {
  sidebarChats: readonly ChatThread[];
  activityOwners: ChatThread[];
  agentQuestions: readonly AgentQuestion[];
  loadQuestionOwner(question: AgentQuestion): Promise<ChatThread | undefined>;
  upsertAgentQuestion(question: AgentQuestion, reveal: boolean): void;
  openQuestionReview(owner: ChatThread, questionId: string): void;
  showChat(): void;
  applyApprovals(approvals: AgentApproval[]): void;
  openPendingApprovalOwner(approval: AgentApproval): boolean;
  setError(message: string): void;
  actionErrorMessage(key: string, cause: unknown): string;
};

export function useNotificationActions(endpoint: string, targets: NotificationTargets) {
  const { t } = useTranslation();
  const latest = useRef(targets);
  useLayoutEffect(() => { latest.current = targets; });

  useLayoutEffect(() => {
    if (!isTauriRuntime()) return;
    let active = true;
    const cleanups: Array<() => void> = [];
    function report(key: string, cause: unknown) {
      if (active) latest.current.setError(latest.current.actionErrorMessage(key, cause));
    }
    function subscribe(name: string, errorKey: string, receive: (payload: unknown) => void) {
      void listen<unknown>(name, ({ payload }) => {
        if (active) receive(payload);
      }).then(unlisten => {
        if (active) cleanups.push(unlisten);
        else unlisten();
      }).catch(cause => report(errorKey, cause));
    }

    subscribe(AGENT_QUESTION_NOTIFICATION_ACTION_EVENT, "appActionError.questionNotificationLink", payload => {
      const action = parseAgentQuestionNotificationAction(payload);
      if (!action) return;
      void (async () => {
        let chat = latest.current.sidebarChats.find(item => item.id === action.chatId);
        let question = latest.current.agentQuestions.find(item => item.questionId === action.questionId);
        if (!question || !chat) {
          const result = await fetchAgentQuestions(endpoint, {
            sessionId: chat?.sessionId,
            projectRoot: chat?.projectPath || undefined,
            includeAnswered: true,
            limit: 1000,
          });
          if (!active) return;
          question = result.questions.find(item => item.questionId === action.questionId);
          chat = latest.current.sidebarChats.find(item => item.id === action.chatId)
            ?? latest.current.sidebarChats.find(item => item.sessionId === question?.sessionId);
        }
        if (!question) return;
        latest.current.upsertAgentQuestion(question, true);
        const questionSessionId = String(question.sessionId || "").trim();
        const chatSessionId = String(chat?.sessionId || "").trim();
        if (!questionSessionId || !chat || !chatSessionId || questionSessionId !== chatSessionId) {
          if (!chat) latest.current.showChat();
          return;
        }
        if (question.status === "pending") {
          const { activityOwners, loadQuestionOwner } = latest.current;
          const owner = questionContinuationOwner(activityOwners, question) ?? await loadQuestionOwner(question);
          if (active && owner && !owner.archived) latest.current.openQuestionReview(owner, question.questionId);
        }
      })().catch(cause => report("appActionError.openQuestion", cause));
    });

    subscribe("vrcforge-approval-notification-action", "appActionError.approvalNotificationLink", payload => {
      const action = parseApprovalNotificationAction(payload);
      if (!action) return;
      // A toast is a link. Re-read authority before opening a pending card.
      void fetchAgentApprovals(endpoint).then(result => {
        if (!active) return;
        latest.current.applyApprovals(result.approvals);
        const approval = result.approvals.find(item =>
          item.id === action.approvalId && String(item.status || "").trim().toLowerCase() === "pending");
        if (!approval) latest.current.setError(t("approval.notificationExpired"));
        else if (!latest.current.openPendingApprovalOwner(approval)) latest.current.setError(t("approval.notificationFailed"));
      }).catch(cause => report("approval.notificationFailed", cause));
    });
    return () => {
      active = false;
      cleanups.forEach(unlisten => unlisten());
    };
  }, [endpoint, t]);
}
