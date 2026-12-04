import { ChevronDown, ChevronRight, ListChecks, X } from "lucide-react";
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";

import { fetchAgentRunDetail, type AgentRuntimeRun } from "../../lib/api";
import { buildPathToSkillOperationSummary, type PathToSkillOperationSummary } from "../../lib/path-to-skill-context";
import { isActiveRuntimeRunStatus } from "../../lib/runtime-run-status";
import { RuntimeRunRow } from "./runtime-sidebar-ui";

export function RuntimeActivityPanel({
  runs,
  error,
  onSaveOperationAsSkill = () => undefined,
  endpoint,
}: {
  runs: AgentRuntimeRun[];
  error?: string;
  onSaveOperationAsSkill?: (summary: PathToSkillOperationSummary) => void;
  endpoint?: string;
}) {
  const { t } = useTranslation();
  const hasActiveRun = runs.some((run) => isActiveRuntimeRunStatus(run.status));
  const [open, setOpen] = useState(hasActiveRun);
  const [selectedRun, setSelectedRun] = useState<AgentRuntimeRun | null>(null);
  const [selectedIdentity, setSelectedIdentity] = useState<{ sessionId: string; clientTurnId: string; turnId?: string; runId?: string } | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<string>();
  const hasActivity = runs.length > 0 || Boolean(error);

  useEffect(() => {
    if (hasActiveRun || error) {
      setOpen(true);
    }
  }, [error, hasActiveRun]);

  useEffect(() => {
    setSelectedIdentity(null);
    setSelectedRun(null);
  }, [endpoint]);

  useEffect(() => {
    if (!selectedIdentity || !endpoint) return;
    const controller = new AbortController();
    setDetailError(undefined);
    setDetailLoading(true);
    void fetchAgentRunDetail(endpoint, selectedIdentity, controller.signal)
      .then((result) => { if (!controller.signal.aborted) setSelectedRun(result.run); })
      .catch((cause) => { if (!controller.signal.aborted) setDetailError(cause instanceof Error ? cause.message : String(cause)); })
      .finally(() => { if (!controller.signal.aborted) setDetailLoading(false); });
    return () => controller.abort();
  }, [endpoint, selectedIdentity]);

  function openDetails(run: AgentRuntimeRun) {
    setDetailError(undefined);
    setSelectedRun(run);
    setSelectedIdentity(run.sessionId && run.clientTurnId ? {
      sessionId: run.sessionId, clientTurnId: run.clientTurnId, turnId: run.turnId, runId: run.id,
    } : null);
  }

  if (!hasActivity) {
    return null;
  }

  return (
    <section
      className="mb-3 overflow-hidden rounded-xl border border-border bg-card shadow-panel"
      data-vrcforge-runtime-activity-panel
    >
      <button
        type="button"
        className="flex w-full min-w-0 items-center gap-2 px-3 py-2 text-left"
        onClick={() => setOpen((value) => {
          const next = !value;
          if (!next) { setSelectedIdentity(null); setSelectedRun(null); }
          return next;
        })}
      >
        {open ? <ChevronDown className="h-3.5 w-3.5 text-muted-foreground" /> : <ChevronRight className="h-3.5 w-3.5 text-muted-foreground" />}
        <ListChecks className="h-3.5 w-3.5 text-primary" />
        <span className="min-w-0 flex-1 truncate text-xs font-medium">{t("workspace.runLedger")}</span>
        <span className="text-xs text-muted-foreground">{runs.length}</span>
      </button>
      {open ? (
        <div className="space-y-3 border-t border-border px-3 py-3">
          {error ? <div className="text-xs text-destructive">{error}</div> : null}
          {runs.length ? (
            <div className="space-y-0.5" data-vrcforge-current-run-ledger>
              {runs.slice(0, 8).map((run, index) => (
                <RuntimeRunRow
                  key={run.id || `${run.targetTool || run.writeTool || "run"}-${index}`}
                  run={run}
                  onSaveAsSkill={onSaveOperationAsSkill}
                  onOpenDetails={(item) => void openDetails(item)}
                />
              ))}
            </div>
          ) : null}
          {selectedRun ? (
            <section className="rounded-md border border-border bg-background p-3 text-xs" data-vrcforge-runtime-run-detail>
              <div className="mb-2 flex items-center gap-2">
                <span className="min-w-0 flex-1 truncate font-medium">{selectedRun.messageSummary || selectedRun.event || t("workspace.runLedgerItem")}</span>
                <button type="button" className="flex h-6 w-6 items-center justify-center rounded border border-border" aria-label={t("common.close")} data-vrcforge-runtime-run-detail-close onClick={() => { setSelectedIdentity(null); setSelectedRun(null); }}>
                  <X className="h-3.5 w-3.5" />
                </button>
              </div>
              {detailLoading ? <div className="text-muted-foreground">{t("common.loading")}</div> : null}
              {detailError ? <div className="text-destructive">{detailError}</div> : null}
              <div className="space-y-1 text-muted-foreground">
                <div>{selectedRun.status || selectedRun.lastEvent || "unknown"}</div>
                {selectedRun.planSummary ? <div>{selectedRun.planSummary}</div> : null}
                {selectedRun.steps?.length ? <div>{t("workspace.runSteps", { count: selectedRun.steps.length })}</div> : null}
              </div>
              {buildPathToSkillOperationSummary(selectedRun) ? (
                <button
                  type="button"
                  className="mt-2 rounded border border-border px-2 py-1 text-xs hover:border-primary/40 hover:text-primary"
                  data-vrcforge-save-detail-as-skill
                  onClick={() => {
                    const summary = buildPathToSkillOperationSummary(selectedRun);
                    if (summary) onSaveOperationAsSkill(summary);
                  }}
                >
                  {t("workspace.saveOperationAsSkill")}
                </button>
              ) : null}
              <pre className="mt-2 max-h-64 overflow-auto whitespace-pre-wrap break-words rounded bg-muted/40 p-2 text-2xs text-foreground">{JSON.stringify(selectedRun, null, 2)}</pre>
            </section>
          ) : null}
        </div>
      ) : null}
    </section>
  );
}
