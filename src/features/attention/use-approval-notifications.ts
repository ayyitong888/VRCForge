import { useEffect, useRef } from "react";
import { useTranslation } from "react-i18next";
import type { AgentApproval } from "../../lib/api";
import { isTauriRuntime } from "../../lib/app-runtime";
import { presentApproval } from "../../lib/approval-presentation";
import { showApprovalNotification } from "../../lib/approval-notifications";

export function useApprovalNotifications(
  approvals: readonly AgentApproval[] | null,
  visiblePending: readonly AgentApproval[],
  projectPending: readonly AgentApproval[],
  reportFailure: (cause: unknown) => void,
) {
  const { t } = useTranslation();
  const notified = useRef(new Set<string>());
  const retryScope = useRef<readonly AgentApproval[] | null>(projectPending);
  const retries = useRef(new Map<string, number>());

  useEffect(() => () => {
    for (const timer of retries.current.values()) window.clearTimeout(timer);
    retries.current.clear();
    retryScope.current = null;
  }, []);

  useEffect(() => {
    retryScope.current = projectPending;
    if (!isTauriRuntime() || approvals === null) return;
    // Leaving a chat hides its cards but does not settle its approvals.
    const pending = new Set(approvals.filter(item => item.status === "pending").map(item => item.id));
    for (const id of notified.current) {
      if (pending.has(id)) continue;
      notified.current.delete(id);
      window.clearTimeout(retries.current.get(id));
      retries.current.delete(id);
    }
    for (const approval of visiblePending) {
      if (notified.current.has(approval.id)) continue;
      notified.current.add(approval.id);
      const presentation = presentApproval(approval, t);
      const notify = () => showApprovalNotification(
        approval,
        t("approval.notificationTitle"),
        t("approval.notificationBody", { summary: presentation.notificationSummary }),
      );
      void notify().catch(() => {
        if (!retryScope.current || !notified.current.has(approval.id)) return;
        retries.current.set(approval.id, window.setTimeout(() => {
          retries.current.delete(approval.id);
          if (!retryScope.current?.some(item => item.id === approval.id)) {
            notified.current.delete(approval.id);
            return;
          }
          void notify().catch(reportFailure);
        }, 1_500));
      });
    }
  }, [approvals, visiblePending, projectPending, reportFailure, t]);
}
