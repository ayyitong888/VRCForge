import { Card } from "../ui/card";
import { AlertTriangle, ChevronRight, Copy, Download, Loader2, RefreshCw, Settings, Shield, Wrench } from "lucide-react";
import { useMemo, useRef, useState } from "react";
import { ActionDialog } from "../ui/action-dialog";
import { useTranslation } from "react-i18next";
import type { ChatRecoveryMarker, DoctorCheck, DoctorFixMode, DoctorFixResult, DoctorReport, DoctorSkillTriageRow } from "../../lib/api";
import { cn } from "../../lib/utils";
import { Badge } from "../ui/badge";
import { Button } from "../ui/button";
import { DataLine } from "../ui/data-line";
import { EmptyState } from "../ui/empty-state";
import { InlineAlert } from "../ui/inline-alert";
import { OutputBlock } from "../ui/output-block";

const doctorPriority: Record<string, number> = { error: 0, warning: 1, unknown: 2 };

export function DoctorWorkspace({
  report,
  loading,
  message,
  messageTone,
  fixingCheckId,
  lastFixResult,
  chatRecoveries,
  chatPersistenceBlocked,
  resolvingChatStorageConflict,
  exportingSupportBundle,
  developerOptionsEnabled = false,
  onRefresh,
  onFix,
  onResolveChatConflict,
  onOpenSettings,
  onExportSupportBundle,
  onCopy,
  formatPayload,
}: {
  report: DoctorReport | null;
  loading: boolean;
  message: string;
  messageTone: "ok" | "warn" | "danger";
  fixingCheckId: string;
  lastFixResult: DoctorFixResult | null;
  chatRecoveries: ChatRecoveryMarker[];
  chatPersistenceBlocked: boolean;
  resolvingChatStorageConflict: boolean;
  exportingSupportBundle: boolean;
  developerOptionsEnabled?: boolean;
  onRefresh: () => void;
  onFix: (checkId: string, mode: DoctorFixMode) => void;
  onResolveChatConflict: () => void;
  onOpenSettings: () => void;
  onExportSupportBundle: () => void;
  onCopy: () => void;
  formatPayload: (value: unknown) => string;
}) {
  const { t } = useTranslation();
  const summary = report?.summary;
  const checks = report?.checks ?? [];
  const suggestedFixes = checks
    .filter((check) => check.status !== "ok" && (check.fixCommand || check.howToFix))
    .sort((left, right) => (doctorPriority[left.status] ?? 2) - (doctorPriority[right.status] ?? 2))
    .slice(0, 8);
  const checkDetails = useRef(new Map<string, HTMLDetailsElement>());
  function revealCheck(id: string) {
    const detail = checkDetails.current.get(id);
    if (detail) {
      detail.open = true;
      detail.querySelector("summary")?.focus();
    }
  }
  const groupedChecks = useMemo(() => groupDoctorChecks(checks, report?.sections), [checks, report?.sections]);
  return (
    <div className="min-h-0 flex-1 overflow-auto px-6 py-8">
      <div className="mx-auto max-w-6xl space-y-6">
        <Card as="section" className="p-5">
          <div className="flex min-w-0 items-center gap-3">
            <Shield className="h-4 w-4 shrink-0 text-primary" />
            <div className="min-w-0 flex-1">
              <h1 className="truncate text-lg font-semibold">{t("doctor.title")}</h1>
              <div className="mt-1 flex min-w-0 flex-wrap items-center gap-2 text-xs text-muted-foreground">
                <span className="truncate">{report?.version || "runtime"}</span>
                {report?.scope ? <span className="truncate">{report.scope}</span> : null}
                {report?.selectedUnityEnvironment?.label ? <span className="truncate">{report.selectedUnityEnvironment.label}</span> : null}
              </div>
            </div>
            {report ? (
              <Badge tone={report.ok ? "ok" : "warn"} className="shrink-0">
                {report.ok ? t("doctor.ready") : t("doctor.needsAttention")}
              </Badge>
            ) : null}
          </div>
          {summary ? (
            <ul className="mt-4 flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground">
              <li className={summary.errorCount ? "font-semibold text-destructive" : undefined}>{t("doctor.error")} <span className="tabular-nums">{summary.errorCount}</span></li>
              <li>{t("doctor.warning")} <span className="tabular-nums">{summary.warningCount}</span></li>
              <li>{t("doctor.unknown")} <span className="tabular-nums">{summary.unknownCount}</span></li>
              <li>{t("doctor.ok")} <span className="tabular-nums">{summary.okCount}</span></li>
            </ul>
          ) : null}
          <div className="mt-5 space-y-3">
            {message ? (
              <InlineAlert tone={messageTone === "danger" ? "error" : messageTone === "warn" ? "warning" : "info"} className="whitespace-pre-wrap [overflow-wrap:anywhere]">
                {message}
              </InlineAlert>
            ) : null}
            <div className="flex flex-wrap justify-end gap-2">
              <Button type="button" variant="outline" onClick={onOpenSettings}>
                <Settings className="h-4 w-4" />
                {t("doctor.settings")}
              </Button>
              <Button type="button" variant="outline" onClick={onExportSupportBundle} disabled={exportingSupportBundle}>
                {exportingSupportBundle ? <Loader2 className="h-4 w-4 animate-spin" /> : <Download className="h-4 w-4" />}
                {t("doctor.supportBundle")}
              </Button>
              <Button type="button" variant="outline" onClick={onCopy} disabled={!report}>
                <Copy className="h-4 w-4" />
                {t("connector.copy")}
              </Button>
              <Button type="button" variant="outline" onClick={onRefresh} disabled={loading}>
                {loading ? <Loader2 className="h-4 w-4 animate-spin" /> : <RefreshCw className="h-4 w-4" />}
                {t("doctor.retry")}
              </Button>
            </div>
          </div>
        </Card>

        {suggestedFixes.length > 0 ? (
          <Card as="section" className="p-5">
            <div className="mb-4 flex min-w-0 items-center gap-2">
              <AlertTriangle className="h-4 w-4 shrink-0 text-warning" />
              <h2 className="truncate text-sm font-semibold">{t("doctor.suggestedFixes")}</h2>
              <Badge tone="warn" className="ml-auto shrink-0">
                {suggestedFixes.length}
              </Badge>
            </div>
            <ul className="divide-y divide-border">
              {suggestedFixes.map((check) => (
                <li key={check.id} className="grid gap-1 py-2.5 first:pt-0 last:pb-0">
                  <div className="flex min-w-0 items-center gap-2">
                    <button
                      type="button"
                      onClick={() => revealCheck(check.id)}
                      className="flex min-w-0 flex-1 items-center gap-1.5 rounded-sm text-left text-sm font-medium text-primary hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                    >
                      {check.title}
                      <ChevronRight aria-hidden="true" className="h-3.5 w-3.5 shrink-0" />
                    </button>
                    <Badge tone={doctorTone(check.status)} className="h-6 shrink-0">
                      {doctorStatusLabel(check.status, t)}
                    </Badge>
                  </div>
                  <div className="break-words text-xs text-muted-foreground">{check.howToFix || check.fixCommand}</div>
                </li>
              ))}
            </ul>
          </Card>
        ) : null}

        {lastFixResult ? (
          <Card as="section" className="p-5">
            <div className="mb-3 flex min-w-0 items-center gap-2">
              <Wrench className="h-4 w-4 shrink-0 text-primary" />
              <h2 className="min-w-0 flex-1 truncate text-sm font-semibold">{t("doctor.lastRepair")}</h2>
              <Badge tone={doctorFixTone(lastFixResult.status)}>
                {t(`doctor.fixStatus.${lastFixResult.status}`, { defaultValue: lastFixResult.status })}
              </Badge>
            </div>
            {developerOptionsEnabled ? <OutputBlock label={t("doctor.phaseLog")} value={formatPayload(lastFixResult.phases)} /> : null}
          </Card>
        ) : null}

        {chatPersistenceBlocked || chatRecoveries.length > 0 ? (
          <Card as="section" className="border-warning/40 p-5">
            <div className="mb-3 flex min-w-0 items-center gap-2">
              <AlertTriangle className="h-4 w-4 shrink-0 text-warning" />
              <h2 className="min-w-0 flex-1 truncate text-sm font-semibold">{t("doctor.sessionRecoveryTitle")}</h2>
              <Badge tone="warn">{chatRecoveries.length}</Badge>
            </div>
            <div className="grid gap-3">
              {chatRecoveries.map((recovery) => {
                const isConcurrentConflict = recovery.storeId === "chat.concurrent-conflict";
                const isRecovered = recovery.status === "recovered";
                return (
                <div key={recovery.storeId} className="grid gap-2 rounded-md border border-border/70 bg-background/70 p-3">
                  {developerOptionsEnabled ? <DataLine label={t("doctor.sessionRecoverySource")} value={recovery.storeId} /> : null}
                  <DataLine label={t("doctor.sessionRecoveryReason")} value={recovery.reason || recovery.status} />
                  <DataLine
                    label={isConcurrentConflict
                      ? t("doctor.sessionRecoveryConflictCount")
                      : isRecovered
                        ? t("doctor.sessionRecoveryQuarantinedCount")
                        : t("doctor.sessionRecoveryInvalidCount")}
                    value={String(isRecovered ? recovery.quarantinedCount ?? recovery.invalidCount ?? 0 : recovery.invalidCount ?? 0)}
                  />
                  <DataLine
                    label={t("doctor.sessionRecoveryApproval")}
                    value={doctorRecoveryDisposition(recovery, isConcurrentConflict, t)}
                  />
                  {isConcurrentConflict ? (
                    <div className="flex justify-end">
                      <Button type="button" onClick={onResolveChatConflict} disabled={resolvingChatStorageConflict}>
                        {resolvingChatStorageConflict ? <Loader2 className="h-4 w-4 animate-spin" /> : <Shield className="h-4 w-4" />}
                        {t("doctor.sessionRecoveryPreserveBoth")}
                      </Button>
                    </div>
                  ) : null}
                </div>
                );
              })}
            </div>
          </Card>
        ) : null}

        <div className="grid gap-6">
          {checks.length === 0 ? loading
            ? <InlineAlert tone="info">{t("doctor.running")}</InlineAlert>
            : <EmptyState icon={Wrench}>{t("doctor.noResults")}</EmptyState>
            : null}
          {groupedChecks.map((group) => (
            <section key={group.id || group.name} className="grid gap-3">
              <div className="flex min-w-0 items-center gap-2 px-1">
                <h2 className="min-w-0 flex-1 truncate text-sm font-semibold">{group.id ? t(`doctor.sections.${group.id}`, { defaultValue: group.name }) : group.name}</h2>
                <Badge tone={group.summary.errorCount > 0 ? "danger" : group.summary.warningCount > 0 ? "warn" : "muted"} className="shrink-0">
                  {group.items.length}
                </Badge>
              </div>
              {group.items.map((check) => (
                <DoctorCheckRow
                  key={check.id}
                  check={check}
                  detailRef={(element) => {
                    if (element) checkDetails.current.set(check.id, element);
                    else checkDetails.current.delete(check.id);
                  }}
                  fixingCheckId={fixingCheckId}
                  developerOptionsEnabled={developerOptionsEnabled}
                  onFix={onFix}
                  formatPayload={formatPayload}
                />
              ))}
            </section>
          ))}
        </div>
      </div>
    </div>
  );
}

