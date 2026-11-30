import { AlertTriangle, ExternalLink, RotateCcw, X } from "lucide-react";
import { useTranslation } from "react-i18next";
import type { InterruptedApplyRecovery } from "../../lib/api";
import { Button } from "../ui/button";

export function RecoveryAttentionBanner({
  recoveries,
  busyId,
  onPreviewRecovery,
  onResolveRecovery,
  onOpenCheckpoints,
}: {
  recoveries: InterruptedApplyRecovery[];
  busyId: string;
  onPreviewRecovery: (recoveryId: string) => void;
  onResolveRecovery: (recoveryId: string) => void;
  onOpenCheckpoints: () => void;
}) {
  const { t } = useTranslation();
  const attentionItems = recoveries.filter(
    (item) => item.needsUserAttention === true || item.status === "rollback_failed" || item.status === "restore_failed",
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
          const targets = recovery.unverifiedTargets?.length
            ? t("checkpoint.recoveryUnverifiedTargets", { targets: recovery.unverifiedTargets.join(", ") })
            : t("checkpoint.recoveryReviewRequired");
          const detail = (recovery.status === "partial" ? recovery.error : "")
            || recovery.autoReconcileReason || recovery.why || recovery.error || "";
          return (
            <div
              key={recovery.id}
              className="flex flex-wrap items-center gap-2 rounded-md border border-border/70 bg-background/70 px-3 py-1.5 text-xs"
            >
              <div className="min-w-0 flex-1">
                <div className="truncate font-medium">
                  {targets}
                </div>
                {detail ? (
                  <div className="truncate text-muted-foreground">{detail}</div>
                ) : null}
              </div>
              <div className="flex shrink-0 items-center gap-1.5">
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
