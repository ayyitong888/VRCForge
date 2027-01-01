import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import type { ActiveView } from "../lib/app-view";
import { normalizeProjectPathKey } from "../lib/project-path";
import {
  applyAdjustmentCheckpoint,
  createAdjustmentCheckpoint,
  deleteAdjustmentCheckpoint,
  exportInterruptedApplyIncidentBundle,
  fetchAdjustmentCheckpoints,
  fetchCheckpoints,
  fetchInterruptedApplyRecoveries,
  formatSceneSkipReasons,
  isSceneInMemoryCheckpoint,
  overwriteAdjustmentCheckpoint,
  previewAdjustmentCheckpoint,
  previewInterruptedApplyRecovery,
  previewRestoreCheckpoint,
  recheckInterruptedApplyRecovery,
  requestRestoreCheckpoint,
  requestRestoreInterruptedApplyRecovery,
  restorableRecoveryCheckpoint,
  resolveInterruptedApplyRecovery,
  selectAdjustmentCheckpoint,
  updateAdjustmentCheckpoint,
} from "../lib/api";
import type {
  AdjustmentCheckpoint,
  AgentCheckpoint,
  AgentCheckpointPreview,
  InterruptedApplyRecovery,
  InterruptedApplyRecoveryPreview,
} from "../lib/api";

type AdjustmentCheckpointPreview = AgentCheckpointPreview & { adjustmentCheckpoint?: AdjustmentCheckpoint };

type PendingPreview = { kind: "checkpoint" | "recovery" | "adjustment"; id: string };

export type UseCheckpointWorkspaceControllerParams = {
  endpoint: string;
  runtimeConnected: boolean;
  activeView: ActiveView;
  activeProjectPath: string;
  setActiveView: (view: ActiveView) => void;
  startRuntime: () => Promise<string | null>;
  refresh: (target?: string) => Promise<void>;
  setError: (message: string) => void;
};

