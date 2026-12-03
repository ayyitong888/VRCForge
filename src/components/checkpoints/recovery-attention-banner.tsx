import { AlertTriangle, ExternalLink, RefreshCw, RotateCcw, X } from "lucide-react";
import { useTranslation } from "react-i18next";
import type { InterruptedApplyRecovery } from "../../lib/api";
import { Button } from "../ui/button";

export function RecoveryAttentionBanner({
  recoveries,
  busyId,
  recheckFailure,
  onRecheckRecovery,
  onPreviewRecovery,
  onResolveRecovery,
  onOpenCheckpoints,
}: {
  recoveries: InterruptedApplyRecovery[];
  busyId: string;
  recheckFailure?: { id: string; message: string };
  onRecheckRecovery: (recoveryId: string) => void;
  onPreviewRecovery: (recoveryId: string) => void;
  onResolveRecovery: (recoveryId: string) => void;
  onOpenCheckpoints: () => void;
}) {
  const { t, i18n } = useTranslation();
  const attentionItems = recoveries.filter(
    (item) =>
      item.reminderDismissed !== true
      && (item.needsUserAttention === true || item.status === "rollback_failed" || item.status === "restore_failed"),
  );
  if (attentionItems.length === 0) {
    return null;
  }

  return (
    <div
      role="alert"
      data-vrcforge-recovery-attention-banner
      className="mx-4 mt-3 flex flex-col gap-2 rounded-lg border border-destructive/50 bg-destructive/10 px-4 py-3 text-sm text-foreground"
    >
      <div className="flex items-center gap-2 font-semibold text-destructive">
        <AlertTriangle className="h-4 w-4 shrink-0" />
        <span>{t("checkpoint.recoveryAttentionTitle", { count: attentionItems.length })}</span>
        <Button
          type="button"
          variant="ghost"
          size="xs"
          className="ml-auto text-foreground"
          onClick={onOpenCheckpoints}
        >
          <ExternalLink className="h-3.5 w-3.5" />
          {t("checkpoint.recoveryAttentionOpen")}
        </Button>
      </div>
      <div className="text-xs text-muted-foreground">
        {t("checkpoint.recoveryAttentionSubtitle")}
      </div>
      <div className="space-y-1.5">
        {attentionItems.slice(0, 4).map((recovery) => {
          const busy = Boolean(busyId);
          const rechecking = busyId === `recheck:${recovery.id}`;
          const targets = recovery.unverifiedTargets?.length
            ? t("checkpoint.recoveryUnverifiedTargets", { targets: recovery.unverifiedTargets.join(", ") }) : "";
          const createdAt = recovery.createdAt ? new Date(recovery.createdAt) : undefined;
          const status = recovery.status === "partial" ? t("checkpoint.recoveryStatusPartial")
            : recovery.status === "rollback_failed" || recovery.status === "restore_failed"
              ? t("checkpoint.recoveryRestoreFailed") : t("checkpoint.recoveryReviewRequired");
          const detail = (recovery.status === "partial" ? recovery.error : "")
            || recovery.autoReconcileReason || recovery.why || recovery.error || "";
          const lastRecheck = recovery.lastRecheck;
          const recheckDetail = recheckFailure?.id === recovery.id ? recheckFailure.message
            : lastRecheck && lastRecheck.status !== "verified"
              ? lastRecheck.reason || t(lastRecheck.status === "unavailable"
                ? "checkpoint.recoveryRecheckUnavailable" : "checkpoint.recoveryRecheckIncomplete")
              : "";
          return (
            <div
              key={recovery.id}
              className="flex flex-wrap items-center gap-2 rounded-md border border-border/70 bg-background/70 px-3 py-1.5 text-xs"
            >
              <div className="min-w-0 flex-1">
                <div className="truncate font-medium">
                  {recovery.operationLabel || targets || status}
                </div>
                {recovery.operationLabel ? (
                  <div className="text-muted-foreground">
                    {createdAt && Number.isFinite(createdAt.getTime()) ? (
                      <><time dateTime={recovery.createdAt}>{createdAt.toLocaleString(i18n.resolvedLanguage, { dateStyle: "medium", timeStyle: "short" })}</time>{" · "}</>
                    ) : null}
                    {status}
                  </div>
                ) : null}
                {recovery.operationLabel && targets ? <div className="truncate text-muted-foreground">{targets}</div> : null}
                {detail ? (
                  <div className="truncate text-muted-foreground">{detail}</div>
                ) : null}
                {recheckDetail ? (
                  <div role="status" className="mt-1 break-words text-muted-foreground">{recheckDetail}</div>
                ) : null}
              </div>
              <div className="flex flex-wrap items-center gap-1.5">
                <Button
                  type="button"
                  variant="outline"
                  size="xs"
                  disabled={busy}
                  aria-busy={rechecking}
                  onClick={() => onRecheckRecovery(recovery.id)}
                >
                  <RefreshCw className={`h-3.5 w-3.5${rechecking ? " animate-spin" : ""}`} />
                  {t(rechecking ? "checkpoint.recoveryRechecking" : "checkpoint.recoveryRecheck")}
                </Button>
                {recovery.checkpointId ? (
                  <Button
                    type="button"
                    variant="outline"
                    size="xs"
                    disabled={busy}
                    onClick={() => onPreviewRecovery(recovery.id)}
                  >
                    <RotateCcw className="h-3.5 w-3.5" />
                    {t("checkpoint.recoveryViewRestoreImpact")}
                  </Button>
                ) : null}
                <Button
                  type="button"
                  variant="outline"
                    size="xs"
                  disabled={busy}
                  onClick={() => onResolveRecovery(recovery.id)}
                >
                  <X className="h-3.5 w-3.5" />
                  {t("checkpoint.resolveWrite")}
                </Button>
              </div>
            </div>
          );
        })}
      </div>
    </div>
  );
}
