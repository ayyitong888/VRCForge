import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { isTauriRuntime } from "../../lib/app-runtime";
import type { AgentRuntimeRun } from "../../lib/api";
import { fetchAgentRuns } from "../../lib/api/agent-runtime";
import { createRuntimeAttentionDelivery, latestRuntimeAttentionCandidates, normalizeRuntimeNotificationText, runtimeAttentionCandidates, runtimeAttentionFromRun } from "../../lib/runtime-attention";

type ChatLookup = (sessionId: string) => { id: string; title: string } | undefined;
type TurnIdentity = Pick<AgentRuntimeRun, "sessionId" | "clientTurnId" | "turnId">;
type Wake = (turn?: TurnIdentity) => void;
const turnKey = (turn: TurnIdentity) => JSON.stringify([turn.sessionId, turn.clientTurnId, turn.turnId]);
const emptyRuns: AgentRuntimeRun[] = [];

export function useRuntimeNotifications(
  endpoint: string, runtimeConnected: boolean, runtimeRuns: AgentRuntimeRun[],
  chatForSessionId: ChatLookup | undefined, setRuntimeNotice: (message: string) => void,
) {
  const { t } = useTranslation();
  const chatLookupRef = useRef(chatForSessionId);
  chatLookupRef.current = chatForSessionId;
  const deliverAttention = useRef(createRuntimeAttentionDelivery());
  const wake = useRef<Wake | null>(null);
  const [ledger, setLedger] = useState<{ owner: Wake; runs: AgentRuntimeRun[] }>();
  const notificationRuns = ledger?.runs ?? emptyRuns;
  // Notification observation belongs to the application, not the selected chat.
  useLayoutEffect(() => {
    if (!runtimeConnected || !isTauriRuntime()) return;
    let current = true;
    let busy = false;
    let queued = false;
    let initial = true;
    let timer: number | undefined;
    const sinceBySession = new Map<string, number>();
    const watched = new Set<string>();
    const refresh = async () => {
      window.clearTimeout(timer);
      timer = undefined;
      if (busy) {
        queued = true;
        return;
      }
      busy = true;
      try {
        const result = await fetchAgentRuns(endpoint, { limit: 200, scope: "notifications" });
        if (!current) return;
        const runs = (result.runs || []).filter(run => run.sessionId && run.clientTurnId && run.turnId);
        const started = (run: AgentRuntimeRun) => Date.parse(run.startedAt || run.createdAt || run.updatedAt || "") || 0;
        // Only startup history is bounded. A newly seen chat can already have
        // completed one turn and started another between observations.
        if (initial) {
          for (const run of runs) {
            const session = run.sessionId!;
            sinceBySession.set(session, Math.max(sinceBySession.get(session) ?? 0, started(run)));
          }
          initial = false;
        }
        for (const run of runs) {
          if (started(run) >= (sinceBySession.get(run.sessionId!) ?? 0) || ["running", "starting", "cancel_requested"].includes(run.status || "")) {
            watched.add(turnKey(run));
          }
        }
        setLedger({ owner: schedule, runs: runs.filter(run => watched.has(turnKey(run))) });
      } catch (cause) {
        if (current) setRuntimeNotice(String(cause instanceof Error ? cause.message : cause));
      } finally {
        busy = false;
        if (queued && current) {
          queued = false;
          void refresh();
        }
      }
    };
    // Turn and runs events describe the same durable update. Coalesce the burst
    // without letting an already-running read swallow a later terminal event.
    const schedule: Wake = turn => {
      if (turn?.sessionId && turn.clientTurnId && turn.turnId) watched.add(turnKey(turn));
      if (busy) queued = true;
      else if (timer === undefined) timer = window.setTimeout(refresh, 75);
    };
    wake.current = schedule;
    void refresh();
    const poll = window.setInterval(refresh, 15000);
    return () => {
      current = false;
      wake.current = null;
      window.clearTimeout(timer);
      window.clearInterval(poll);
    };
  }, [endpoint, runtimeConnected]);
  const attentionCandidates = useMemo(() => runtimeAttentionCandidates(notificationRuns), [notificationRuns]);
  const runtimeAttention = useMemo(() => runtimeConnected
    ? latestRuntimeAttentionCandidates([...notificationRuns, ...runtimeRuns]).filter(run => run.status === "blocked")
    : [], [notificationRuns, runtimeConnected, runtimeRuns]);
  const blocked = useRef(new Set<string>());
  useLayoutEffect(() => { blocked.current = new Set(runtimeAttention.map(turnKey)); }, [runtimeAttention]);

  useEffect(() => {
    if (!runtimeConnected || !ledger) return;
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
      // A fresh poll or a chat switch must not cancel audio in flight for a
      // completed turn. A blocker, in contrast, must still need attention.
      const current = () => ledger.owner === wake.current && (item.status !== "blocked" || blocked.current.has(turnKey(item)));
      void deliverAttention.current(endpoint, item, title, body, current).catch((cause) => {
        // Failed native submissions remain retryable and visible.
        if (current()) setRuntimeNotice(t("workspace.notificationSendFailed") + String(cause instanceof Error ? cause.message : cause));
      });
    }
  }, [endpoint, runtimeConnected, ledger, attentionCandidates, t]);

  return { runtimeAttention, refreshRuntimeNotifications: (turn?: TurnIdentity) => wake.current?.(turn) };
}
