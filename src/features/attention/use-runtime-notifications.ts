import { useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { isTauriRuntime } from "../../lib/app-runtime";
import type { AgentRuntimeRun } from "../../lib/api";
import { fetchAgentRuns } from "../../lib/api/agent-runtime";
import { createRuntimeAttentionDelivery, latestRuntimeAttentionCandidates, normalizeRuntimeNotificationText, runtimeAttentionCandidates, runtimeAttentionFromRun } from "../../lib/runtime-attention";

type ChatLookup = (sessionId: string) => { id: string; title: string } | undefined;

export function useRuntimeNotifications(
  endpoint: string, runtimeConnected: boolean, runtimeRuns: AgentRuntimeRun[],
  chatForSessionId: ChatLookup | undefined, setRuntimeNotice: (message: string) => void,
) {
  const { t } = useTranslation();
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
      const saveWarning = item.status === "completed" && run.completionReason === "accepted_with_save_warning";
      const body = saveWarning ? t("workspace.notificationCompletedSaveWarningBody")
        : !preview ? t(`workspace.notification${kind}Body`)
        : kind === "Completed" || title === statusTitle ? preview : `${statusTitle} · ${preview}`;
      void deliverAttention.current(endpoint, item, title, body, () => current).catch((cause) => {
        // Failed native submissions remain retryable and visible.
        if (current) setRuntimeNotice(t("workspace.notificationSendFailed") + String(cause instanceof Error ? cause.message : cause));
      });
    }
    return () => { current = false; };
  }, [endpoint, runtimeConnected, attentionCandidates, t]);

  return runtimeAttention;
}
