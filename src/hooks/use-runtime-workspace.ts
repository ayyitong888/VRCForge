import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { AgentApproval, AgentQuestion, AgentRuntimeRun, AppBootstrap, refreshUnityReadiness } from "../lib/api";
import { useRuntimeSnapshot } from "../features/runtime/use-runtime-snapshot";
import { isTauriRuntime } from "../lib/app-runtime";
import {
  isBlockingAgentQuestion,
  loadAgentQuestionNotificationIds,
  markAgentQuestionNotificationDelivered,
  normalizeAgentQuestionNotificationBody,
  saveAgentQuestionNotificationIds,
  shouldStartAgentQuestionNotification,
  showAgentQuestionNotification,
} from "../lib/agent-question-notifications";
import { playNotificationSoundOnce } from "../lib/notification-sound-delivery";
import { fetchAgentRuns } from "../lib/api/agent-runtime";
import { createRuntimeAttentionDelivery, latestRuntimeAttentionCandidates, normalizeRuntimeNotificationText, runtimeAttentionCandidates, runtimeAttentionFromRun } from "../lib/runtime-attention";

type UseRuntimeWorkspaceParams = {
  endpoint: string;
  runtimeConnected: boolean;
  sessionId: string;
  activeRuntimeProjectPath: string;
  sending: boolean;
  pendingApprovals: number;
  applyConfirmedHealth: (target: string, health: AppBootstrap["health"]) => void;
  setAgentApprovals: (approvals: AgentApproval[] | null) => void;
  setError: (message: string) => void;
  chatForSessionId?: (sessionId: string) => { id: string; title: string } | undefined;
};

