import { lazy, Suspense } from "react";
import { WorkspacePanelLoadingFallback } from "../../components/ui/workspace-panel-loading";
import { useCheckpointWorkspaceController, type UseCheckpointWorkspaceControllerParams } from "../../hooks/use-checkpoint-workspace-controller";
import { RecoveryAttentionBanner } from "../../components/checkpoints/recovery-attention-banner";

const CheckpointWorkspace = lazy(() =>
  import("../../components/checkpoints/checkpoint-workspace").then((module) => ({ default: module.CheckpointWorkspace })),
);

export function useCheckpointViews({
  developerOptionsEnabled,
  ...scope
}: UseCheckpointWorkspaceControllerParams & { developerOptionsEnabled: boolean }) {
  const {
    checkpoints,
    interruptedRecoveries,
    workspaceRecoveries,
    adjustmentCheckpoints,
    checkpointPreview,
    recoveryPreview,
    adjustmentPreview,
    loadingCheckpoints,
    restoringCheckpointId,
    recoveryBusyId,
    adjustmentBusyId,
    checkpointMessage,
    recoveryMessage,
    recoveryRecheckFailure,
    adjustmentMessage,
    openCheckpoints,
    loadCheckpoints,
    loadInterruptedRecoveries,
    previewCheckpoint,
    restoreCheckpoint,
    previewRecovery,
    recheckRecovery,
    closeRecoveryPreview,
    restoreRecovery,
    exportRecoveryBundle,
    resolveRecovery,
    createAdjustment,
    renameAdjustment,
    previewAdjustment,
    selectAdjustment,
    applyAdjustment,
    overwriteAdjustment,
    removeAdjustment,
  } = useCheckpointWorkspaceController(scope);

  const recoveryNotice = (
    <RecoveryAttentionBanner
      recoveries={workspaceRecoveries}
      busyId={recoveryBusyId}
      recheckFailure={recoveryRecheckFailure}
      developerOptionsEnabled={developerOptionsEnabled}
      onRecheckRecovery={(recoveryId) => void recheckRecovery(recoveryId)}
      onPreviewRecovery={previewRecovery}
      onResolveRecovery={(recoveryId) => void resolveRecovery(recoveryId)}
      onOpenCheckpoints={() => void openCheckpoints()}
    />
  );

  function renderCheckpointWorkspace({ canCreateAdjustment, onManageStorage }: {
    canCreateAdjustment: boolean;
    onManageStorage: () => void;
  }) {
    return (
      <Suspense fallback={<WorkspacePanelLoadingFallback />}>
        <CheckpointWorkspace
          key={scope.activeProjectPath}
          checkpoints={checkpoints}
          interruptedRecoveries={interruptedRecoveries}
          adjustmentCheckpoints={adjustmentCheckpoints}
          selectedProjectPath={scope.activeProjectPath}
          canCreateAdjustment={canCreateAdjustment}
          preview={checkpointPreview}
          recoveryPreview={recoveryPreview}
          adjustmentPreview={adjustmentPreview}
          loading={loadingCheckpoints}
          restoringId={restoringCheckpointId}
          recoveryBusyId={recoveryBusyId}
          adjustmentBusyId={adjustmentBusyId}
          message={checkpointMessage}
          recoveryMessage={recoveryMessage}
          adjustmentMessage={adjustmentMessage}
          developerOptionsEnabled={developerOptionsEnabled}
          onRefresh={() => void loadCheckpoints()}
          onManageStorage={onManageStorage}
          onPreview={previewCheckpoint}
          onRestore={restoreCheckpoint}
          onPreviewRecovery={previewRecovery}
          onCloseRecoveryPreview={closeRecoveryPreview}
          onRestoreRecovery={restoreRecovery}
          onExportRecoveryBundle={exportRecoveryBundle}
          onResolveRecovery={resolveRecovery}
          onCreateAdjustment={createAdjustment}
          onPreviewAdjustment={previewAdjustment}
          onSelectAdjustment={selectAdjustment}
          onApplyAdjustment={applyAdjustment}
          onOverwriteAdjustment={overwriteAdjustment}
          onRenameAdjustment={renameAdjustment}
          onDeleteAdjustment={removeAdjustment}
        />
      </Suspense>
    );
  }

  return { openCheckpoints, loadCheckpoints, loadInterruptedRecoveries, recoveryNotice, renderCheckpointWorkspace };
}