function groupDoctorChecks(
  checks: DoctorCheck[],
  sections?: DoctorReport["sections"],
): Array<{ id?: string; name: string; summary: { okCount: number; warningCount: number; errorCount: number; unknownCount: number }; items: DoctorCheck[] }> {
  const byId = new Map(checks.map((check) => [check.id, check]));
  if (sections?.length) {
    return sections
      .map((section) => ({
        id: section.id,
        name: section.name,
        summary: section.summary,
        items: section.checkIds.map((id) => byId.get(id)).filter((item): item is DoctorCheck => Boolean(item)),
      }))
      .filter((section) => section.items.length > 0);
  }
  const grouped = new Map<string, DoctorCheck[]>();
  for (const check of checks) {
    const section = check.section || "Doctor";
    grouped.set(section, [...(grouped.get(section) || []), check]);
  }
  return [...grouped.entries()].map(([name, items]) => ({
    name,
    summary: {
      okCount: items.filter((check) => check.status === "ok").length,
      warningCount: items.filter((check) => check.status === "warning").length,
      errorCount: items.filter((check) => check.status === "error").length,
      unknownCount: items.filter((check) => check.status === "unknown").length,
    },
    items,
  }));
}

function DoctorCheckRow({
  check,
  detailRef,
  fixingCheckId,
  developerOptionsEnabled = false,
  onFix,
  formatPayload,
}: {
  check: DoctorCheck;
  detailRef: (element: HTMLDetailsElement | null) => void;
  fixingCheckId: string;
  developerOptionsEnabled?: boolean;
  onFix: (checkId: string, mode: DoctorFixMode) => void;
  formatPayload: (value: unknown) => string;
}) {
  const { t } = useTranslation();
  const openByDefault = check.status === "error" || check.status === "warning";
  const tone = doctorTone(check.status);
  const fixing = fixingCheckId === check.id;
  const fixingAny = Boolean(fixingCheckId);
  const canFix = check.status !== "ok" && Boolean(check.fixable);
  const canForce = canFix && (check.fixModes || []).includes("force");
  const [confirmForce, setConfirmForce] = useState(false);
  const skillRows = check.id === "skills.registry" ? doctorSkillRows(check.detail) : [];
  return (
    <details ref={detailRef} open={openByDefault} className="group overflow-hidden rounded-md border border-border/70 bg-background/70">
      <summary className="flex w-full min-w-0 cursor-pointer list-none items-center gap-3 px-4 py-3 text-left transition-colors hover:bg-muted/50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring">
        <ChevronRight aria-hidden="true" className="h-4 w-4 shrink-0 text-muted-foreground group-open:rotate-90" />
        <span className="min-w-0 flex-1 truncate text-sm font-medium">{check.title}</span>
        <Badge tone={tone} className="shrink-0">
          {doctorStatusLabel(check.status, t)}
        </Badge>
      </summary>
      <div className="grid gap-3 border-t border-border px-4 py-4">
        <DataLine label={t("doctor.whatFailed")} value={check.whatFailed || (check.status === "ok" ? "-" : check.message)} />
        <DataLine label={t("doctor.why")} value={check.whyItMatters || "-"} />
        <DataLine label={t("doctor.howToFix")} value={check.howToFix || "-"} />
        {developerOptionsEnabled && check.fixCommand ? <DataLine label={t("doctor.fix")} value={check.fixCommand} /> : null}
        {canFix ? (
          <div className="flex flex-wrap justify-end gap-2">
            <Button type="button" variant="outline" size="sm" onClick={() => onFix(check.id, "safe")} disabled={fixingAny}>
              {fixing ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Wrench className="h-3.5 w-3.5" />}
              {t("doctor.safeFix")}
            </Button>
            {canForce ? (
              <Button type="button" variant="outline" size="sm" onClick={() => setConfirmForce(true)} disabled={fixingAny}>
                {t("doctor.forceFix")}
              </Button>
            ) : null}
            {confirmForce && canForce && !fixingAny && <ActionDialog onClose={() => setConfirmForce(false)} action={{
                title: check.title, description: t("doctor.forceConfirmBody"), confirmLabel: t("doctor.forceFix"), destructive: true,
              onConfirm: () => onFix(check.id, "force"),
            }} />}
          </div>
        ) : null}
        <DataLine label={t("doctor.message")} value={check.message || "-"} />
        {skillRows.length ? <DoctorSkillRows rows={skillRows} /> : null}
        {developerOptionsEnabled && check.detail !== undefined ? <OutputBlock label={t("doctor.detail")} value={formatPayload(check.detail)} /> : null}
      </div>
    </details>
  );
}

