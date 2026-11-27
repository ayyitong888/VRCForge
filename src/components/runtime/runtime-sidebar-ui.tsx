import { Archive, ChevronDown, FilePlus2, FileText, History, ListChecks } from "lucide-react";
import { useId, type HTMLAttributes, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import i18n from "../../i18n";
import type { AgentRuntimeRun, WorkspaceDiffSummary } from "../../lib/api";
import {
  buildPathToSkillOperationSummary,
  type PathToSkillOperationSummary,
} from "../../lib/path-to-skill-context";
import type { RuntimeFileReference, RuntimeReviewEvidence, RuntimeScheduleItem } from "../../lib/runtime-ui-types";
import { cn, formatCount } from "../../lib/utils";
import { isActiveRuntimeRunStatus } from "../../lib/runtime-run-status";
import type { runtimeReviewKind } from "../../lib/runtime-scope";

export function RuntimeToolButton({ icon, label, onClick }: { icon: ReactNode; label: string; onClick: () => void }) {
  return (
    <button
      type="button"
      data-app-tooltip={label}
      aria-label={label}
      onClick={onClick}
      className="flex h-8 w-8 shrink-0 items-center justify-center rounded-md border border-transparent text-muted-foreground transition-colors hover:border-border hover:bg-muted hover:text-foreground"
    >
      {icon}
    </button>
  );
}



export function StatusDot({ status }: { status: "ok" | "warning" | "error" | "unknown" | string }) {
  return (
    <span
      className={cn(
        "block h-2.5 w-2.5 rounded-full",
        status === "ok"
          ? "bg-success"
          : status === "warning"
            ? "bg-warning"
            : status === "error"
              ? "bg-destructive"
              : "bg-muted-foreground/40",
      )}
    />
  );
}

export type RuntimeAttentionRowsProps = {
  runtimeReview?: { kind: ReturnType<typeof runtimeReviewKind>; onOpen: () => void };
};

const REVIEW_COPY = {
  review: ["workspace.runtimeReviewTitle", "workspace.runtimeReviewBody"],
  projectSelection: ["workspace.runtimeProjectSelectionTitle", "workspace.runtimeProjectSelectionBody"],
  verificationRequired: ["workspace.runtimeVerificationRequiredTitle", "workspace.runtimeVerificationRequiredBody"],
  verificationFailed: ["workspace.runtimeVerificationFailedTitle", "workspace.runtimeVerificationFailedBody"],
} as const;

export function RuntimeAttentionRows({ runtimeReview }: RuntimeAttentionRowsProps) {
  const { t } = useTranslation();
  const reviewCopy = runtimeReview ? REVIEW_COPY[runtimeReview.kind] : undefined;
  const buttonClass = "w-full rounded-md px-1 text-left hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring";
  return (
    <>
      {runtimeReview && reviewCopy ? (
        <button type="button" data-vrcforge-status="runtime-attention" onClick={runtimeReview.onOpen} className={buttonClass}>
          <RuntimeInfoRow
            icon={<ListChecks className="h-4 w-4" />}
            label={t(reviewCopy[0])}
            value={t(reviewCopy[1])}
            suffix={<StatusDot status="warning" />}
          />
        </button>
      ) : null}
    </>
  );
}



export function RuntimeInfoRow({
  icon,
  label,
  value,
  suffix,
  muted = false,
}: {
  icon: ReactNode;
  label: string;
  value: string;
  suffix?: ReactNode;
  muted?: boolean;
}) {
  return (
    <div
      className="grid min-w-0 grid-cols-[18px_minmax(0,1fr)_auto] items-center gap-2 py-1.5 text-sm"
      data-app-tooltip={value ? `${label}: ${value}` : label}
    >
      <div className={cn("flex items-center justify-center", muted ? "text-muted-foreground/60" : "text-muted-foreground")}>{icon}</div>
      <div className="min-w-0">
        <div className="truncate font-medium" data-app-tooltip={label}>{label}</div>
        {value ? <div className={cn("truncate text-xs", muted ? "text-muted-foreground/60" : "text-muted-foreground")} data-app-tooltip={value}>{value}</div> : null}
      </div>
      {suffix ? <div className="shrink-0 text-xs">{suffix}</div> : null}
    </div>
  );
}



export function RuntimeRunRow({
  run,
  onSaveAsSkill,
}: {
  run: AgentRuntimeRun;
  onSaveAsSkill?: (summary: PathToSkillOperationSummary) => void;
}) {
  const status = String(run.status || run.lastEvent || "unknown");
  const title = run.messageSummary || run.targetTool || run.writeTool || run.skillTool || run.event || i18n.t("workspace.runLedgerItem");
  const capturedSummary = onSaveAsSkill ? buildPathToSkillOperationSummary(run) : null;
  const provider = run.providerLabel || run.provider || "";
  const model = run.model || "";
  const metaParts = [
    runtimeRunStatusLabel(status),
    run.stepCount ? i18n.t("workspace.runSteps", { count: formatCount(run.stepCount) }) : "",
    provider || model ? `${provider}${provider && model ? " / " : ""}${model}` : "",
  ].filter(Boolean);
  return (
    <div
      data-vrcforge-runtime-run-tool={run.skillTool || run.writeTool || run.targetTool || ""}
      data-vrcforge-runtime-run-status={status}
      data-vrcforge-runtime-run-capturable={capturedSummary ? "true" : "false"}
      className="grid min-w-0 grid-cols-[14px_minmax(0,1fr)_auto] gap-2 rounded-md px-1 py-1.5 text-xs hover:bg-muted/70"
    >
      <div className="pt-1">
        <span className={cn("block h-3 w-3 rounded-full", runtimeRunStatusClass(status))} />
      </div>
      <div className="min-w-0">
        <div className="truncate font-medium text-foreground" data-app-tooltip={title}>
          {title}
        </div>
        <div className="truncate text-muted-foreground">{metaParts.join(" · ") || i18n.t("workspace.runLedgerItem")}</div>
      </div>
      <span className="flex shrink-0 items-center gap-1">
        {run.approvalId || run.checkpointId || (run.approvalIds ?? []).length || (run.checkpointIds ?? []).length ? (
          <span className="rounded border border-border px-1.5 py-0.5 text-2xs text-muted-foreground">
            {run.checkpointId || (run.checkpointIds ?? [])[0] ? i18n.t("workspace.proofShort") : i18n.t("workspace.approvalShort")}
          </span>
        ) : null}
        {capturedSummary ? (
          <button
            type="button"
            data-app-tooltip={i18n.t("workspace.saveOperationAsSkill")}
            aria-label={i18n.t("workspace.saveOperationAsSkill")}
            data-vrcforge-save-operation-as-skill
            data-vrcforge-save-operation-tool={run.skillTool || run.writeTool || run.targetTool || ""}
            className="flex h-6 w-6 items-center justify-center rounded border border-border text-muted-foreground transition-colors hover:border-primary/40 hover:bg-primary/5 hover:text-primary"
            onClick={() => onSaveAsSkill?.(capturedSummary)}
          >
            <FilePlus2 className="h-3.5 w-3.5" />
          </button>
        ) : null}
      </span>
    </div>
  );
}



export function RuntimeReviewEvidenceRow({ item }: { item: RuntimeReviewEvidence }) {
  const icon =
    item.kind === "checkpoint" ? (
      <Archive className="h-3.5 w-3.5" />
    ) : item.kind === "diff" ? (
      <FileText className="h-3.5 w-3.5" />
    ) : item.kind === "approval" ? (
      <ListChecks className="h-3.5 w-3.5" />
    ) : (
      <History className="h-3.5 w-3.5" />
    );
  const content = (
    <>
      <span className="flex items-center justify-center text-muted-foreground">{icon}</span>
      <span className="min-w-0">
        <span className="block truncate font-medium text-foreground" data-app-tooltip={item.title}>
          {item.title}
        </span>
        <span className="block truncate text-muted-foreground">{item.meta}</span>
      </span>
      <span className="shrink-0 text-muted-foreground">{runtimeRunStatusLabel(item.status || item.kind)}</span>
    </>
  );
  if (item.action) {
    return (
      <button
        type="button"
        className="grid w-full min-w-0 grid-cols-[18px_minmax(0,1fr)_auto] items-center gap-2 rounded-md px-1 py-1.5 text-left text-xs hover:bg-muted/70"
        onClick={item.action}
      >
        {content}
      </button>
    );
  }
  return <div className="grid min-w-0 grid-cols-[18px_minmax(0,1fr)_auto] items-center gap-2 rounded-md px-1 py-1.5 text-xs">{content}</div>;
}



export function RuntimeScheduleRow({ item }: { item: RuntimeScheduleItem }) {
  const tone =
    item.status === "cancelling"
        ? "border-destructive bg-destructive"
        : item.status === "running"
          ? "border-primary bg-primary"
          : "border-muted-foreground bg-transparent";
  return (
    <div className="grid min-w-0 grid-cols-[14px_minmax(0,1fr)] gap-2 py-1.5 text-xs">
      <div className="pt-0.5">
        <span className={cn("block h-3 w-3 rounded-full border", tone, item.status === "running" && "animate-pulse")} />
      </div>
      <div className="min-w-0">
        <div className="truncate font-medium text-foreground">{item.title}</div>
        <div className="truncate text-muted-foreground">{item.meta}</div>
      </div>
    </div>
  );
}



export function RuntimeDiffFileRow({ file }: { file: WorkspaceDiffSummary["files"][number] }) {
  const statusLabel = workspaceDiffStatusLabel(file.status);
  return (
    <div className="grid min-w-0 grid-cols-[76px_minmax(0,1fr)_auto] items-center gap-2 px-1 py-2 text-xs hover:bg-muted/70">
      <span className="truncate text-muted-foreground" data-app-tooltip={file.status || statusLabel}>
        {statusLabel}
      </span>
      <span className="truncate font-mono">{file.path}</span>
      <span className="shrink-0 font-mono text-muted-foreground">
        {file.binary ? "bin" : `+${file.additions || 0} -${file.deletions || 0}`}
      </span>
    </div>
  );
}



function workspaceDiffStatusLabel(status?: string) {
  const normalized = (status || "M").trim();
  const labels: Record<string, string> = {
    "??": i18n.t("workspace.statusUntracked"),
    M: i18n.t("workspace.statusModified"),
    A: i18n.t("workspace.statusAdded"),
    D: i18n.t("workspace.statusDeleted"),
    R: i18n.t("workspace.statusRenamed"),
    C: i18n.t("workspace.statusCopied"),
    U: i18n.t("workspace.statusConflict"),
    changed: i18n.t("workspace.statusModified"),
    not_git: i18n.t("workspace.statusNotGit"),
    missing: i18n.t("workspace.statusMissing"),
    error: i18n.t("workspace.statusError"),
  };
  return labels[normalized] || labels[normalized.toUpperCase()] || normalized;
}



export function RuntimeFileReferenceRow({ file }: { file: RuntimeFileReference }) {
  return (
    <div className="grid min-w-0 grid-cols-[18px_minmax(0,1fr)_auto] items-center gap-2 px-1 py-2 text-xs hover:bg-muted/70">
      <FileText className="h-3.5 w-3.5 text-muted-foreground" />
      <span className="truncate font-mono" data-app-tooltip={file.path}>
        {file.path}
      </span>
      <span className="shrink-0 text-muted-foreground">{runtimeFileSourceLabel(file.source)}</span>
    </div>
  );
}



function runtimeFileSourceLabel(source: RuntimeFileReference["source"]) {
  if (source === "changes") {
    return i18n.t("workspace.fileSourceChanges");
  }
  if (source === "message") {
    return i18n.t("workspace.fileSourceMessage");
  }
  if (source === "shell") {
    return i18n.t("workspace.fileSourceShell");
  }
  if (source === "skill") {
    return i18n.t("workspace.fileSourceSkill");
  }
  return i18n.t("workspace.fileSourceDiff");
}



function runtimeRunStatusLabel(status: string) {
  const normalized = status.trim().toLowerCase();
  if (normalized === "queued") return i18n.t("chat.queued");
  if (normalized === "waiting_for_model") return i18n.t("chat.runtimePhase.waitingForModel");
  if (normalized === "waiting_for_tool") return i18n.t("chat.runtimePhase.runningTool");
  if (normalized === "parked") return i18n.t("chat.runtimePhase.toolInBackground");
  if (["starting", "claimed", "dispatching"].includes(normalized)) return i18n.t("chat.runtimePhase.preparing");
  if (normalized === "cancelling") return i18n.t("workspace.runStatusCancelRequested");
  const labels: Record<string, string> = {
    running: i18n.t("workspace.runStatusRunning"),
    completed: i18n.t("workspace.runStatusCompleted"),
    failed: i18n.t("workspace.runStatusFailed"),
    cancelled: i18n.t("workspace.runStatusCancelled"),
    cancel_requested: i18n.t("workspace.runStatusCancelRequested"),
    applying: i18n.t("workspace.runStatusApplying"),
    applied: i18n.t("workspace.runStatusApplied"),
    approved: i18n.t("workspace.runStatusApproved"),
    rejected: i18n.t("workspace.runStatusRejected"),
    revision_requested: i18n.t("workspace.runStatusRevisionRequested"),
    pending: i18n.t("workspace.runStatusPending"),
    diff: i18n.t("workspace.gitDiffShort"),
    checkpoint: i18n.t("workspace.checkpointShort"),
    approval: i18n.t("workspace.approvalShort"),
    run: i18n.t("workspace.runShort"),
  };
  return labels[normalized] || (isActiveRuntimeRunStatus(normalized) ? i18n.t("workspace.runStatusRunning") : status) || i18n.t("workspace.runStatusUnknown");
}



function runtimeRunStatusClass(status: string) {
  const normalized = status.trim().toLowerCase();
  if (isActiveRuntimeRunStatus(normalized)) {
    return "bg-primary animate-pulse";
  }
  if (["completed", "applied", "approved"].includes(normalized)) {
    return "bg-success";
  }
  if (["failed", "rejected", "cancelled"].includes(normalized)) {
    return "bg-destructive";
  }
  if (["pending", "revision_requested"].includes(normalized)) {
    return "bg-warning";
  }
  return "bg-muted-foreground/50";
}



export function RuntimeSection({
  title,
  count,
  action,
  collapsed,
  onToggle,
  className,
  contentClassName,
  tone = "default",
  children,
  ...props
}: HTMLAttributes<HTMLElement> & {
  title: string;
  count?: ReactNode;
  action?: ReactNode;
  collapsed?: boolean;
  onToggle: () => void;
  contentClassName?: string;
  tone?: "default" | "primary";
  children: ReactNode;
}) {
  const titleId = useId();
  const contentId = useId();
  const countId = useId();
  return (
    <section {...props} data-runtime-section aria-labelledby={titleId}
      className={cn("overflow-hidden rounded-xl border shadow-panel", tone === "primary" ? "border-primary/40 bg-primary/[0.03]" : "border-border/80 bg-card", className)}>
      <div className={cn("flex min-w-0 items-center", !collapsed && "border-b border-border/70")}>
        <h2 className="min-w-0 flex-1">
          <button type="button" aria-expanded={!collapsed} aria-controls={contentId} onClick={onToggle}
            aria-labelledby={titleId} aria-describedby={count == null ? undefined : countId}
            className="flex min-h-10 w-full items-center gap-2 px-3 py-2 text-left text-xs font-semibold hover:bg-muted/50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring">
            <ChevronDown aria-hidden="true" className={cn("h-3.5 w-3.5 shrink-0 text-muted-foreground transition-transform duration-150 ease-out-quart", collapsed && "-rotate-90")} />
            <span id={titleId} className="min-w-0 truncate">{title}</span>
            {count != null && <span id={countId} data-runtime-section-count className={cn(
              "ml-auto inline-flex h-5 min-w-5 shrink-0 items-center justify-center rounded-full px-1.5 text-2xs font-medium tabular-nums",
              tone === "primary" ? "bg-primary/15 text-primary" : "bg-muted text-muted-foreground",
            )}>{count}</span>}
          </button>
        </h2>
        {action && <div className="flex shrink-0 items-center gap-1 pr-3 text-xs">{action}</div>}
      </div>
      <div id={contentId} hidden={collapsed} className={cn("px-3 py-2", contentClassName)}>{children}</div>
    </section>
  );
}
