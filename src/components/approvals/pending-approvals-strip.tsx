import { TransactionDiff } from "./transaction-diff";
import { AlertTriangle, ChevronDown, Pencil, X } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { presentApproval } from "../../lib/approval-presentation";
import type { AgentApproval } from "../../lib/api";
import type { ApprovalActionState } from "../../lib/chat-types";
import { Button } from "../ui/button";
import { ApprovalAllowSplitButton } from "./approval-allow-split-button";
import { ApprovalRevisionEditor } from "./approval-revision-editor";

type PendingApprovalsStripProps = {
  approvals: AgentApproval[];
  actions: Record<string, ApprovalActionState>;
  loading: boolean;
  onApprove: (approvalId: string, allowFutureCategory?: boolean) => void;
  onReject: (approvalId: string) => void;
  onClose?: () => void;
  onOpenConversation?: (approval: AgentApproval) => boolean;
  onModifyApproval?: (approval: AgentApproval, revisionReason?: string, denyReasonCode?: string) => void;
  reveal?: { approvalId: string } | null;
};

export function PendingApprovalsStrip({ approvals, actions, loading, onApprove, onReject, onClose, onModifyApproval, onOpenConversation, reveal }: PendingApprovalsStripProps) {
  const { t } = useTranslation();
  const [collapsed, setCollapsed] = useState(false);
  const [editingApprovalId, setEditingApprovalId] = useState("");
  const panelRef = useRef<HTMLDivElement>(null);
  const visibleApprovals = approvals.filter(
    (approval) => approval.status === "pending" && !["approve", "reject"].includes(actions[approval.id] || ""),
  );
  const hasPendingExternalApproval = visibleApprovals.some((approval) => approval.approvalChannel === "external_mcp_confirmation");
  const editingVisibleApproval = visibleApprovals.some((approval) => approval.id === editingApprovalId);
  useEffect(() => {
    if (reveal) setCollapsed(false);
  }, [reveal]);
  useEffect(() => {
    if (!reveal || collapsed) return;
    const cards = panelRef.current?.querySelectorAll<HTMLElement>("[data-approval-id]");
    Array.from(cards ?? []).find((card) => card.dataset.approvalId === reveal.approvalId)?.scrollIntoView({ block: "nearest" });
  }, [reveal, collapsed, visibleApprovals.length]);
  useEffect(() => {
    if (hasPendingExternalApproval || loading || editingVisibleApproval || Object.values(actions).some(Boolean)) return undefined;
    const timer = window.setTimeout(() => setCollapsed(true), 30_000);
    return () => window.clearTimeout(timer);
  }, [hasPendingExternalApproval, loading, editingVisibleApproval, actions, reveal, visibleApprovals.length]);
  if (visibleApprovals.length === 0) {
    return null;
  }
  if (collapsed && !hasPendingExternalApproval) {
    return <div className="shrink-0 border-t border-warning/20 bg-warning/5 py-2"><Button variant="ghost" onClick={() => setCollapsed(false)} data-approval-reopen>{t("approval.requestTitle")} · {visibleApprovals.length}</Button></div>;
  }

  return (
    <div ref={panelRef} data-runtime-approval-panel className="mb-3 space-y-2">
      <div className="flex min-h-8 items-center justify-between gap-2">
        <h2 className="text-sm font-semibold text-foreground">{t("approval.requestTitle")}</h2>
        {onClose ? (
          <Button type="button" variant="ghost"
            size="icon-sm"
            className="p-0 text-muted-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            onClick={onClose} aria-label={t("common.close")} data-app-tooltip={t("common.close")}>
            <X className="h-4 w-4" aria-hidden="true" />
          </Button>
        ) : null}
      </div>
      {visibleApprovals.map((approval) => (
        <ApprovalCard
          key={approval.id}
          approval={approval}
          loading={loading || Boolean(actions[approval.id])}
          onApprove={onApprove}
          onReject={onReject}
          editing={editingApprovalId === approval.id}
          onEditingChange={(editing) => setEditingApprovalId(editing ? approval.id : "")}
          onModifyApproval={onModifyApproval}
          onOpenConversation={onOpenConversation}
        />
      ))}
    </div>
  );
}