export function useCheckpointWorkspaceController({
  endpoint,
  runtimeConnected,
  activeView,
  activeProjectPath,
  setActiveView,
  startRuntime,
  refresh,
  setError,
}: UseCheckpointWorkspaceControllerParams) {
  const { t } = useTranslation();
  const [checkpoints, setCheckpoints] = useState<AgentCheckpoint[]>([]);
  const [interruptedRecoveries, setInterruptedRecoveries] = useState<InterruptedApplyRecovery[]>([]);
  const [adjustmentCheckpoints, setAdjustmentCheckpoints] = useState<AdjustmentCheckpoint[]>([]);
  const [checkpointPreview, setCheckpointPreview] = useState<AgentCheckpointPreview | null>(null);
  const [recoveryPreview, setRecoveryPreview] = useState<InterruptedApplyRecoveryPreview | null>(null);
  const [adjustmentPreview, setAdjustmentPreview] = useState<AdjustmentCheckpointPreview | null>(null);
  const [loadingCheckpoints, setLoadingCheckpoints] = useState(false);
  const [restoringCheckpointId, setRestoringCheckpointId] = useState("");
  const [recoveryActionId, setRecoveryActionId] = useState("");
  const [pendingPreview, setPendingPreview] = useState<PendingPreview>();
  const recoveryBusyId = recoveryActionId || (pendingPreview?.kind === "recovery" ? `preview:${pendingPreview.id}` : "");
  const [adjustmentBusyId, setAdjustmentBusyId] = useState("");
  const [checkpointMessage, setCheckpointMessage] = useState("");
  const [recoveryMessage, setRecoveryMessage] = useState("");
  const [recoveryRecheckFailure, setRecoveryRecheckFailure] = useState<{ id: string; message: string }>();
  const [adjustmentMessage, setAdjustmentMessage] = useState("");
  const projectScope = normalizeProjectPathKey(activeProjectPath);
  const scope = JSON.stringify([endpoint, projectScope]);
  const [displayedScope, setDisplayedScope] = useState(scope);
  const scopeRef = useRef<{ key: string; previews: Map<string, Promise<AgentCheckpointPreview>> } | null>(null);
  const checkpointLoadVersion = useRef(0);
  const recoveryLoadVersion = useRef(0);
  const recoveryActionVersion = useRef(0);
  const previewRequest = useRef<AbortController | null>(null);
  if (scopeRef.current?.key !== scope) scopeRef.current = { key: scope, previews: new Map() };
  const requestScope = scopeRef.current;
  const inScope = () => scopeRef.current === requestScope;

  if (displayedScope !== scope) {
    setDisplayedScope(scope);
    setPendingPreview(undefined);
    setCheckpoints([]);
    setInterruptedRecoveries([]);
    setAdjustmentCheckpoints([]);
    setCheckpointPreview(null);
    setRecoveryPreview(null);
    setRecoveryActionId("");
    setAdjustmentPreview(null);
    setLoadingCheckpoints(activeView === "checkpoints" && runtimeConnected);
    setCheckpointMessage("");
    setRecoveryMessage("");
    setRecoveryRecheckFailure(undefined);
    setAdjustmentMessage("");
  }

  useEffect(() => {
    if (!runtimeConnected || !endpoint) {
      return;
    }
    void loadInterruptedRecoveries(endpoint);
  }, [runtimeConnected, endpoint, activeProjectPath]);

  useEffect(() => {
    if (activeView === "checkpoints" && runtimeConnected) {
      void loadCheckpoints();
    }
  }, [activeView, runtimeConnected, endpoint, activeProjectPath]);

  useEffect(() => {
    if (activeView !== "checkpoints") closeRecoveryPreview();
  }, [activeView]);

  useEffect(() => () => previewRequest.current?.abort(), [scope]);

  function applyInterruptedRecoveriesSnapshot(nextRecoveries: InterruptedApplyRecovery[]) {
    setInterruptedRecoveries(Array.isArray(nextRecoveries) ? nextRecoveries : []);
    setRecoveryPreview((current) => current?.recovery?.id && !nextRecoveries.some((item) => item.id === current.recovery?.id) ? null : current);
  }

  async function loadInterruptedRecoveries(target = endpoint) {
    if (!inScope() || !runtimeConnected || !target) {
      return;
    }
    const version = ++recoveryLoadVersion.current;
    try {
      const payload = await fetchInterruptedApplyRecoveries(target, {
        projectRoot: activeProjectPath || undefined,
      });
      if (inScope() && version === recoveryLoadVersion.current) {
        applyInterruptedRecoveriesSnapshot(payload.recoveries || []);
      }
    } catch {
      // Transient recovery-list polling failures stay non-fatal.
    }
  }

  async function openCheckpoints() {
    setActiveView("checkpoints");
  }

  async function loadCheckpoints(target = endpoint) {
    if (!inScope()) return;
    const version = ++checkpointLoadVersion.current;
    const isCurrent = () => inScope() && version === checkpointLoadVersion.current;
    setLoadingCheckpoints(true);
    try {
      let targetEndpoint = target;
      if (!runtimeConnected) {
        const readyEndpoint = await startRuntime();
        if (!readyEndpoint) {
          return;
        }
        targetEndpoint = readyEndpoint;
      }
      if (!isCurrent()) return;
      const [checkpointResult, adjustmentResult] = await Promise.allSettled([
        fetchCheckpoints(targetEndpoint, activeProjectPath || undefined),
        fetchAdjustmentCheckpoints(targetEndpoint, { projectRoot: activeProjectPath || undefined }),
        loadInterruptedRecoveries(targetEndpoint),
      ]);
      if (!isCurrent()) return;
      if (adjustmentResult.status === "fulfilled") {
        const nextCheckpoints = adjustmentResult.value.checkpoints || [];
        setAdjustmentCheckpoints(nextCheckpoints);
        setAdjustmentPreview((current) => current?.adjustmentCheckpoint?.id && !nextCheckpoints.some((item) => item.id === current.adjustmentCheckpoint?.id) ? null : current);
      }
      if (checkpointResult.status === "rejected") throw checkpointResult.reason;
      const nextCheckpoints = checkpointResult.value.checkpoints || [];
      setCheckpoints(nextCheckpoints);
      setCheckpointPreview((current) => current?.checkpoint?.id && !nextCheckpoints.some((item) => item.id === current.checkpoint?.id) ? null : current);
    } catch (cause) {
      if (isCurrent()) setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      if (isCurrent()) setLoadingCheckpoints(false);
    }
  }

  // All three lists share one detail pane. A late reply may populate the cache,
  // but must never replace the user's newer selection or its busy state.
  function beginPreview(kind: PendingPreview["kind"], id: string) {
    previewRequest.current?.abort();
    const controller = new AbortController();
    previewRequest.current = controller;
    setPendingPreview({ kind, id });
    setCheckpointPreview(null);
    setAdjustmentPreview(null);
    setRecoveryPreview(null);
    const isCurrent = () => inScope() && !controller.signal.aborted;
    return {
      signal: controller.signal,
      isCurrent,
      finish() {
        if (isCurrent()) {
          previewRequest.current = null;
          setPendingPreview(undefined);
        }
      },
    };
  }

  async function previewCheckpoint(checkpointId: string, history = false) {
    const preview = beginPreview("checkpoint", checkpointId);
    setCheckpointMessage("");
    let pending = history ? undefined : requestScope.previews.get(checkpointId);
    try {
      if (!pending) {
        pending = previewRestoreCheckpoint(endpoint, checkpointId, history);
        if (!history) requestScope.previews.set(checkpointId, pending);
      }
      const resolvedPayload = await pending;
      if (!preview.isCurrent()) return;
      setCheckpointPreview(resolvedPayload);
      if (!resolvedPayload.ok) {
        setCheckpointMessage(resolvedPayload.error || "Checkpoint preview unavailable; the checkpoint metadata is incomplete.");
      }
    } catch (cause) {
      if (!history && requestScope.previews.get(checkpointId) === pending) requestScope.previews.delete(checkpointId);
      if (preview.isCurrent()) setCheckpointMessage(cause instanceof Error ? cause.message : String(cause));
    } finally {
      preview.finish();
    }
  }

  async function restoreCheckpoint(checkpointId: string, history = false) {
    setRestoringCheckpointId(checkpointId);
    setCheckpointMessage("");
    setError("");
    try {
      const payload = await requestRestoreCheckpoint(endpoint, checkpointId, history);
      requestScope.previews.delete(checkpointId);
      const details = payload.result || payload;
      const previewCheckpoint = checkpointPreview?.checkpoint?.id === checkpointId ? checkpointPreview.checkpoint : undefined;
      const sceneInMemory = !history && (
        isSceneInMemoryCheckpoint(previewCheckpoint, details)
        || isSceneInMemoryCheckpoint(previewCheckpoint, payload)
        || isSceneInMemoryCheckpoint(previewCheckpoint, checkpointPreview)
      );
      if (payload.status === "pending" || payload.status === "pending_approval") {
        setCheckpointMessage(t("checkpoint.restorePending"));
      } else if (details.partialRestore || payload.partialRestore || details.status === "partial" || payload.status === "partial") {
        const rawNext = details.next ?? payload.next;
        const next = typeof rawNext === "string" ? rawNext : rawNext?.instruction;
        setCheckpointMessage([t("checkpoint.restorePartial"), details.what || payload.what, details.why || payload.why, next].filter(Boolean).join(" "));
      } else if (sceneInMemory && (!payload.ok || details.restored === false || details.errorCode === "scene_undo_changed_nothing")) {
        if (details.errorCode === "scene_undo_changed_nothing" || payload.errorCode === "scene_undo_changed_nothing") {
          const skipped = details.skippedCount ?? details.skippedUserEdits?.length ?? payload.skippedCount ?? payload.skippedUserEdits?.length ?? 0;
          const reasons = formatSceneSkipReasons(details.skippedUserEdits ?? payload.skippedUserEdits) || details.reason || payload.reason || "";
          setCheckpointMessage(details.error || payload.error || t("checkpoint.sceneUndoChangedNothing", { skipped, reasons }));
        } else {
          setCheckpointMessage(payload.error || details.error || t("checkpoint.restoreFailed"));
        }
      } else if (payload.ok && sceneInMemory) {
        const reverted = details.revertedCount ?? payload.revertedCount ?? 0;
        const skipped = details.skippedCount ?? details.skippedUserEdits?.length ?? payload.skippedCount ?? payload.skippedUserEdits?.length ?? 0;
        const reasons = formatSceneSkipReasons(details.skippedUserEdits ?? payload.skippedUserEdits);
        if (skipped > 0 || details.status === "rolled_back_with_skips" || payload.status === "rolled_back_with_skips") {
          setCheckpointMessage(t("checkpoint.sceneUndoWithSkips", { reverted, skipped, reasons }));
        } else {
          setCheckpointMessage(t("checkpoint.sceneUndoCompleted"));
        }
      } else if (payload.ok) {
        const operationUndo = !history && previewCheckpoint?.restoreMode === "operation";
        const skippedFiles = operationUndo ? (payload.afterStateSkippedFiles || payload.result?.afterStateSkippedFiles || []) : [];
        const hasSafetyBackup = Boolean(payload.restoreSafetyCheckpointId?.trim() || payload.safetyBackup?.id?.trim()
          || payload.result?.restoreSafetyCheckpointId?.trim() || payload.result?.safetyBackup?.id?.trim());
        setCheckpointMessage([
          t(operationUndo ? "checkpoint.undoCompleted" : "checkpoint.restoreCompleted"),
          operationUndo && hasSafetyBackup ? t("checkpoint.undoCanBeUndone") : undefined,
          skippedFiles.length ? t("checkpoint.afterStateSkippedFiles", { files: skippedFiles.join(", ") }) : undefined,
        ].filter(Boolean).join(" "));
      } else {
        setCheckpointMessage(payload.error || details.error || t("checkpoint.restoreFailed"));
      }
      await refresh();
      await loadCheckpoints();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setRestoringCheckpointId("");
    }
  }

  function closeRecoveryPreview() {
    previewRequest.current?.abort();
    previewRequest.current = null;
    setRecoveryPreview(null);
    setRecoveryMessage("");
    setPendingPreview(undefined);
  }

  async function previewRecovery(recoveryId: string) {
    const { signal, isCurrent, finish } = beginPreview("recovery", recoveryId);
    const recovery = interruptedRecoveries.find(item => item.id === recoveryId) || { id: recoveryId };
    setActiveView("checkpoints");
    setRecoveryPreview({ ok: false, recovery });
    setRecoveryMessage("");
    setError("");
    try {
      const payload = await previewInterruptedApplyRecovery(endpoint, recoveryId, signal);
      if (!isCurrent()) return;
      setRecoveryPreview(payload.recovery?.id === recoveryId
        ? payload
        : { ok: false, recovery, error: payload.error || t("checkpoint.recoveryPreviewFailed") });
    } catch (cause) {
      if (isCurrent()) setRecoveryPreview({ ok: false, recovery, error: cause instanceof Error ? cause.message : String(cause) });
    } finally {
      finish();
    }
  }

  async function recheckRecovery(recoveryId: string) {
    if (!inScope() || recoveryBusyId) return;
    setRecoveryRecheckFailure(undefined);
    setRecoveryActionId(`recheck:${recoveryId}`);
    try {
      const payload = await recheckInterruptedApplyRecovery(endpoint, recoveryId);
      if (!inScope()) return;
      if (!payload.ok || !payload.recheck) {
        setRecoveryRecheckFailure({ id: recoveryId, message: payload.error || t("checkpoint.recoveryRecheckFailed") });
        return;
      }
      const { settled, recheck, recovery } = payload;
      setInterruptedRecoveries((items) => settled
        ? items.filter((item) => item.id !== recoveryId)
        : items.map((item) => item.id === recoveryId
          ? { ...item, ...(recovery?.id === recoveryId ? recovery : {}), lastRecheck: recheck }
          : item));
      if (settled) {
        setRecoveryPreview((current) => current?.recovery?.id === recoveryId ? null : current);
      }
      await loadInterruptedRecoveries();
    } catch (cause) {
      if (inScope()) {
        setRecoveryRecheckFailure({ id: recoveryId, message: cause instanceof Error ? cause.message : t("checkpoint.recoveryRecheckFailed") });
      }
    } finally {
      if (inScope()) setRecoveryActionId("");
    }
  }

  async function restoreRecovery(recoveryId: string) {
    if (activeView !== "checkpoints" || recoveryBusyId || recoveryPreview?.recovery?.id !== recoveryId
      || !restorableRecoveryCheckpoint(recoveryPreview)) return;
    setRecoveryPreview({ ...recoveryPreview, checkpointPreview: undefined });
    setRecoveryActionId(`restore:${recoveryId}`);
    setRecoveryMessage("");
    setError("");
    try {
      const payload = await requestRestoreInterruptedApplyRecovery(endpoint, recoveryId);
      if (!inScope()) return;
      if (payload.status === "pending" || payload.status === "pending_approval") {
        setRecoveryMessage(t("checkpoint.recoveryRestorePending"));
      } else if (payload.partialRestore || payload.status === "partial") {
        const next = typeof payload.next === "string" ? payload.next : payload.next?.instruction;
        setRecoveryMessage([t("checkpoint.recoveryRestorePartial"), payload.what, payload.why, next].filter(Boolean).join(" "));
      } else if (payload.ok) {
        setRecoveryMessage(t("checkpoint.recoveryRestoreCompleted"));
      } else {
        setRecoveryMessage(String(payload.error || t("checkpoint.recoveryRestoreFailed")));
      }
      await refresh();
      await loadCheckpoints();
    } catch (cause) {
      if (inScope()) setRecoveryMessage(cause instanceof Error ? cause.message : String(cause));
    } finally {
      if (inScope()) setRecoveryActionId("");
    }
  }

  async function exportRecoveryBundle(recoveryId: string) {
    if (!inScope() || recoveryBusyId) return;
    const version = ++recoveryActionVersion.current;
    const isCurrent = () => inScope() && version === recoveryActionVersion.current;
    setRecoveryActionId(`bundle:${recoveryId}`);
    setRecoveryMessage("");
    setError("");
    try {
      const payload = await exportInterruptedApplyIncidentBundle(endpoint, recoveryId);
      if (!isCurrent()) return;
      if (payload.ok) {
        setRecoveryMessage(`Incident bundle exported: ${payload.bundlePath || payload.path || "-"}`);
      } else {
        setRecoveryMessage(String(payload.error || "Incident bundle export failed."));
      }
    } catch (cause) {
      if (isCurrent()) setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      if (isCurrent()) setRecoveryActionId("");
    }
  }

  async function resolveRecovery(recoveryId: string) {
    if (!inScope() || recoveryBusyId) return;
    const version = ++recoveryActionVersion.current;
    const isCurrent = () => inScope() && version === recoveryActionVersion.current;
    setRecoveryActionId(`resolve:${recoveryId}`);
    setRecoveryMessage("");
    setError("");
    try {
      const payload = await resolveInterruptedApplyRecovery(endpoint, recoveryId, {
        preview: false,
        note: "Dismissed from the desktop reminder.",
      });
      if (!isCurrent()) return;
      if (payload.status === "pending" || payload.status === "pending_approval") {
        setRecoveryMessage(t("checkpoint.recoveryResolvePending"));
        await refresh();
      } else if (payload.dismissed || payload.ok) {
        setInterruptedRecoveries((items) =>
          items.map((item) =>
            item.id === recoveryId
              ? {
                  ...item,
                  ...(payload.recovery?.id === recoveryId ? payload.recovery : {}),
                  needsUserAttention: false,
                  reminderDismissed: true,
                }
              : item,
          ),
        );
        setRecoveryMessage(t("checkpoint.recoveryResolved"));
      } else {
        setRecoveryMessage(String(payload.error || t("checkpoint.recoveryResolveFailed")));
      }
      if (!isCurrent()) return;
      await loadInterruptedRecoveries();
      if (isCurrent() && activeView === "checkpoints") {
        await loadCheckpoints();
      }
    } catch (cause) {
      if (isCurrent()) setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      if (isCurrent()) setRecoveryActionId("");
    }
  }

  async function createAdjustment(kind: "face" | "shader") {
    if (!activeProjectPath || !inScope()) return;
    setAdjustmentBusyId(`create:${kind}`);
    setAdjustmentMessage("");
    setError("");
    try {
      let targetEndpoint = endpoint;
      if (!runtimeConnected) {
        const readyEndpoint = await startRuntime();
        if (!readyEndpoint) {
          return;
        }
        targetEndpoint = readyEndpoint;
      }
      if (!inScope()) return;
      const payload = await createAdjustmentCheckpoint(targetEndpoint, {
        kind,
        projectRoot: activeProjectPath,
        label: kind === "face" ? "Face adjustment" : "Shader adjustment",
      });
      if (!inScope()) return;
      setAdjustmentMessage(`${kind === "face" ? t("checkpoint.face") : t("checkpoint.shader")} checkpoint created.`);
      setAdjustmentPreview(payload.baseCheckpoint ? { ok: true, checkpoint: payload.baseCheckpoint, adjustmentCheckpoint: payload.checkpoint } : null);
      await loadCheckpoints(targetEndpoint);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setAdjustmentBusyId("");
    }
  }

  async function renameAdjustment(checkpoint: AdjustmentCheckpoint, nextLabel: string) {
    const currentLabel = checkpoint.label || checkpoint.id;
    if (nextLabel.trim() === currentLabel) {
      return;
    }
    setAdjustmentBusyId(checkpoint.id);
    setAdjustmentMessage("");
    setError("");
    try {
      const payload = await updateAdjustmentCheckpoint(endpoint, checkpoint.id, { label: nextLabel.trim() });
      setAdjustmentMessage("Adjustment checkpoint updated.");
      setAdjustmentPreview((previous) =>
        previous?.adjustmentCheckpoint?.id === checkpoint.id
          ? { ...previous, adjustmentCheckpoint: payload.checkpoint }
          : previous,
      );
      await loadCheckpoints();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setAdjustmentBusyId("");
    }
  }

  async function previewAdjustment(checkpointId: string) {
    const preview = beginPreview("adjustment", checkpointId);
    setAdjustmentMessage("");
    setError("");
    try {
      const payload = await previewAdjustmentCheckpoint(endpoint, checkpointId);
      if (!preview.isCurrent()) return;
      setAdjustmentPreview(payload);
      if (!payload.ok) {
        setError(payload.error || "Adjustment preview failed.");
      }
    } catch (cause) {
      if (preview.isCurrent()) setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      preview.finish();
    }
  }

  async function selectAdjustment(checkpointId: string, slot: "A" | "B") {
    setAdjustmentBusyId(`${checkpointId}:${slot}`);
    setAdjustmentMessage("");
    setError("");
    try {
      const payload = await selectAdjustmentCheckpoint(endpoint, checkpointId, { slot });
      setAdjustmentMessage(`Selected ${slot}.`);
      setAdjustmentPreview((previous) =>
        previous?.adjustmentCheckpoint?.id === checkpointId
          ? { ...previous, adjustmentCheckpoint: payload.checkpoint }
          : previous,
      );
      await loadCheckpoints();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setAdjustmentBusyId("");
    }
  }

  async function applyAdjustment(checkpointId: string) {
    setAdjustmentBusyId(`apply:${checkpointId}`);
    setAdjustmentMessage("");
    setError("");
    try {
      const payload = await applyAdjustmentCheckpoint(endpoint, checkpointId);
      if (payload.status === "pending" || payload.status === "pending_approval") {
        setAdjustmentMessage("Apply approval is pending.");
      } else if (payload.ok) {
        setAdjustmentMessage("Adjustment checkpoint applied.");
      } else {
        setAdjustmentMessage(String(payload.error || "Apply request failed."));
      }
      await refresh();
      await loadCheckpoints();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setAdjustmentBusyId("");
    }
  }

  async function overwriteAdjustment(checkpointId: string) {
    setAdjustmentBusyId(`overwrite:${checkpointId}`);
    setAdjustmentMessage("");
    setError("");
    try {
      const payload = await overwriteAdjustmentCheckpoint(endpoint, checkpointId);
      if (!inScope()) return;
      setAdjustmentMessage("Adjustment checkpoint overwritten.");
      setAdjustmentPreview(payload.baseCheckpoint ? { ok: true, checkpoint: payload.baseCheckpoint, adjustmentCheckpoint: payload.checkpoint } : null);
      await loadCheckpoints();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setAdjustmentBusyId("");
    }
  }

  async function removeAdjustment(checkpointId: string) {
    setAdjustmentBusyId(`delete:${checkpointId}`);
    setAdjustmentMessage("");
    setError("");
    try {
      await deleteAdjustmentCheckpoint(endpoint, checkpointId);
      setAdjustmentMessage("Adjustment checkpoint deleted.");
      if (adjustmentPreview?.adjustmentCheckpoint?.id === checkpointId) {
        setAdjustmentPreview(null);
      }
      await loadCheckpoints();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setAdjustmentBusyId("");
    }
  }

  return {
    checkpoints,
    interruptedRecoveries,
    // Without a project the list includes all project history, but only
    // unscoped recoveries belong in the current workspace's attention banner.
    workspaceRecoveries: projectScope
      ? interruptedRecoveries
      : interruptedRecoveries.filter((recovery) => !recovery.projectRoot?.trim()),
    adjustmentCheckpoints,
    checkpointPreview,
    recoveryPreview,
    adjustmentPreview,
    loadingCheckpoints: loadingCheckpoints || pendingPreview?.kind === "checkpoint",
    restoringCheckpointId,
    recoveryBusyId,
    adjustmentBusyId: adjustmentBusyId || (pendingPreview?.kind === "adjustment" ? pendingPreview.id : ""),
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
  };
}
