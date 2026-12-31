import { Card } from "../ui/card";
import { AlertTriangle, Archive, Check, ChevronDown, Download, Eye, History, Loader2, Pencil, Plus, RefreshCw, RotateCcw, Sparkles, Trash2 } from "lucide-react";
import i18n from "../../i18n";
import { useEffect, useRef, useState } from "react";
import { ActionDialog, type DialogAction } from "../ui/action-dialog";
import { isSceneInMemoryCheckpoint, restorableRecoveryCheckpoint, type AdjustmentCheckpoint, type AgentCheckpoint, type AgentCheckpointPreview, type InterruptedApplyRecovery, type InterruptedApplyRecoveryPreview } from "../../lib/api";
import { isTauriRuntime } from "../../lib/app-runtime";
import { cn } from "../../lib/utils";
import { Badge } from "../ui/badge";
import { Button } from "../ui/button";
import { DataLine } from "../ui/data-line";
import { EmptyState } from "../ui/empty-state";
import { InlineAlert } from "../ui/inline-alert";
import { OutputBlock } from "../ui/output-block";

export type AdjustmentCheckpointPreview = AgentCheckpointPreview & { adjustmentCheckpoint?: AdjustmentCheckpoint };

const CHECKPOINT_WORKSPACE_GRID = {
  gridTemplateColumns: "repeat(auto-fit, minmax(min(100%, 26rem), 1fr))",
};