function doctorTone(status: string): "ok" | "warn" | "danger" | "muted" {
  if (status === "ok") {
    return "ok";
  }
  if (status === "warning") {
    return "warn";
  }
  if (status === "error") {
    return "danger";
  }
  return "muted";
}

function doctorFixTone(status: string): "ok" | "warn" | "danger" {
  if (status === "healthy" || status === "repaired") {
    return "ok";
  }
  return status === "failed" ? "danger" : "warn";
}

function doctorRecoveryDisposition(
  recovery: ChatRecoveryMarker,
  isConcurrentConflict: boolean,
  t: (key: string) => string,
): string {
  if (isConcurrentConflict) {
    return t("doctor.sessionRecoveryManualConflict");
  }
  if (recovery.status === "recovered") {
    return t("doctor.sessionRecoveryRecovered");
  }
  if (recovery.status !== "needs_repair") {
    return t("doctor.sessionRecoveryManualReview");
  }
  if (recovery.scope === "project" || recovery.scope === "project_owned" || recovery.requiresApproval) {
    return t("doctor.sessionRecoveryApprovalRequired");
  }
  if (recovery.scope === "app" || recovery.scope === "app-index" || recovery.scope === "app_owned") {
    return t("doctor.sessionRecoveryAppOwned");
  }
  return t("doctor.sessionRecoveryManualReview");
}

