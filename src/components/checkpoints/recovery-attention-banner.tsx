import { AlertTriangle, ExternalLink, RefreshCw, RotateCcw, X } from "lucide-react";
import { useTranslation } from "react-i18next";
import type { InterruptedApplyRecovery } from "../../lib/api";
import { cn } from "../../lib/utils";
import { Button } from "../ui/button";

function isRestoreFailure(recovery: InterruptedApplyRecovery) {
  return recovery.status === "rollback_failed" || recovery.status === "restore_failed";
}

function isRecoveryFailure(recovery: InterruptedApplyRecovery) {
  return isRestoreFailure(recovery) || recovery.autoReconcileStatus === "failed";
}

export function RecoveryAttentionBanner({
  recoveries,
  busyId,
  recheckFailure,
  developerOptionsEnabled = false,
  onRecheckRecovery,
  onPreviewRecovery,
  onResolveRecovery,
  onOpenCheckpoints,
}: {
  recoveries: InterruptedApplyRecovery[];
  busyId: string;
  recheckFailure?: { id: string; message: string };
  developerOptionsEnabled?: boolean;
  onRecheckRecovery: (recoveryId: string) => void;
  onPreviewRecovery: (recoveryId: string) => void;
  onResolveRecovery: (recoveryId: string) => void;
  onOpenCheckpoints: () => void;
}) {
  const { t, i18n } = useTranslation();
  if (!developerOptionsEnabled) {
    return null;
  }
  const attentionItems = recoveries.filter(
    (item) =>
      item.reminderDismissed !== true
      && (item.needsUserAttention === true || item.blockingWrites === true || isRecoveryFailure(item)),
  );
  if (attentionItems.length === 0) {
    return null;
  }
  const urgent = attentionItems.some(
    recovery => recovery.blockingWrites === true || isRecoveryFailure(recovery),
  );

  return (
    <div
      data-vrcforge-recovery-attention-banner
      className={cn(
        "min-w-0 rounded-md border px-3 py-1.5 text-xs text-foreground",
        urgent ? "border-destructive/30 bg-destructive/10" : "border-warning/30 bg-warning/10",
      )}
    >
      <div className="flex min-w-0 items-center gap-2">
        <div role={urgent ? "alert" : "status"} className={cn(
          "flex min-w-0 items-center gap-2 font-semibold", urgent ? "text-destructive" : "text-warning",
        )}>
          <AlertTriangle className="h-4 w-4 shrink-0" aria-hidden="true" />
          <span>{t("checkpoint.recoveryAttentionTitle", { count: attentionItems.length })}</span>
        </div>
        <Button
          type="button"
          variant="ghost"
          size="xs"
          className="ml-auto shrink-0 text-foreground"
          onClick={onOpenCheckpoints}
        >
          <ExternalLink className="h-3.5 w-3.5" />
          {t("checkpoint.recoveryAttentionOpen")}
        </Button>
      </div>
      <div className="space-y-1">
        {attentionItems.slice(0, 4).map((recovery) => {
          const busy = Boolean(busyId);
          const rechecking = busyId === `recheck:${recovery.id}`;
          const targets = recovery.unverifiedTargets?.length
            ? t("checkpoint.recoveryUnverifiedTargets", { targets: recovery.unverifiedTargets.join(", ") }) : "";
          const createdAt = recovery.createdAt ? new Date(recovery.createdAt) : undefined;
          const scene = recovery.sceneSaveEvidence;
          const sceneSaved = recovery.sceneSaved ?? Boolean(scene?.path && scene.guid);
          const sceneFact = recovery.sceneVerified === true
            ? t(sceneSaved ? "checkpoint.recoverySceneSaveVerified" : "checkpoint.recoverySceneStateVerified")
            : sceneSaved ? t("checkpoint.recoverySceneSaved") : "";
          const status = isRestoreFailure(recovery) ? t("checkpoint.recoveryRestoreFailed")
            : recovery.autoReconcileStatus === "failed" ? t("checkpoint.recoveryObservedFailure")
              : recovery.status === "partial"
                ? t(sceneFact ? "checkpoint.recoveryRecheckIncomplete" : "checkpoint.recoveryStatusPartial")
                : t("checkpoint.recoveryReviewRequired");
          const lastRecheck = recovery.lastRecheck;
          const failureMessage = recheckFailure?.id === recovery.id ? recheckFailure.message : "";
          const recheckDetail = failureMessage ? t("checkpoint.recoveryRecheckFailed")
            : lastRecheck && lastRecheck.status !== "verified"
              ? t(lastRecheck.status === "unavailable"
                ? "checkpoint.recoveryRecheckUnavailable" : "checkpoint.recoveryRecheckIncomplete")
              : "";
          const details = [...new Set([
            recovery.autoReconcileReason, recovery.error, recovery.why,
            failureMessage || (lastRecheck?.status !== "verified" ? lastRecheck?.reason : ""),
          ].filter(Boolean))];
          return (
            <div
              key={recovery.id}
              className="flex flex-wrap items-center gap-x-3 gap-y-1 border-t border-border/70 py-1"
            >
              <div className="min-w-0 flex-1 basis-40">
                <div className="break-words font-medium">
                  {sceneFact || recovery.operationLabel || status}
                </div>
                {sceneFact || recovery.operationLabel ? (
                  <div className={isRecoveryFailure(recovery) ? "text-destructive" : "text-muted-foreground"}>
                    {createdAt && Number.isFinite(createdAt.getTime()) ? (
                      <><time dateTime={recovery.createdAt}>{createdAt.toLocaleString(i18n.resolvedLanguage, { dateStyle: "medium", timeStyle: "short" })}</time>{" · "}</>
                    ) : null}
                    {status}
                  </div>
                ) : null}
                {targets || details.length || scene?.path ? (
                  <details className="mt-0.5 text-muted-foreground">
                    <summary className="w-fit cursor-pointer">{t("checkpoint.recoveryWriteDetails")}</summary>
                    <div className="space-y-0.5 [overflow-wrap:anywhere]">
                      {scene?.path ? <div>{scene.path}</div> : null}
                      {targets ? <div>{targets}</div> : null}
                      {details.map(detail => <div key={detail}>{detail}</div>)}
                    </div>
                  </details>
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