export function CheckpointWorkspace({
  checkpoints,
  interruptedRecoveries,
  adjustmentCheckpoints,
  selectedProjectPath,
  canCreateAdjustment,
  preview,
  recoveryPreview,
  adjustmentPreview,
  loading,
  restoringId,
  recoveryBusyId,
  adjustmentBusyId,
  message,
  recoveryMessage,
  adjustmentMessage,
  developerOptionsEnabled = false,
  onRefresh,
  onManageStorage,
  onPreview,
  onRestore,
  onPreviewRecovery,
  onCloseRecoveryPreview,
  onRestoreRecovery,
  onExportRecoveryBundle,
  onResolveRecovery,
  onCreateAdjustment,
  onPreviewAdjustment,
  onSelectAdjustment,
  onApplyAdjustment,
  onOverwriteAdjustment,
  onRenameAdjustment,
  onDeleteAdjustment,
}: {
  checkpoints: AgentCheckpoint[];
  interruptedRecoveries: InterruptedApplyRecovery[];
  adjustmentCheckpoints: AdjustmentCheckpoint[];
  selectedProjectPath: string;
  canCreateAdjustment: boolean;
  preview: AgentCheckpointPreview | null;
  recoveryPreview: InterruptedApplyRecoveryPreview | null;
  adjustmentPreview: AdjustmentCheckpointPreview | null;
  loading: boolean;
  restoringId: string;
  recoveryBusyId: string;
  adjustmentBusyId: string;
  message: string;
  recoveryMessage: string;
  adjustmentMessage: string;
  developerOptionsEnabled?: boolean;
  onRefresh: () => void;
  onManageStorage?: () => void;
  onPreview: (checkpointId: string, history?: boolean) => void;
  onRestore: (checkpointId: string, history?: boolean) => void;
  onPreviewRecovery: (recoveryId: string) => void;
  onCloseRecoveryPreview?: () => void;
  onRestoreRecovery: (recoveryId: string) => void;
  onExportRecoveryBundle: (recoveryId: string) => void;
  onResolveRecovery: (recoveryId: string) => void;
  onCreateAdjustment: (kind: "face" | "shader") => void;
  onPreviewAdjustment: (checkpointId: string) => void;
  onSelectAdjustment: (checkpointId: string, slot: "A" | "B") => void;
  onApplyAdjustment: (checkpointId: string) => void;
  onOverwriteAdjustment: (checkpointId: string) => void;
  onRenameAdjustment: (checkpoint: AdjustmentCheckpoint, label: string) => void;
  onDeleteAdjustment: (checkpointId: string) => void;
}) {
  const selectedId = preview?.checkpoint?.id || "";
  const [action, setAction] = useState<DialogAction | null>(null);
  const editingDisabled = !isTauriRuntime() || Boolean(adjustmentBusyId);
  const selectedRecoveryId = recoveryPreview?.recovery?.id || "";
  const recoveryHeading = useRef<HTMLHeadingElement>(null);
  const selectedAdjustmentId = adjustmentPreview?.adjustmentCheckpoint?.id || "";
  const recoveryCheckpointPreview = recoveryPreview?.checkpointPreview || null;
  const restorableRecovery = restorableRecoveryCheckpoint(recoveryPreview);
  const loadingRecoveryPreview = recoveryBusyId.startsWith("preview:");
  useEffect(() => {
    if (selectedRecoveryId) recoveryHeading.current?.focus();
  }, [selectedRecoveryId]);
  return (
    <div className="min-h-0 min-w-0 flex-1 overflow-auto px-6 py-8">
      {action && <ActionDialog action={action} onClose={() => setAction(null)} />}
      <div className="mx-auto grid max-w-6xl items-start gap-6" style={CHECKPOINT_WORKSPACE_GRID}>
        <div className="grid min-w-0 gap-6">
          {developerOptionsEnabled && (interruptedRecoveries.length > 0 || recoveryPreview) ? <Card as="section" className="min-w-0 p-4" data-vrcforge-interrupted-writes>
            <div className="mb-4 flex items-center gap-2">
              <AlertTriangle className="h-4 w-4 shrink-0 text-warning" />
              <div className="truncate text-sm font-semibold">{i18n.t("checkpoint.interruptedWrites")}</div>
              <Badge tone={interruptedRecoveries.length > 0 ? "warn" : "muted"} className="ml-auto shrink-0">
                {interruptedRecoveries.length}
              </Badge>
            </div>
            <div className="max-h-[24vh] space-y-2 overflow-auto pr-1">
              {interruptedRecoveries.length === 0 ? (
                <EmptyState icon={Archive}>
                  {i18n.t("checkpoint.noInterruptedWrites")}
                </EmptyState>
              ) : null}
              {interruptedRecoveries.map((recovery) => {
                const busy =
                  recoveryBusyId === recovery.id ||
                  recoveryBusyId.endsWith(`:${recovery.id}`) ||
                  recoveryBusyId.startsWith(`${recovery.id}:`);
                const status = recovery.status || "unknown";
                const targets = recovery.unverifiedTargets?.length
                  ? i18n.t("checkpoint.recoveryUnverifiedTargets", { targets: recovery.unverifiedTargets.join(", ") })
                  : i18n.t("checkpoint.recoveryReviewRequired");
                return (
                  <div
                    key={recovery.id}
                    className={cn(
                      "grid min-w-0 gap-2 rounded-md border px-3 py-2 text-sm transition-colors",
                      selectedRecoveryId === recovery.id ? "border-primary bg-primary/5" : "border-border",
                    )}
                  >
                    <div className="flex min-w-0 items-center gap-2">
                      <span className="min-w-0 flex-1 truncate font-mono text-xs">{recovery.id}</span>
                      <Badge
                        tone={
                          status === "applying" || status === "pending" || status === "unknown"
                            ? "warn"
                            : status === "rollback_failed" || status === "restore_failed" || status === "needs_recovery" || recovery.needsUserAttention
                              ? "danger"
                              : "muted"
                        }
                        className="h-6 shrink-0"
                      >
                        {status}
                      </Badge>
                      {busy ? <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin text-muted-foreground" /> : null}
                    </div>
                    <div className="truncate text-xs text-muted-foreground">{recovery.operationLabel || recovery.targetTool || "-"}</div>
                    {targets ? <div className="truncate text-xs text-muted-foreground">{targets}</div> : null}
                    {recovery.autoReconcileReason ? (
                      <div className="truncate text-xs text-destructive">{recovery.autoReconcileReason}</div>
                    ) : null}
                    <div className="truncate font-mono text-xs text-muted-foreground">{recovery.checkpointId || "-"}</div>
                    <div className="flex min-w-0 flex-wrap gap-1.5">
                      <Button
                        type="button"
                        variant="outline"
                        size="xs"
                        onClick={() => onPreviewRecovery(recovery.id)}
                        disabled={Boolean(recoveryBusyId)}
                      >
                        <Eye className="h-3.5 w-3.5" />
                        {i18n.t(recovery.checkpointId ? "checkpoint.recoveryViewRestoreImpact" : "checkpoint.recoveryPreview")}
                      </Button>
                      <Button
                        type="button"
                        variant="outline"
                        size="xs"
                        onClick={() => onExportRecoveryBundle(recovery.id)}
                        disabled={Boolean(recoveryBusyId)}
                      >
                        <Download className="h-3.5 w-3.5" />
                      </Button>
                      <Button
                        type="button"
                        variant="ghost"
                        size="xs"
                        aria-label={i18n.t("checkpoint.resolveWrite")}
                        data-app-tooltip={i18n.t("checkpoint.resolveWrite")}
                        onClick={() => setAction({
                          title: i18n.t("checkpoint.resolveWrite"),
                          description: i18n.t("checkpoint.resolveWriteBody", { name: recovery.operationLabel || recovery.targetTool || recovery.id }),
                          confirmLabel: i18n.t("checkpoint.resolveWrite"),
                          onConfirm: () => onResolveRecovery(recovery.id),
                        })}
                        disabled={Boolean(recoveryBusyId)}
                      >
                        <Check className="h-3.5 w-3.5" />
                      </Button>
                    </div>
                  </div>
                );
              })}
            </div>
          </Card> : null}

          <Card as="details" open className="group min-w-0 p-4" data-vrcforge-checkpoint-list>
            <summary className="flex cursor-pointer list-none items-center gap-2 [&::-webkit-details-marker]:hidden">
              <History className="h-4 w-4 shrink-0 text-primary" />
              <div className="truncate text-sm font-semibold" data-app-tooltip={selectedProjectPath || undefined}>
                {i18n.t("checkpoint.checkpoints")}
              </div>
              <Badge tone="muted" className="ml-auto shrink-0">
                {checkpoints.length}
              </Badge>
              <Button
                type="button"
                variant="ghost"
                size="xs"
                onClick={(event) => {
                  event.preventDefault();
                  event.stopPropagation();
                  onRefresh();
                }}
                disabled={loading}
                aria-label={i18n.t("common.refresh")}
              >
                {loading ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <RefreshCw className="h-3.5 w-3.5" />}
              </Button>
              <ChevronDown className="h-4 w-4 shrink-0 text-muted-foreground transition-transform group-open:rotate-180" aria-hidden="true" />
            </summary>
          <section className="mt-4 min-w-0">
            <div className="max-h-[34vh] space-y-2 overflow-auto pr-1">
              {checkpoints.length === 0 ? (
                <EmptyState icon={Archive}>
                  {i18n.t("checkpoint.noCheckpoints")}
                </EmptyState>
              ) : null}
              {checkpoints.map((checkpoint) => (
                <button
                  key={checkpoint.id}
                  type="button"
                  data-app-tooltip={checkpoint.id}
                  aria-pressed={selectedId === checkpoint.id}
                  onClick={() => onPreview(checkpoint.id)}
                  className={cn(
                    "grid w-full min-w-0 gap-1 rounded-md border px-3 py-2 text-left text-sm transition-colors",
                    selectedId === checkpoint.id
                      ? "border-primary bg-primary/5"
                      : "border-border hover:border-primary/40 hover:bg-muted/60",
                  )}
                >
                  <div className="flex min-w-0 items-center gap-2">
                    <span className="min-w-0 flex-1 break-words text-sm font-medium">
                      {checkpointTitle(checkpoint)}
                    </span>
                    <Badge tone={checkpoint.status === "consumed" ? "muted" : checkpoint.ok ? "ok" : "warn"} className="h-6 shrink-0">
                      {checkpointStatus(checkpoint)}
                    </Badge>
                  </div>
                  <div className="flex flex-wrap gap-x-2 gap-y-1 text-xs text-muted-foreground">
                    <span>{formatCheckpointTime(checkpoint.createdAt)}</span>
                    {checkpoint.projectRoot ? (
                      <span className="min-w-0 truncate" data-app-tooltip={checkpoint.projectRoot}>{pathName(checkpoint.projectRoot)}</span>
                    ) : null}
                  </div>
                </button>
              ))}
            </div>
            {onManageStorage ? (
              <Button type="button" variant="ghost" size="sm" className="mt-3 px-2" onClick={onManageStorage}>
                <Archive className="h-3.5 w-3.5" />
                {i18n.t("checkpoint.manageStorage")}
              </Button>
            ) : null}
          </section>
          </Card>

          <Card as="details" className="group min-w-0 p-4">
            <summary className="flex cursor-pointer list-none items-center gap-2 [&::-webkit-details-marker]:hidden">
              <Sparkles className="h-4 w-4 shrink-0 text-primary" />
              <div className="truncate text-sm font-semibold">{i18n.t("checkpoint.adjustmentTimeline")}</div>
              <Badge tone="muted" className="ml-auto shrink-0">
                {adjustmentCheckpoints.length}
              </Badge>
              <ChevronDown className="h-4 w-4 shrink-0 text-muted-foreground transition-transform group-open:rotate-180" aria-hidden="true" />
            </summary>
          <section className="mt-4 min-w-0">
            <div className="mb-3 flex flex-wrap gap-2">
              <Button
                type="button"
                variant="outline"
                size="xs"
                onClick={() => onCreateAdjustment("face")}
                disabled={!canCreateAdjustment || Boolean(adjustmentBusyId) || loading}
              >
                <Plus className="h-3.5 w-3.5" />
                {i18n.t("checkpoint.face")}
              </Button>
              <Button
                type="button"
                variant="outline"
                size="xs"
                onClick={() => onCreateAdjustment("shader")}
                disabled={!canCreateAdjustment || Boolean(adjustmentBusyId) || loading}
              >
                <Plus className="h-3.5 w-3.5" />
                {i18n.t("checkpoint.shader")}
              </Button>
            </div>
            <div className="max-h-[40vh] space-y-2 overflow-auto pr-1">
              {adjustmentCheckpoints.length === 0 ? (
                <EmptyState icon={Archive}>
                  {i18n.t("checkpoint.noAdjustments")}
                </EmptyState>
              ) : null}
              {adjustmentCheckpoints.map((checkpoint) => {
                const slots = checkpoint.selectedSlots || (checkpoint.selectionSlot ? [checkpoint.selectionSlot] : []);
                const slotA = slots.includes("A");
                const slotB = slots.includes("B");
                const busy =
                  adjustmentBusyId === checkpoint.id ||
                  adjustmentBusyId.startsWith(`${checkpoint.id}:`) ||
                  adjustmentBusyId.endsWith(`:${checkpoint.id}`);
                return (
                  <div
                    key={checkpoint.id}
                    className={cn(
                      "grid min-w-0 gap-2 rounded-md border px-3 py-2 text-sm transition-colors",
                      selectedAdjustmentId === checkpoint.id ? "border-primary bg-primary/5" : "border-border",
                    )}
                  >
                    <div className="flex min-w-0 items-center gap-2">
                      <Badge tone={checkpoint.kind === "face" ? "default" : "muted"} className="h-6 shrink-0">
                        {checkpoint.kind}
                      </Badge>
                      <button
                        type="button"
                        className="min-w-0 flex-1 truncate text-left font-medium"
                        onClick={() => onPreviewAdjustment(checkpoint.id)}
                      >
                        {checkpoint.label || checkpoint.id}
                      </button>
                      {busy ? <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin text-muted-foreground" /> : null}
                    </div>
                    <div className="truncate font-mono text-xs text-muted-foreground">{checkpoint.checkpointId || checkpoint.id}</div>
                    <div className="flex min-w-0 flex-wrap gap-1.5">
                      <Button
                        type="button"
                        variant={slotA ? "primary" : "outline"}
                        size="xs"
                        onClick={event => { if (event.nativeEvent.isTrusted) onSelectAdjustment(checkpoint.id, "A"); }}
                        disabled={editingDisabled}
                      >
                        A
                      </Button>
                      <Button
                        type="button"
                        variant={slotB ? "primary" : "outline"}
                        size="xs"
                        onClick={event => { if (event.nativeEvent.isTrusted) onSelectAdjustment(checkpoint.id, "B"); }}
                        disabled={editingDisabled}
                      >
                        B
                      </Button>
                      <Button
                        type="button"
                        variant="outline"
                        size="xs"
                        onClick={() => onPreviewAdjustment(checkpoint.id)}
                        disabled={Boolean(adjustmentBusyId)}
                      >
                        <Eye className="h-3.5 w-3.5" />
                      </Button>
                      <Button
                        type="button"
                        variant="outline"
                        size="xs"
                        onClick={() => onApplyAdjustment(checkpoint.id)}
                        disabled={Boolean(adjustmentBusyId)}
                      >
                        <RotateCcw className="h-3.5 w-3.5" />
                        {i18n.t("checkpoint.apply")}
                      </Button>
                      <Button
                        type="button"
                        variant="outline"
                        size="xs"
                        aria-label={i18n.t("checkpoint.overwrite")}
                        data-app-tooltip={i18n.t("checkpoint.overwrite")}
                        onClick={event => event.nativeEvent.isTrusted && setAction({
                          requireUserGesture: true,
                          title: i18n.t("checkpoint.overwrite"),
                          destructive: true,
                          description: i18n.t("checkpoint.overwriteBody", { name: checkpoint.label || checkpoint.id }),
                          confirmLabel: i18n.t("common.confirm"),
                          onConfirm: () => onOverwriteAdjustment(checkpoint.id),
                        })}
                        disabled={editingDisabled}
                      >
                        <Archive className="h-3.5 w-3.5" />
                      </Button>
                      <Button
                        type="button"
                        variant="ghost"
                        size="xs"
                        aria-label={i18n.t("checkpoint.rename")}
                        data-app-tooltip={i18n.t("checkpoint.rename")}
                        onClick={event => event.nativeEvent.isTrusted && setAction({
                          requireUserGesture: true,
                          title: i18n.t("checkpoint.rename"), initialValue: checkpoint.label || checkpoint.id,
                          confirmLabel: i18n.t("common.save"), onConfirm: label => onRenameAdjustment(checkpoint, label),
                        })}
                        disabled={editingDisabled}
                      >
                        <Pencil className="h-3.5 w-3.5" />
                      </Button>
                      <Button
                        type="button"
                        variant="ghost"
                        size="xs"
                        className="text-destructive"
                        aria-label={i18n.t("checkpoint.deleteAdjustment")}
                        data-app-tooltip={i18n.t("checkpoint.deleteAdjustment")}
                        onClick={event => event.nativeEvent.isTrusted && setAction({
                          requireUserGesture: true,
                          title: i18n.t("checkpoint.deleteAdjustment"),
                          destructive: true,
                          description: checkpoint.label || checkpoint.id,
                          confirmLabel: i18n.t("checkpoint.deleteAdjustment"),
                          onConfirm: () => onDeleteAdjustment(checkpoint.id),
                        })}
                        disabled={editingDisabled}
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </Button>
                    </div>
                  </div>
                );
              })}
            </div>
          </section>
          </Card>
        </div>

        <div className="grid min-w-0 gap-6">
          {developerOptionsEnabled && recoveryPreview ? <Card as="section" className="min-w-0 p-5" data-vrcforge-checkpoint-detail>
            <div className="mb-5 flex items-center gap-2">
              <AlertTriangle className="h-4 w-4 shrink-0 text-warning" />
              <h2 ref={recoveryHeading} tabIndex={-1} className="truncate text-sm font-semibold">
                {i18n.t("checkpoint.recoveryPreview")}
              </h2>
              <Badge tone={recoveryPreview.ok ? "warn" : "danger"} className="ml-auto shrink-0">
                {recoveryPreview.recovery?.status || (recoveryPreview.ok ? i18n.t("connector.ready") : "blocked")}
              </Badge>
            </div>

            <div className="grid gap-4" aria-busy={loadingRecoveryPreview}>
                {loadingRecoveryPreview ? (
                  <div role="status" className="flex items-center gap-2 text-sm text-muted-foreground">
                    <Loader2 aria-hidden="true" className="h-4 w-4 animate-spin" />
                    {i18n.t("checkpoint.recoveryLoadingImpact")}
                  </div>
                ) : restorableRecovery ? (
                  <RecoveryRestoreImpact preview={restorableRecovery} />
                ) : !recoveryBusyId && !recoveryMessage ? (
                  <InlineAlert tone="error">{recoveryPreview.error || recoveryCheckpointPreview?.error || i18n.t("checkpoint.recoveryPreviewFailed")}</InlineAlert>
                ) : null}
                <div className="grid gap-3">
                  <DataLine label={i18n.t("recovery.recovery")} value={recoveryPreview.recovery?.id || "-"} mono />
                  <DataLine label={i18n.t("recovery.target")} value={recoveryPreview.recovery?.targetTool || "-"} />
                  <DataLine label={i18n.t("recovery.checkpoint")} value={recoveryPreview.recovery?.checkpointId || "-"} mono />
                  <DataLine label={i18n.t("subagent.roles.projectIndexReview")} value={recoveryPreview.recovery?.projectRoot || "-"} />
                </div>
                {recoveryMessage ? <div role="status" className="text-sm text-muted-foreground">{recoveryMessage}</div> : null}
                <div className="flex flex-wrap justify-end gap-2">
                  {onCloseRecoveryPreview ? <Button
                    type="button"
                    variant="outline"
                    disabled={Boolean(recoveryBusyId) && !loadingRecoveryPreview}
                    onClick={onCloseRecoveryPreview}
                  >
                    {i18n.t("common.cancel")}
                  </Button> : null}
                  <Button
                    type="button"
                    variant="outline"
                    disabled={!recoveryPreview.recovery?.id || Boolean(recoveryBusyId)}
                    onClick={() => recoveryPreview.recovery?.id && onExportRecoveryBundle(recoveryPreview.recovery.id)}
                  >
                    {recoveryBusyId.startsWith("bundle:") ? <Loader2 className="h-4 w-4 animate-spin" /> : <Download className="h-4 w-4" />}
                    {i18n.t("checkpoint.bundle")}
                  </Button>
                  {restorableRecovery || recoveryBusyId.startsWith("restore:") ? <Button
                    type="button"
                    variant="danger"
                    disabled={!restorableRecovery || !selectedRecoveryId || Boolean(recoveryBusyId)}
                    onClick={() => onRestoreRecovery(selectedRecoveryId)}
                  >
                    {recoveryBusyId.startsWith("restore:") ? (
                      <Loader2 className="h-4 w-4 animate-spin" />
                    ) : (
                      <RotateCcw className="h-4 w-4" />
                    )}
                    {i18n.t(restorableRecovery?.checkpoint?.restoreMode === "history"
                      ? "checkpoint.restoreHistory" : "checkpoint.recoveryConfirmRestore")}
                  </Button> : selectedRecoveryId && !recoveryBusyId ? (
                    <Button type="button" variant="outline" onClick={() => onPreviewRecovery(selectedRecoveryId)}>
                      {i18n.t("checkpoint.recoveryViewRestoreImpact")}
                    </Button>
                  ) : null}
                </div>
            </div>
          </Card> : null}

          {(!developerOptionsEnabled || !recoveryPreview) && preview ? <Card as="section" className="min-w-0 p-5" data-vrcforge-checkpoint-detail>
            <div className="mb-5 flex items-center gap-2">
              <RotateCcw className="h-4 w-4 shrink-0 text-primary" />
              <div className="truncate text-sm font-semibold">{i18n.t("checkpoint.restorePreview")}</div>
              {preview ? (
                <Badge tone={preview.ok ? "ok" : "danger"} className="ml-auto shrink-0">
                  {preview.ok ? i18n.t("connector.ready") : "blocked"}
                </Badge>
              ) : null}
            </div>

            {!preview ? (
              <div className="rounded-md border border-dashed border-border px-4 py-8 text-center text-sm text-muted-foreground">
                {i18n.t("checkpoint.selectCheckpoint")}
              </div>
            ) : (
              <div className="grid gap-4">
                {preview.checkpoint ? (
                  <div>
                    <h2 className="break-words text-base font-semibold">{checkpointTitle(preview.checkpoint)}</h2>
                    {preview.checkpoint.projectRoot ? (
                      <p className="mt-1 break-words text-xs text-muted-foreground" data-app-tooltip={preview.checkpoint.projectRoot}>
                        {i18n.t("recovery.project")} · {pathName(preview.checkpoint.projectRoot)}
                      </p>
                    ) : null}
                  </div>
                ) : null}
                {preview.error ? <InlineAlert tone="error">{preview.error}</InlineAlert> : null}
                <CheckpointScope preview={preview} />
                {preview.conflicts?.length ? (
                  <InlineAlert tone="warning">{i18n.t("checkpoint.keptEdits")} {preview.conflicts.map(item => item.path).join(", ")}</InlineAlert>
                ) : null}
                {preview.checkpoint?.restoreMode === "history" || preview.checkpoint?.manual === true ? (
                  <InlineAlert tone="warning">{i18n.t("checkpoint.historyWarning")}</InlineAlert>
                ) : null}
                {developerOptionsEnabled && preview.checkpoint ? (
                  <details className="min-w-0 border-t border-border pt-2">
                    <summary className="cursor-pointer rounded-sm text-sm text-muted-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">
                      {i18n.t("checkpoint.technicalDetails")}
                    </summary>
                    <div className="mt-3 grid gap-2">
                      <DataLine label={i18n.t("recovery.checkpoint")} value={preview.checkpoint.id} mono />
                      <DataLine label={i18n.t("recovery.target")} value={preview.checkpoint.targetTool || "-"} mono />
                      <DataLine label={i18n.t("recovery.project")} value={preview.checkpoint.projectRoot || "-"} mono />
                      <DataLine label={i18n.t("recovery.gitRef")} value={shortRef(preview.checkpoint.checkpointRef)} mono />
                    </div>
                  </details>
                ) : null}
                {message ? <div className="text-sm text-muted-foreground">{message}</div> : null}
                <div className="flex flex-wrap justify-end gap-2">
                  {preview.checkpoint && (preview.checkpoint.restoreMode === "operation" || preview.errorCode === "checkpoint_ownership_unknown") ? (
                    <Button type="button" disabled={loading || Boolean(restoringId)}
                      onClick={() => preview.checkpoint && onPreview(preview.checkpoint.id, true)}>
                      {i18n.t("checkpoint.previewHistory")}
                    </Button>
                  ) : null}
                  <Button
                    type="button"
                    variant="danger"
                    disabled={loading || !preview.ok || !preview.checkpoint?.id || Boolean(restoringId)}
                    onClick={() => preview.checkpoint?.id && onRestore(preview.checkpoint.id, preview.checkpoint.restoreMode === "history")}
                  >
                    {restoringId ? <Loader2 className="h-4 w-4 animate-spin" /> : <RotateCcw className="h-4 w-4" />}
                    {i18n.t(
                      isSceneInMemoryCheckpoint(preview.checkpoint, preview) || preview.checkpoint?.restoreMode === "operation"
                        ? "checkpoint.undoOperation"
                        : preview.checkpoint?.restoreMode === "history"
                          ? "checkpoint.restoreHistory"
                          : "checkpoint.restore",
                    )}
                  </Button>
                </div>
              </div>
            )}
          </Card> : null}

          {!recoveryPreview && !preview && adjustmentPreview ? <Card as="section" className="min-w-0 p-5" data-vrcforge-checkpoint-detail>
            <div className="mb-5 flex items-center gap-2">
              <Sparkles className="h-4 w-4 shrink-0 text-primary" />
              <div className="truncate text-sm font-semibold">{i18n.t("checkpoint.adjustmentPreview")}</div>
              {adjustmentPreview ? (
                <Badge tone={adjustmentPreview.ok ? "ok" : "danger"} className="ml-auto shrink-0">
                  {adjustmentPreview.ok ? i18n.t("connector.ready") : "blocked"}
                </Badge>
              ) : null}
            </div>

            {!adjustmentPreview ? (
              <div className="rounded-md border border-dashed border-border px-4 py-8 text-center text-sm text-muted-foreground">
                {i18n.t("checkpoint.selectFaceShader")}
              </div>
            ) : (
              <div className="grid gap-4">
                <CheckpointScope preview={adjustmentPreview} />
                {adjustmentPreview.checkpoint?.restoreMode === "history" ? (
                  <InlineAlert tone="warning">{i18n.t("checkpoint.historyWarning")}</InlineAlert>
                ) : null}
                <div className="grid gap-3">
                  <DataLine label="Adjustment" value={adjustmentPreview.adjustmentCheckpoint?.label || "-"} />
                  <DataLine label="Kind" value={adjustmentPreview.adjustmentCheckpoint?.kind || "-"} />
                  <DataLine label={i18n.t("recovery.checkpoint")} value={adjustmentPreview.checkpoint?.id || "-"} mono />
                  <DataLine label={i18n.t("subagent.roles.projectIndexReview")} value={adjustmentPreview.checkpoint?.projectRoot || "-"} />
                  <DataLine label={i18n.t("recovery.gitRef")} value={shortRef(adjustmentPreview.checkpoint?.checkpointRef)} mono />
                  {adjustmentPreview.error ? <DataLine label={i18n.t("doctor.error")} value={adjustmentPreview.error} /> : null}
                </div>
                {adjustmentMessage ? <div className="text-sm text-muted-foreground">{adjustmentMessage}</div> : null}
                <div className="flex justify-end">
                  <Button
                    type="button"
                    variant="danger"
                    disabled={!adjustmentPreview.ok || !adjustmentPreview.adjustmentCheckpoint?.id || Boolean(adjustmentBusyId)}
                    onClick={() =>
                      adjustmentPreview.adjustmentCheckpoint?.id && onApplyAdjustment(adjustmentPreview.adjustmentCheckpoint.id)
                    }
                  >
                    {adjustmentBusyId.startsWith("apply:") ? (
                      <Loader2 className="h-4 w-4 animate-spin" />
                    ) : (
                      <RotateCcw className="h-4 w-4" />
                    )}
                    {i18n.t("checkpoint.apply")}
                  </Button>
                </div>
              </div>
            )}
          </Card> : null}
          {!recoveryPreview && !preview && !adjustmentPreview ? (
            <EmptyState icon={History} data-vrcforge-checkpoint-detail>
              <h2 className="font-semibold text-foreground">{i18n.t("checkpoint.restorePreview")}</h2>
              <p className="mt-1">{i18n.t("checkpoint.previewGuide")}</p>
            </EmptyState>
          ) : null}
        </div>
      </div>
    </div>
  );
}


function CheckpointScope({ preview }: { preview: AgentCheckpointPreview }) {
  if (isSceneInMemoryCheckpoint(preview.checkpoint, preview)) {
    const scene = preview.scenePath || preview.checkpoint?.scenePath || "";
    return (
      <div className="grid gap-3">
        <InlineAlert tone="info">
          {i18n.t("checkpoint.recoveryInMemory", { scene })}
        </InlineAlert>
        {preview.note ? <div className="text-sm text-muted-foreground">{preview.note}</div> : null}
      </div>
    );
  }
  const changed = preview.changedFiles;
  const working = preview.workingTreeStatus;
  const skippedFiles = preview.checkpoint?.restoreMode === "operation"
    ? preview.afterStateSkippedFiles || preview.checkpoint.afterStateSkippedFiles
    : undefined;
  return (
    <div className="grid gap-3">
      {skippedFiles?.length ? <OutputBlock label={i18n.t("checkpoint.afterStateSkippedFilesLabel", { count: skippedFiles.length })} value={skippedFiles.join("\n")} /> : null}
      {changed ? <OutputBlock label={`${i18n.t("checkpoint.changedFiles")} (${changed.length})`} value={changed.join("\n")} /> : null}
      {working ? (
        <details className="min-w-0">
          <summary className="cursor-pointer rounded-sm text-sm text-muted-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">
            {i18n.t("checkpoint.workingTree")} ({working.length})
          </summary>
          <div className="mt-2">
            <OutputBlock label={i18n.t("checkpoint.workingTree")} value={working.join("\n")} />
          </div>
        </details>
      ) : null}
    </div>
  );
}

function RecoveryRestoreImpact({ preview }: { preview: AgentCheckpointPreview }) {
  const checkpoint = preview.checkpoint;
  if (isSceneInMemoryCheckpoint(checkpoint, preview)) {
    return <InlineAlert tone="info">
      {i18n.t("checkpoint.recoveryInMemory", { scene: preview.scenePath || checkpoint?.scenePath || "" })}
    </InlineAlert>;
  }
  const roots = checkpoint?.pathspecs || checkpoint?.checkpointScope?.pathspecs || [];
  const fullArchive = checkpoint?.strategy === "archive" && !checkpoint.restoreMode && roots.length > 0
    && !checkpoint.archiveFiles?.length && !checkpoint.archiveAbsentFiles
    && checkpoint.checkpointScope?.kind !== "unity_project_asset_footprint";
  const scopedFiles = (checkpoint?.archiveFiles?.length || 0) + (checkpoint?.archiveAbsentFiles?.length || 0);
  const changes = preview.changedFiles || [];
  const groups = [
    { prefix: "A", label: "checkpoint.recoveryWillDelete", danger: true },
    { prefix: "M", label: "checkpoint.recoveryWillReplace" },
    { prefix: "D", label: "checkpoint.recoveryWillRecreate" },
  ];
  const archive = checkpoint?.strategy === "archive";
  return (
    <div className="grid min-w-0 gap-3" data-vrcforge-recovery-restore-impact>
      {checkpoint?.restoreMode === "history" ? (
        <InlineAlert tone="warning">{i18n.t("checkpoint.historyWarning")}</InlineAlert>
      ) : null}
      {fullArchive ? <InlineAlert tone="warning">
        {i18n.t("checkpoint.recoveryFullArchiveWarning", { scope: roots.join(", ") })}
      </InlineAlert> : scopedFiles ? <DataLine label={i18n.t("checkpoint.recoveryRestoreScope")}
        value={i18n.t("checkpoint.recoveryExactScope", { count: scopedFiles })} /> : roots.length ? (
        <DataLine label={i18n.t("checkpoint.recoveryRestoreScope")} value={roots.join(", ")} />
      ) : null}
      {archive ? groups.map(({ prefix, label, danger }) => {
        const paths = changes.filter(change => change.startsWith(`${prefix}\t`)).map(change => change.slice(2));
        return paths.length ? <OutputBlock key={prefix} label={i18n.t(label, { count: paths.length })}
          value={paths.join("\n")} danger={danger} /> : null;
      }) : <CheckpointScope preview={preview} />}
      {archive && changes.length === 0 ? (
        <div className="text-sm text-muted-foreground">{i18n.t("checkpoint.recoveryNoFileChanges")}</div>
      ) : null}
    </div>
  );
}

function pathName(path: string) {
  return path.split(/[\\/]/).filter(Boolean).at(-1) || path;
}

function checkpointTitle(checkpoint: AgentCheckpoint) {
  const tool = checkpoint.targetTool?.replace(/^(?:vrcforge_|unity_)+/, "");
  const action = tool ? i18n.t(`checkpoint.operation.${tool}`, { defaultValue: tool.replace(/_/g, " ") }) : i18n.t("recovery.checkpoint");
  const assets = checkpoint.archiveFiles?.filter((file) => !file.endsWith(".meta"));
  return assets?.length === 1 ? `${action} · ${pathName(assets[0])}` : action;
}

function checkpointStatus(checkpoint: AgentCheckpoint) {
  if (checkpoint.status === "ready") return i18n.t("doctor.ready");
  if (checkpoint.status === "consumed") return i18n.t("checkpoint.consumed");
  if (checkpoint.status === "failed") return i18n.t("checkpoint.failed");
  if (checkpoint.status === "unavailable") return i18n.t("common.unavailable");
  return checkpoint.status || i18n.t(checkpoint.ok ? "doctor.ready" : "common.unavailable");
}

function shortRef(ref?: string) {
  return ref ? ref.slice(0, 12) : "-";
}

function formatCheckpointTime(value?: string) {
  if (!value) {
    return "-";
  }
  const time = new Date(value);
  if (Number.isNaN(time.getTime())) {
    return value;
  }
  return time.toLocaleString(i18n.resolvedLanguage, { dateStyle: "medium", timeStyle: "medium" });
}
