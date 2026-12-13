import { invoke, isTauri } from "@tauri-apps/api/core";
import { useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { InlineAlert } from "../components/ui/inline-alert";
import { fetchAgentRuns } from "../lib/api/agent-runtime";
import type { AgentRuntimeRun } from "../lib/api/types";
import type { ChatThread } from "../lib/chat-types";
import { normalizeProjectPathKey } from "../lib/project-path";
import { isActiveRuntimeRunStatus } from "../lib/runtime-run-status";
import { runtimeParentOwner } from "../lib/runtime-turn-lineage";
import { newestRunsByClientTurn } from "./use-runtime-turn-activity";

type Params = {
  endpoint: string;
  ready: boolean;
  catalog: ChatThread[];
  loadChat: (id: string) => Promise<ChatThread | undefined>;
  runs: AgentRuntimeRun[];
};

type Result = "checking" | "live" | "restored" | "partial";
type Target = { run: AgentRuntimeRun; result: Result };

export function useRendererRecovery(params: Params) {
  const { t } = useTranslation();
  const { endpoint, ready, runs } = params;
  const latest = useRef(params);
  latest.current = params;
  const marker = useRef<Promise<boolean> | undefined>(undefined);
  const [crashed, setCrashed] = useState(false);
  const [dismissed, setDismissed] = useState(false);
  const [targets, setTargets] = useState<Target[]>();
  const [gap, setGap] = useState(false);

  useEffect(() => {
    if (!isTauri()) return;
    // StrictMode may replay the effect. The native crash flag is consumed once.
    marker.current ??= invoke<boolean>("take_renderer_recovery").catch(() => false);
    void marker.current.then(value => setCrashed(value === true));
  }, []);

  useEffect(() => {
    if (!crashed || !ready || targets) return;
    let cancelled = false;
    async function recover() {
      // The workspace snapshot is scoped to the selected chat after reload.
      // Match the notification observer's bounded overview window. Its smaller
      // notification payload omits the parent turn needed for continuations.
      const ledger = await fetchAgentRuns(endpoint, { limit: 200 });
      if (cancelled) return;
      if (!ledger.ok) throw new Error();
      const pending: Target[] = [];
      let incomplete = false;
      const byChat = new Map<string, AgentRuntimeRun[]>();
      for (const run of ledger.runs) {
        if (!run.sessionId || !run.clientTurnId || !run.turnId) continue;
        const candidates = latest.current.catalog.filter(chat => chat.sessionId === run.sessionId
          && normalizeProjectPathKey(chat.projectPath) === normalizeProjectPathKey(run.projectRoot));
        if (!candidates.length) continue;
        if (candidates.length !== 1) {
          incomplete = true;
          continue;
        }
        const entry = candidates[0];
        // Blocked continuations have updatedAt but no completedAt. Avoid
        // opening historical owners already saved and seen after that run.
        const activityAt = Date.parse(run.completedAt || run.updatedAt || run.createdAt || "");
        if (!isActiveRuntimeRunStatus(run.status) && activityAt < Date.parse(entry.updatedAt || "")
          && activityAt < Date.parse(entry.lastViewedAt || "")
          && !entry.items.some(item => item.type === "agent" && item.response.timelineTruncated)) continue;
        const id = entry.id;
        byChat.set(id, [...(byChat.get(id) || []), run]);
      }
      for (const [id, recent] of byChat) {
        const chat = await latest.current.loadChat(id).catch(() => undefined);
        if (cancelled) return;
        if (!chat || chat.sessionId !== recent[0].sessionId
          || normalizeProjectPathKey(chat.projectPath) !== normalizeProjectPathKey(recent[0].projectRoot)) {
          incomplete = true;
          continue;
        }
        for (const run of newestRunsByClientTurn(recent).values()) {
          const receipt = chat.items.find(item => item.type === "agent" && item.response.clientTurnId === run.clientTurnId);
          if (receipt?.type === "agent") {
            if (receipt.response.timelineTruncated && (receipt.response.turnId || receipt.response.turn_id) === run.turnId) {
              pending.push({ run, result: "checking" });
            }
            continue;
          }
          const input = chat.items.some(item => item.type === "user" && item.clientTurnId === run.clientTurnId);
          if (input || runtimeParentOwner([chat], run)) pending.push({ run, result: "checking" });
          else if (isActiveRuntimeRunStatus(run.status)) incomplete = true;
        }
      }
      setGap(incomplete);
      setTargets(pending);
    }
    void recover().catch(() => {
      if (!cancelled) { setGap(true); setTargets([]); }
    });
    return () => { cancelled = true; };
  }, [crashed, endpoint, ready, targets]);

  const observedRuns = useMemo(() => !targets?.length ? runs : [
    ...runs, ...targets.filter(target => target.result !== "restored").map(target => target.run),
  ], [runs, targets]);
  function report(run: AgentRuntimeRun, result: Result) {
    setTargets(previous => {
      const target = previous?.find(item => item.run.sessionId === run.sessionId
        && item.run.clientTurnId === run.clientTurnId && item.run.turnId === run.turnId);
      if (!target || target.result === result || target.result === "restored") return previous;
      return previous?.map(item => item === target ? { ...item, result } : item);
    });
  }
  const status = gap || targets?.some(item => item.result === "partial") ? "partial"
    : !targets || targets.some(item => item.result === "checking") ? "checking"
    : !targets.length ? "unknown" : targets.some(item => item.result === "live") ? "live" : "restored";
  const notice = crashed && !dismissed && (
    <InlineAlert tone="warning" action={<button type="button" onClick={() => setDismissed(true)}>{t("notifications.dismiss")}</button>}>
      {t("rendererRecovery.crash")} {t(`rendererRecovery.${status}`)}
    </InlineAlert>
  );
  const watching = targets?.filter(item => item.result !== "restored");
  const recovery = watching?.length ? {
    report,
    includes: (run: AgentRuntimeRun) => watching.some(item => item.run.sessionId === run.sessionId
      && item.run.clientTurnId === run.clientTurnId && item.run.turnId === run.turnId),
  } : undefined;
  return { notice, runs: observedRuns, recovery };
}
