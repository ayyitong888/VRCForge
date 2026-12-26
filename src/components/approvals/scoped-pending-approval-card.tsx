import { TransactionDiff } from "./transaction-diff";
import { useEffect, useId, useRef, useState } from "react";
import { AlertTriangle, ChevronDown, Pencil, X } from "lucide-react";
import { useTranslation } from "react-i18next";
import { presentApproval } from "../../lib/approval-presentation";
import type { AgentApproval } from "../../lib/api";
import type { ApprovalActionState } from "../../lib/chat-types";
import { Badge } from "../ui/badge";
import { Button } from "../ui/button";
import { ApprovalAllowSplitButton } from "./approval-allow-split-button";
import { ApprovalRevisionEditor } from "./approval-revision-editor";

type ScopedPendingApprovalCardProps = {
  approvals: AgentApproval[];
  actions: Record<string, ApprovalActionState>;
  disabled: boolean;
  expandByDefault?: boolean;
  reveal?: { approvalId: string } | null;
  onApprove: (approvalId: string, allowFutureCategory?: boolean) => void;
  onReject: (approvalId: string) => void;
  onModifyApproval: (approval: AgentApproval, revisionReason?: string, denyReasonCode?: string) => void;
};

export function ScopedPendingApprovalCard({ approvals, actions, disabled, expandByDefault = true, reveal, onApprove, onReject, onModifyApproval }: ScopedPendingApprovalCardProps) {
  const { t } = useTranslation();
  const [editingApprovalId, setEditingApprovalId] = useState("");
  const [collapsed, setCollapsed] = useState(!expandByDefault);
  const titleId = useId();
  const detailsId = useId();
  const sectionRef = useRef<HTMLElement>(null);
  const visibleApprovals = approvals.filter(
    (approval) => approval.status === "pending" && !["approve", "reject"].includes(actions[approval.id] || ""),
  );
  const visibleApprovalIds = visibleApprovals.map(({ id }) => id).join("\n");

  useEffect(() => {
    setCollapsed(!expandByDefault);
  }, [expandByDefault, visibleApprovalIds]);
  useEffect(() => {
    if (reveal) setCollapsed(false);
  }, [reveal]);
  useEffect(() => {
    if (!reveal || collapsed) return;
    const cards = sectionRef.current?.querySelectorAll<HTMLElement>("[data-approval-id]");
    Array.from(cards ?? []).find((card) => card.dataset.approvalId === reveal.approvalId)
      ?.scrollIntoView({ block: "nearest" });
  }, [collapsed, reveal, visibleApprovalIds]);
  useEffect(() => {
    if (collapsed || !visibleApprovalIds || disabled || editingApprovalId || Object.values(actions).some(Boolean)) return undefined;
    const timer = window.setTimeout(() => setCollapsed(true), 30_000);
    return () => window.clearTimeout(timer);
  }, [collapsed, disabled, editingApprovalId, actions, reveal, visibleApprovalIds]);
  if (visibleApprovals.length === 0) {
    return null;
  }
  return (
    <section
      ref={sectionRef}
      className="mb-2 overflow-hidden rounded-xl border border-border bg-card shadow-panel"
      data-scoped-pending-approval={collapsed ? undefined : ""}
      aria-labelledby={titleId}
    >
      <div className="flex min-w-0 items-center gap-2 px-3 py-2">
        <AlertTriangle className="h-4 w-4 shrink-0 text-warning" aria-hidden="true" />
        <div id={titleId} className="min-w-0 flex-1 text-sm font-medium" aria-live="polite">
          {t("approval.blockingTitle")}
        </div>
        {visibleApprovals.length > 1 ? (
          <Badge tone="warn" className="shrink-0">{visibleApprovals.length}</Badge>
        ) : null}
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="shrink-0 px-2 text-primary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          aria-expanded={!collapsed}
          aria-controls={detailsId}
          onClick={() => setCollapsed((current) => !current)}
          data-approval-reopen={collapsed ? "" : undefined}
        >
          {t(collapsed ? "approval.reviewRequest" : "approval.collapseRequest")}
        </Button>
      </div>
      <div id={detailsId} hidden={collapsed} className="app-scrollbar max-h-[min(44vh,24rem)] space-y-3 overflow-y-auto border-t border-border px-3 py-3">
        {visibleApprovals.map((approval) => {
          const action = actions[approval.id];
          const busy = disabled || Boolean(action);
          const presentation = presentApproval(approval, t);
          const canRequestChanges = Boolean(
            !approval.goalDeliveryId?.trim()
            && approval.taskContext
            && approval.taskContext.approvalRevisionUsed !== true,
          );
          return (
            <article key={approval.id} data-approval-id={approval.id} className="rounded-xl border border-border bg-background/70 p-3">
              <div className="text-sm font-medium">{presentation.title}</div>
              <p className="mt-1 text-xs text-muted-foreground">{presentation.summary}</p>
          <TransactionDiff approval={approval} />
              <dl className="mt-3 grid gap-2 text-xs">
                <div className="grid grid-cols-[4.5rem_minmax(0,1fr)] gap-3">
                  <dt className="text-muted-foreground">{t("approval.presentation.project")}</dt>
                  <dd className="min-w-0 truncate">{presentation.project}</dd>
                </div>
                <div className="grid grid-cols-[4.5rem_minmax(0,1fr)] gap-3">
                  <dt className="text-muted-foreground">{t("approval.presentation.rollback")}</dt>
                  <dd className="min-w-0 whitespace-pre-wrap break-words">{presentation.rollback}</dd>
                </div>
              </dl>
              {presentation.importDetails && typeof approval.taskContext?.objective === "string" ? (
                <p className="mt-2 whitespace-pre-wrap break-words text-xs text-muted-foreground">
                  {t("approval.contextReason")}: {approval.taskContext.objective}
                </p>
              ) : null}
              <details className="mt-3 rounded-lg border border-border bg-muted/30 px-3 py-2 text-xs">
                <summary className="flex cursor-pointer list-none items-center gap-2 text-muted-foreground">
                  <ChevronDown className="h-3.5 w-3.5" />
                  {t("approval.contextDetails")}
                </summary>
                <pre className="mt-2 max-h-32 overflow-auto whitespace-pre-wrap break-words font-mono text-2xs text-foreground">
                  {presentation.importDetails ?? formatApprovalSummary(presentation.technicalDetails)}
                </pre>
              </details>
              <div className="mt-3 flex flex-wrap items-center gap-2 border-t border-border pt-3">
                <Button variant="ghost" disabled={busy} onClick={() => onReject(approval.id)}>
                  <X className="h-4 w-4" />
                  {action === "reject" ? t("approval.rejecting") : t("approval.reject")}
                </Button>
                <div className="ml-auto flex flex-wrap justify-end gap-2">
                  {canRequestChanges ? (
                    <div className="flex flex-col items-end gap-2">
                      {action === "modify" ? (
                        <span className="text-xs text-muted-foreground">{t("approval.modifying")}</span>
                      ) : (
                        <Button
                          variant="outline"
                          disabled={busy}
                          onClick={() => setEditingApprovalId((current) => current === approval.id ? "" : approval.id)}
                        >
                          <Pencil className="h-4 w-4" />
                          {editingApprovalId === approval.id ? t("approval.modifyCancel") : t("approval.modify")}
                        </Button>
                      )}
                      {editingApprovalId === approval.id && action !== "modify" ? (
                        <ApprovalRevisionEditor
                          onCancel={() => setEditingApprovalId("")}
                          onSubmit={(reason, reasonCode) => {
                            setEditingApprovalId("");
                            onModifyApproval(approval, reason, reasonCode);
                          }}
                        />
                      ) : null}
                    </div>
                  ) : null}
                  <ApprovalAllowSplitButton
                    approvalId={approval.id}
                    allowFutureEligible={approval.allowFutureEligible === true}
                    disabled={busy}
                    onApprove={onApprove}
                  />
                </div>
              </div>
            </article>
          );
        })}
      </div>
    </section>
  );
}

function formatApprovalSummary(value: unknown): string {
  if (!value || typeof value !== "object") {
    return "-";
  }
  try {
    return JSON.stringify(value);
  } catch {
    return "-";
  }
}
