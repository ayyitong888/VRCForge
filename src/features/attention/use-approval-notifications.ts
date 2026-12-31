import { useEffect, useLayoutEffect, useRef } from "react";
import { useTranslation } from "react-i18next";
import type { AgentApproval } from "../../lib/api";
import { isTauriRuntime } from "../../lib/app-runtime";
import { presentApproval } from "../../lib/approval-presentation";
import { showApprovalNotification } from "../../lib/approval-notifications";

export function useApprovalNotifications(
  approvals: readonly AgentApproval[] | null,
  actionable: readonly AgentApproval[],
  reportFailure: (cause: unknown) => void,
) {
  const { t } = useTranslation();
  const notified = useRef(new Set<string>());
  const pendingIds = useRef(new Set<string>());
  const retries = useRef(new Map<string, number>());

  // A click withdraws the request from every notification path, including in-flight sound and retries.
  useLayoutEffect(() => {
    pendingIds.current = new Set(actionable.filter(item => !item.goalDeliveryId).map(item => item.id));
  }, [actionable]);

  useLayoutEffect(() => () => {
    for (const timer of retries.current.values()) window.clearTimeout(timer);
    retries.current.clear();
    pendingIds.current.clear();
  }, []);

  useEffect(() => {
    if (!isTauriRuntime() || approvals === null) return;
    // A late snapshot can still contain a settled request. Only release claims
    // that never reached the native API; a new decision has its own ID.
    for (const approval of actionable) {
      // A background Goal has its own revision-bound notification and preference.
      if (approval.goalDeliveryId || notified.current.has(approval.id)) continue;
      notified.current.add(approval.id);
      const stillPending = () => {
        if (pendingIds.current.has(approval.id)) return true;
        notified.current.delete(approval.id);
        return false;
      };
      const presentation = presentApproval(approval, t);
      const notify = () => showApprovalNotification(
        approval,
        t("approval.notificationTitle"),
        t("approval.notificationBody", { summary: presentation.notificationSummary }),
        stillPending,
      );
      void notify().catch(() => {
        if (!stillPending()) return;
        retries.current.set(approval.id, window.setTimeout(() => {
          retries.current.delete(approval.id);
          if (stillPending()) void notify().catch(reportFailure);
        }, 1_500));
      });
    }
  }, [approvals, actionable, reportFailure, t]);
}
