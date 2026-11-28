import { ClipboardCheck, Hand, HelpCircle, ListChecks, ShieldCheck } from "lucide-react";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { RuntimeSection } from "./runtime-sidebar-ui";
import type { RuntimeReviewKind } from "../../lib/runtime-scope";

const pendingKinds = {
  question: { icon: HelpCircle, label: "questionCard.label" },
  userAction: { icon: Hand, label: "questionCard.userAction" },
  acceptance: { icon: ClipboardCheck, label: "questionCard.visualCheckpoint.label" },
  approval: { icon: ShieldCheck, label: "workspace.pendingConfirmation" },
} as const;

const reviewCopy = {
  review: ["workspace.runtimeReviewTitle", "workspace.runtimeReviewBody"],
  projectSelection: ["workspace.runtimeProjectSelectionTitle", "workspace.runtimeProjectSelectionBody"],
  verificationRequired: ["workspace.runtimeVerificationRequiredTitle", "workspace.runtimeVerificationRequiredBody"],
  verificationFailed: ["workspace.runtimeVerificationFailedTitle", "workspace.runtimeVerificationFailedBody"],
} as const;

export type RuntimePendingItemTarget = {
  id: string;
  onOpen: () => void;
} & ({ kind: keyof typeof pendingKinds; title: string } | { kind: "runtimeReview"; reviewKind: RuntimeReviewKind });

export type RuntimePendingItem = RuntimePendingItemTarget & { chatTitle: string };

const rowClass = "flex h-12 w-full items-center gap-2 px-3 text-left hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring";

export function RuntimePendingItems({ items, summaryCount, onOpenSummary }: {
  items: RuntimePendingItem[];
  summaryCount: number;
  onOpenSummary: () => void;
}) {
  const { t } = useTranslation();
  const [manualCollapsed, setManualCollapsed] = useState<boolean | null>(null);
  const count = items.length + summaryCount;
  const collapsed = manualCollapsed ?? count === 0;
  return (
    <RuntimeSection title={t("workspace.runtimePendingItems")} count={count}
      tone={count > 0 ? "primary" : "default"} collapsed={collapsed} onToggle={() => setManualCollapsed(!collapsed)} contentClassName="p-0">
      <ul className="app-scrollbar m-0 max-h-36 list-none overflow-y-auto overscroll-contain p-0" data-runtime-pending-list>
        {!count ? <li className="px-3 py-2.5 text-xs text-muted-foreground">{t("workspace.noRuntimePendingItems")}</li> : null}
        {items.map((item) => {
          const review = item.kind === "runtimeReview";
          const Icon = review ? ListChecks : pendingKinds[item.kind].icon;
          const title = review ? t(reviewCopy[item.reviewKind][0]) : item.title;
          const label = review ? reviewCopy[item.reviewKind][1] : pendingKinds[item.kind].label;
          return (
            <li key={item.id}>
              <button type="button" onClick={item.onOpen}
                data-vrcforge-status={review ? "runtime-attention" : item.kind === "approval" ? "approval" : "runtime-question"}
                data-runtime-pending-kind={item.kind}
                className={rowClass}
                data-app-tooltip={review ? `${title} · ${item.chatTitle} · ${t(label)}` : title}>
                <Icon className="h-4 w-4 shrink-0 text-primary" aria-hidden="true" />
                <span className="min-w-0 flex-1">
                  <span className="block truncate text-sm font-medium">{title}</span>
                  <span className="block truncate text-xs text-muted-foreground">
                    {review ? item.chatTitle : `${t(label)} · ${item.chatTitle}`}
                  </span>
                </span>
              </button>
            </li>
          );
        })}
      </ul>
      {summaryCount > 0 && <button type="button" className={rowClass} data-vrcforge-status="approval" onClick={onOpenSummary}>
        <ShieldCheck className="h-4 w-4 shrink-0 text-primary" aria-hidden="true" />
        <span className="min-w-0 flex-1">
          <span className="block truncate text-sm font-medium">{t("workspace.pendingConfirmation")}</span>
          <span className="block truncate text-xs text-muted-foreground">{t("workspace.pendingApprovals", { count: summaryCount })}</span>
        </span>
      </button>}
    </RuntimeSection>
  );
}