function ApprovalCard({
  approval,
  loading,
  onApprove,
  onReject,
  editing,
  onEditingChange,
  onModifyApproval,
  onOpenConversation,
}: {
  approval: AgentApproval;
  loading: boolean;
  onApprove: (approvalId: string, allowFutureCategory?: boolean) => void;
  onReject: (approvalId: string) => void;
  editing: boolean;
  onEditingChange: (editing: boolean) => void;
  onModifyApproval?: PendingApprovalsStripProps["onModifyApproval"];
  onOpenConversation?: PendingApprovalsStripProps["onOpenConversation"];
}) {
  const { t } = useTranslation();
  const presentation = presentApproval(approval, t);
  const canRequestChanges = onModifyApproval && approval.approvalChannel !== "external_mcp_confirmation"
    && !approval.goalDeliveryId?.trim() && approval.taskContext && approval.taskContext.approvalRevisionUsed !== true;

  return (
    <section data-approval-id={approval.id} className="rounded-xl border border-warning/30 bg-card shadow-panel">
      <div className="flex min-w-0 items-center gap-2 px-3 pt-3">
        <AlertTriangle className="h-4 w-4 shrink-0 text-warning" aria-hidden="true" />
        {onOpenConversation && approval.approvalChannel !== "external_mcp_confirmation" ? (
          <button type="button" className="truncate rounded-sm text-left text-sm font-semibold hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            data-app-tooltip={t("chat.openConversation")} onClick={() => onOpenConversation(approval)}>{presentation.title}</button>
        ) : <div className="truncate text-sm font-semibold">{presentation.title}</div>}
      </div>
      {approval.approvalChannel === "external_mcp_confirmation" ? (
        <div className="mt-1 px-3 text-xs text-muted-foreground">{t("workspace.externalAgent")}</div>
      ) : null}
      <div
        className="app-scrollbar mt-2 max-h-[clamp(5rem,27vh,14rem)] overflow-y-auto overscroll-contain px-3 pb-3 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
        role="region" aria-label={presentation.title} tabIndex={0}
      >
        <div className="grid gap-2">
          {presentation.summary !== presentation.title ? (
            <p className="break-words text-sm text-muted-foreground">{presentation.summary}</p>
          ) : null}
          <TransactionDiff approval={approval} />
          <dl className="grid grid-cols-[max-content_minmax(0,1fr)] gap-x-3 gap-y-2 text-sm">
            <dt className="text-muted-foreground">{t("approval.presentation.project")}</dt>
            <dd className="min-w-0 break-words font-medium">{presentation.project}</dd>
            <dt className="text-muted-foreground">{t("approval.presentation.rollback")}</dt>
            <dd className="min-w-0 break-words font-medium">{presentation.rollback}</dd>
          </dl>
          {typeof approval.taskContext?.objective === "string" && approval.taskContext.objective.trim() ? (
            <p className="whitespace-pre-wrap break-words text-xs text-muted-foreground">
              <span className="font-medium text-foreground">{t("approval.contextReason")}: </span>
              {approval.taskContext.objective.trim()}
            </p>
          ) : null}
          <details className="rounded-lg border border-border bg-background/70 px-3 py-2 text-xs">
            <summary className="flex cursor-pointer list-none items-center gap-2 text-muted-foreground">
              <ChevronDown className="h-3.5 w-3.5 shrink-0" />
              {t("approval.contextDetails")}
            </summary>
            <pre className="mt-2 whitespace-pre-wrap break-words font-mono text-2xs text-foreground">
              {presentation.importDetails ?? formatApprovalDetails(presentation.technicalDetails)}
            </pre>
          </details>
        </div>
      </div>
      <div className="flex flex-wrap justify-end gap-1.5 border-t border-border px-3 py-2"
        data-approval-decisions>
        <Button variant="outline" className="shrink-0 whitespace-nowrap" disabled={loading} onClick={() => onReject(approval.id)}>
          <X className="h-4 w-4 shrink-0" />
          {t("approval.reject")}
        </Button>
        {canRequestChanges ? (
          <Button variant="outline" disabled={loading} onClick={() => onEditingChange(!editing)}>
            <Pencil className="h-4 w-4 shrink-0" />
            {editing ? t("approval.modifyCancel") : t("approval.modify")}
          </Button>
        ) : null}
        <ApprovalAllowSplitButton
          approvalId={approval.id}
          allowFutureEligible={approval.allowFutureEligible === true}
          disabled={loading}
          onApprove={onApprove}
        />
      </div>
      {canRequestChanges && editing ? (
        <ApprovalRevisionEditor
          onCancel={() => onEditingChange(false)}
          onSubmit={(reason, reasonCode) => {
            onEditingChange(false);
            onModifyApproval(approval, reason, reasonCode);
          }}
        />
      ) : null}
    </section>
  );
}

function formatApprovalDetails(value: Record<string, unknown>): string {
  try {
    return JSON.stringify(value);
  } catch {
    return "-";
  }
}