export function useRuntimeWorkspace({
  endpoint,
  runtimeConnected,
  sessionId,
  activeRuntimeProjectPath,
  sending,
  pendingApprovals,
  applyConfirmedHealth,
  setAgentApprovals,
  setError,
  chatForSessionId,
}: UseRuntimeWorkspaceParams) {
  const { t } = useTranslation();
  const [loadingUnityStatus, setLoadingUnityStatus] = useState(false);
  const [unityRefreshError, setUnityRefreshError] = useState("");
  const [runtimeNotice, setRuntimeNotice] = useState("");
  const snapshot = useRuntimeSnapshot({
    endpoint, runtimeConnected, sessionId, activeRuntimeProjectPath, sending, pendingApprovals,
    applyApprovals: setAgentApprovals, notifyPendingAgentQuestions, reportNotice: setRuntimeNotice, reportError: setError,
  });
  const { runtimeRuns } = snapshot;
  useLayoutEffect(() => setUnityRefreshError(""), [runtimeConnected, endpoint, sessionId, activeRuntimeProjectPath]);
  const agentQuestionNotificationIdsRef = useRef<Set<string>>(loadAgentQuestionNotificationIds());
  const agentQuestionNotificationInflightRef = useRef<Set<string>>(new Set());
  const agentQuestionNotificationStatusRef = useRef(new Map<string, string>());
  const chatLookupRef = useRef(chatForSessionId);
  chatLookupRef.current = chatForSessionId;
  const deliverAttention = useRef(createRuntimeAttentionDelivery());
  const [notificationRuns, setNotificationRuns] = useState<AgentRuntimeRun[]>([]);
  // Notification observation belongs to the application, not the selected chat.
  useEffect(() => {
    if (!runtimeConnected || !isTauriRuntime()) return;
    let current = true;
    let busy = false;
    const sinceBySession = new Map<string, number>();
    const watched = new Set<string>();
    const refresh = async () => {
      if (busy) return;
      busy = true;
      try {
        const ledger = await fetchAgentRuns(endpoint, { limit: 200, scope: "notifications" });
        if (!current) return;
        const runs = (ledger.runs || []).filter(run => run.sessionId && run.clientTurnId && run.turnId);
        const started = (run: AgentRuntimeRun) => Date.parse(run.startedAt || run.createdAt || run.updatedAt || "") || 0;
        // Resume each conversation independently; a newer conversation must not
        // suppress another conversation's terminal event on application launch.
        for (const session of new Set(runs.map(run => run.sessionId))) {
          if (session && !sinceBySession.has(session)) {
            sinceBySession.set(session, Math.max(0, ...runs.filter(run => run.sessionId === session).map(started)));
          }
        }
        for (const run of runs) {
          if (started(run) >= (sinceBySession.get(run.sessionId || "") || 0) || ["running", "starting", "cancel_requested"].includes(run.status || "")) {
            watched.add(JSON.stringify([run.sessionId, run.clientTurnId, run.turnId]));
          }
        }
        setNotificationRuns(runs.filter(run => watched.has(JSON.stringify([run.sessionId, run.clientTurnId, run.turnId]))));
      } catch (cause) {
        if (current) setRuntimeNotice(String(cause instanceof Error ? cause.message : cause));
      } finally { busy = false; }
    };
    void refresh();
    const timer = window.setInterval(() => { void refresh(); }, 15000);
    return () => { current = false; window.clearInterval(timer); };
  }, [endpoint, runtimeConnected]);
  const attentionCandidates = useMemo(() => runtimeAttentionCandidates(notificationRuns), [notificationRuns]);
  const runtimeAttention = useMemo(() => runtimeConnected
    ? latestRuntimeAttentionCandidates([...notificationRuns, ...runtimeRuns]).filter(run => run.status === "blocked")
    : [], [notificationRuns, runtimeConnected, runtimeRuns]);

  useEffect(() => {
    let current = true;
    if (!runtimeConnected) return;
    const native = isTauriRuntime();
    for (const run of attentionCandidates) {
      const item = runtimeAttentionFromRun(run);
      if (!item) continue;
      // The question observer owns the clickable notification for this blocked turn.
      if (!native || (item.status === "blocked" && run.notificationQuestionId)) continue;
      const kind = item.status === "blocked" ? "Blocked" : item.status === "completed" ? "Completed" : item.status === "failed" ? "Failed" : "Stopped";
      const statusTitle = t(`workspace.notification${kind}Title`);
      const title = normalizeRuntimeNotificationText(chatLookupRef.current?.(item.sessionId)?.title, 120)
        || normalizeRuntimeNotificationText(run.messageSummary, 120) || statusTitle;
      const preview = normalizeRuntimeNotificationText(run.notificationPreview, 420);
      const body = !preview ? t(`workspace.notification${kind}Body`)
        : kind === "Completed" || title === statusTitle ? preview : `${statusTitle} · ${preview}`;
      void deliverAttention.current(endpoint, item, title, body, () => current).catch((cause) => {
        // Failed native submissions remain retryable and visible.
        if (current) setRuntimeNotice(t("workspace.notificationSendFailed") + String(cause instanceof Error ? cause.message : cause));
      });
    }
    return () => { current = false; };
  }, [endpoint, runtimeConnected, attentionCandidates, t]);

  function notifyPendingAgentQuestions(questions: AgentQuestion[]) {
    if (!isTauriRuntime()) return;
    for (const question of questions) {
      const questionId = String(question.questionId || "").trim();
      if (!questionId) continue;
      agentQuestionNotificationStatusRef.current.set(questionId, question.status || "");
      if (question.status !== "pending") {
        agentQuestionNotificationIdsRef.current.delete(questionId);
      }
    }
    saveAgentQuestionNotificationIds(agentQuestionNotificationIdsRef.current);
    const pending = questions.filter((question) => question.status === "pending" && question.notifyOnCreate === true);
    for (const question of pending) {
      const questionId = String(question.questionId || "").trim();
      if (!questionId) continue;
      if (
        !shouldStartAgentQuestionNotification(
          questionId,
          agentQuestionNotificationIdsRef.current,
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
          markAgentQuestionNotificationDelivered(questionId, agentQuestionNotificationIdsRef.current);
        } else {
          agentQuestionNotificationIdsRef.current.delete(questionId);
          saveAgentQuestionNotificationIds(agentQuestionNotificationIdsRef.current);
        }
      }).catch(() => {
        agentQuestionNotificationIdsRef.current.delete(questionId);
        saveAgentQuestionNotificationIds(agentQuestionNotificationIdsRef.current);
      }).finally(() => {
        agentQuestionNotificationInflightRef.current.delete(questionId);
      });
    }
  }

  async function refreshUnityStatus(target = endpoint) {
    if (!runtimeConnected || loadingUnityStatus) {
      return;
    }
    setLoadingUnityStatus(true);
    try {
      const payload = await refreshUnityReadiness(target);
      applyConfirmedHealth(target, payload.health);
      setUnityRefreshError("");
    } catch (cause) {
      const message = cause instanceof Error ? cause.message : String(cause);
      setUnityRefreshError(message);
    } finally {
      setLoadingUnityStatus(false);
    }
  }

  return {
    ...snapshot,
    runtimeAttention,
    runtimeNotice,
    setRuntimeNotice,
    notifyPendingAgentQuestions,
    loadingUnityStatus,
    unityRefreshError,
    refreshUnityStatus,
  };
}