function doctorStatusLabel(status: string, t: (key: string, options?: Record<string, unknown>) => string): string {
  switch (status) {
    case "ok":
      return t("doctor.ok");
    case "warning":
      return t("doctor.warning");
    case "error":
      return t("doctor.error");
    default:
      return t("doctor.unknown");
  }
}

function doctorSkillRows(detail: unknown): DoctorSkillTriageRow[] {
  if (!detail || typeof detail !== "object" || !Array.isArray((detail as { rows?: unknown }).rows)) {
    return [];
  }
  return (detail as { rows: unknown[] }).rows.filter((row): row is DoctorSkillTriageRow => {
    if (!row || typeof row !== "object") {
      return false;
    }
    const candidate = row as Partial<DoctorSkillTriageRow>;
    return typeof candidate.id === "string" && typeof candidate.name === "string" && typeof candidate.state === "string" && typeof candidate.reason === "string";
  });
}

function DoctorSkillRows({ rows }: { rows: DoctorSkillTriageRow[] }) {
  const { t } = useTranslation();
  return (
    <div className="overflow-hidden rounded-md border border-border">
      {rows.map((row) => (
        <div key={row.id} className="grid gap-1 border-b border-border px-3 py-2 last:border-b-0 sm:grid-cols-[minmax(0,1fr)_auto]">
          <div className="min-w-0">
            <div className="truncate text-xs font-medium">{row.name}</div>
            <div className="break-words text-xs text-muted-foreground">{row.reason || "-"}</div>
          </div>
          <Badge tone={row.state === "eligible" ? "ok" : row.state === "broken" ? "danger" : "warn"} className="h-6 shrink-0">
            {t(`doctor.skillState.${row.state}`)}
          </Badge>
        </div>
      ))}
    </div>
  );
}
