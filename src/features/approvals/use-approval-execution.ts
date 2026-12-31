import { chatTurnFields } from "../../lib/chat-timeline-presentation";
import { normalizeProjectPathKey } from "../../lib/project-path";
import { readAppliedApproval, recoveryEffects } from "./approval-receipt";
import { useLayoutEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import type { AgentApproval, AgentDesktopAction, AgentRuntimeResponse } from "../../lib/api";
import {
  approveAgentApproval,
  formatSceneSkipReasons,
  isSceneInMemoryCheckpoint,
  rejectAgentApproval,
  requestApprovalRevision,
} from "../../lib/api";
import type { ApprovalActionState, ConversationItem } from "../../lib/chat-types";
import { approvalIdFromResponse, asRecord, isAgentShellResult } from "../../lib/runtime-parsing";

type UseApprovalExecutionParams = {
  endpoint: string;
  activeRuntimeProjectPath: string;
  checkpointsVisible: boolean;
  pendingApprovalItems: readonly AgentApproval[];
  externalApprovalItems: readonly AgentApproval[];
  setRuntimeNotice: (message: string) => void;
  setError: (message: string) => void;
  onDesktopAction?: (action: AgentDesktopAction) => void;
  appendToChat: (chatId: string, item: ConversationItem) => void;
  chatIdForSessionId: (sessionId: string) => string;
  refresh: () => Promise<void>;
  refreshRuntimeRuns: (includeEvents: boolean) => Promise<void>;
  loadCheckpoints: () => Promise<void>;
  reloadChatStorageState: () => Promise<boolean>;
};

export function useApprovalExecution({
  endpoint,
  activeRuntimeProjectPath,
  checkpointsVisible,
  pendingApprovalItems,
  externalApprovalItems,
  setRuntimeNotice,
  setError,
  onDesktopAction,
  appendToChat,
  chatIdForSessionId,
  refresh,
  refreshRuntimeRuns,
  loadCheckpoints,
  reloadChatStorageState,
}: UseApprovalExecutionParams) {
  const { t } = useTranslation();
  const [submissions, setSubmissions] = useState<Record<string, { action: ApprovalActionState; running?: AgentApproval }>>({});
  const { approvalActions, executingApprovals } = useMemo(() => {
    const approvalActions: Record<string, ApprovalActionState> = {};
    const executingApprovals: AgentApproval[] = [];
    for (const [id, request] of Object.entries(submissions)) {
      approvalActions[id] = request.action;
      if (request.running) executingApprovals.push(request.running);
    }
    return { approvalActions, executingApprovals };
  }, [submissions]);
  const activeApprovalActions = useRef(new Set<string>());
  // Bootstrap and runtime snapshots can arrive out of order. Keep only the IDs
  // accepted on this endpoint, so late "pending" rows cannot reopen a decision.
  const [acknowledged, setAcknowledged] = useState<ReadonlySet<string>>(() => new Set());

  function awaitingDecision(approval: AgentApproval) {
    return approval.status === "pending" && !approvalActions[approval.id] && !acknowledged.has(approval.id);
  }

  const project = normalizeProjectPathKey(activeRuntimeProjectPath);
  const visible = useRef({ endpoint, project, checkpointsVisible });
  useLayoutEffect(() => {
    if (visible.current.endpoint !== endpoint) setAcknowledged(new Set());
    visible.current = { endpoint, project, checkpointsVisible };
  }, [endpoint, project, checkpointsVisible]);

  // Chat writes carry their own owner. Page feedback belongs only to the submitting workspace.
  function stillVisible() {
    return visible.current.endpoint === endpoint && visible.current.project === project;
  }

  async function refreshDecision() {
    if (stillVisible()) await refresh();
    if (stillVisible()) await refreshRuntimeRuns(false);
  }

  function beginApprovalAction(approvalId: string, action: ApprovalActionState) {
    if (activeApprovalActions.current.has(approvalId) || acknowledged.has(approvalId)) return false;
    activeApprovalActions.current.add(approvalId);
    // Keep the original timeline owner while an early decision snapshot removes the pending row.
    const running = action === "approve" ? pendingApprovalItems.find(item => item.id === approvalId) : undefined;
    setSubmissions((current) => ({ ...current, [approvalId]: { action, running } }));
    return true;
  }

  function appendContinuation(response: AgentRuntimeResponse | undefined): boolean {
    if (!response) {
      return false;
    }
    const ownerSessionId = response.sessionId || response.session_id || "";
    const ownerChatId = chatIdForSessionId(ownerSessionId);
    if (!ownerChatId) {
      return false;
    }
    appendToChat(ownerChatId, {
      id: `approval-continuation-${response.turnId || response.turn_id || Date.now()}`,
      type: "agent",
      ...chatTurnFields(response),
      elapsedSeconds: 0,
      ...(response.completedAt ? { completedAt: response.completedAt } : {}),
    });
    return true;
  }

  function pendingApprovalForResponse(response: AgentRuntimeResponse): AgentApproval | null {
    const approvalId = approvalIdFromResponse(response);
    const approval = pendingApprovalItems.find(item => item.id === approvalId) ?? response.shell?.approval;
    return approval && awaitingDecision(approval) ? approval : null;
  }

  async function modifyApprovalInComposer(approval: AgentApproval, revisionReasonText = "", denyReasonCode = "") {
    // Goal-linked approvals have durable terminal semantics. They cannot be
    // converted into an interactive revision turn from the chat UI.
    if (approval.goalDeliveryId?.trim()) {
      return;
    }
    const taskSessionId = approval.taskContext?.sessionId?.trim() || "";
    const ownerChatId = chatIdForSessionId(taskSessionId);
    if (!taskSessionId || !ownerChatId) {
      setRuntimeNotice(t("approval.ownerUnavailable"));
      return;
    }
    const target = approval.targetTool || t("approval.thisApproval");
    const reason = revisionReasonText.trim() || t("approval.revisionReason");
    const note = t("approval.revisionNote", { id: approval.id, target });
    if (!beginApprovalAction(approval.id, "modify")) return;
    setError("");
    const approvalScope = scopeForApproval(approval.id);
    let accepted = false;
    try {
      const payload = await requestApprovalRevision(endpoint, approval.id, {
        denyReasonCode,
        reason,
        note,
        ...approvalScope,
      });
      if (!payload.ok) {
        throw new Error(payload.message || t("approval.notificationFailed"));
      }
      accepted = true;
      const revisedApproval = payload.approval || approval;
      const safeTarget = revisedApproval.targetTool || approval.targetTool || "";
      const requestedAt = revisedApproval.revisionRequestedAt || new Date().toISOString();
      const revisedOwnerChatId = chatIdForSessionId(revisedApproval.taskContext?.sessionId || "") || ownerChatId;
      if (revisedOwnerChatId) {
        appendToChat(revisedOwnerChatId, {
          id: `approval-revision-${approval.id}-${Date.now()}`,
          type: "approval_revision",
          approvalId: approval.id,
          targetTool: safeTarget,
          requestedAt,
          denyReasonCode,
          reason,
          note,
          status: "retrying",
          createdAt: requestedAt,
        });
      }
      if (stillVisible()) setRuntimeNotice(payload.continuationError || t("approval.modifyNotice"));
      appendContinuation(payload.continuation);
      await refreshDecision();
    } catch (cause) {
      if (stillVisible()) setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      clearApprovalAction(approval.id, accepted);
    }
  }

  async function approveShell(approvalId: string, allowFutureCategory = false) {
    if (!beginApprovalAction(approvalId, "approve")) return;
    setError("");
    const approvalScope = scopeForApproval(approvalId, allowFutureCategory);
    const pendingApproval = pendingApprovalItems.find((approval) => approval.id === approvalId);
    const pendingTargetTool = pendingApproval?.targetTool || "";
    const taskSessionId = pendingApproval?.taskContext?.sessionId || "";
    const ownerChatId = chatIdForSessionId(taskSessionId);
    const resultChatId = taskSessionId ? ownerChatId : "";
    const externalApproval = externalApprovalItems.some((item) => item.id === approvalId);
    let receivedApproval = false;
    try {
      const payload = await approveAgentApproval(endpoint, approvalId, approvalScope);
      if (!payload.ok) {
        throw new Error(t("approval.decisionResultUnconfirmed"));
      }
      receivedApproval = true;
      if (externalApproval) {
        if (stillVisible()) await refresh();
        return;
      }
      if (stillVisible() && payload.continuationError) {
        setRuntimeNotice(payload.continuationError);
      }
      if (stillVisible() && payload.desktopAction) onDesktopAction?.(payload.desktopAction);
      const executionResult = payload.execution?.result;
      const shellResult = isAgentShellResult(executionResult) ? executionResult : undefined;
      const checkpointResult = asRecord(executionResult);
      if (stillVisible() && !payload.continuationError && pendingTargetTool === "vrcforge_restore_checkpoint") {
        const restoredCheckpoint = pendingApproval?.preview?.checkpoint || pendingApproval?.preview?.checkpointPreview?.checkpoint;
        const sceneInMemory = isSceneInMemoryCheckpoint(restoredCheckpoint, checkpointResult)
          || isSceneInMemoryCheckpoint(restoredCheckpoint, pendingApproval?.preview);
        if (checkpointResult?.diskRestored === true && checkpointResult.unityReloadPending === true) {
          setRuntimeNotice(t("checkpoint.restoreDiskPending"));
        } else if (sceneInMemory) {
          if (checkpointResult?.partialRestore === true || checkpointResult?.status === "partial") {
            const rawNext = checkpointResult.next;
            const next = typeof rawNext === "string" ? rawNext : asRecord(rawNext)?.instruction;
            setRuntimeNotice([
              t("checkpoint.restorePartial"),
              typeof checkpointResult.what === "string" ? checkpointResult.what : undefined,
              typeof checkpointResult.why === "string" ? checkpointResult.why : undefined,
              typeof next === "string" ? next : undefined,
            ].filter(Boolean).join(" "));
          } else if (checkpointResult?.errorCode === "scene_undo_changed_nothing" || checkpointResult?.restored === false || payload.execution?.error) {
            const skipped = typeof checkpointResult?.skippedCount === "number"
              ? checkpointResult.skippedCount
              : Array.isArray(checkpointResult?.skippedUserEdits) ? checkpointResult.skippedUserEdits.length : 0;
            const reasons = formatSceneSkipReasons(checkpointResult?.skippedUserEdits)
              || (typeof checkpointResult?.reason === "string" ? checkpointResult.reason : "");
            const errorText = (typeof checkpointResult?.error === "string" && checkpointResult.error)
              || payload.execution?.error
              || t("checkpoint.sceneUndoChangedNothing", { skipped, reasons });
            setRuntimeNotice(errorText);
          } else if (checkpointResult?.restored === true) {
            const reverted = typeof checkpointResult.revertedCount === "number" ? checkpointResult.revertedCount : 0;
            const skipped = typeof checkpointResult.skippedCount === "number"
              ? checkpointResult.skippedCount
              : Array.isArray(checkpointResult.skippedUserEdits) ? checkpointResult.skippedUserEdits.length : 0;
            const reasons = formatSceneSkipReasons(checkpointResult.skippedUserEdits);
            setRuntimeNotice(
              skipped > 0 || checkpointResult.status === "rolled_back_with_skips"
                ? t("checkpoint.sceneUndoWithSkips", { reverted, skipped, reasons })
                : t("checkpoint.sceneUndoCompleted"),
            );
          }
        } else if (!payload.execution?.error && checkpointResult?.restored === true) {
          const restoreMode = pendingApproval?.arguments?.restoreMode ?? restoredCheckpoint?.restoreMode;
          const operationUndo = restoreMode === "operation";
          const skippedFiles = operationUndo && Array.isArray(checkpointResult.afterStateSkippedFiles)
            ? checkpointResult.afterStateSkippedFiles.filter((path): path is string => typeof path === "string")
            : [];
          const safetyBackup = asRecord(checkpointResult.safetyBackup);
          const hasSafetyBackup = (typeof checkpointResult.restoreSafetyCheckpointId === "string" && Boolean(checkpointResult.restoreSafetyCheckpointId.trim()))
            || (typeof safetyBackup?.id === "string" && Boolean(safetyBackup.id.trim()));
          setRuntimeNotice([
            t(operationUndo ? "checkpoint.undoCompleted" : "checkpoint.restoreCompleted"),
            operationUndo && hasSafetyBackup ? t("checkpoint.undoCanBeUndone") : undefined,
            skippedFiles.length ? t("checkpoint.afterStateSkippedFiles", { files: skippedFiles.join(", ") }) : undefined,
          ].filter(Boolean).join(" "));
        }
      }
      const completionNotice =
        ["needs_user_action", "awaiting_approval"].includes(payload.execution?.status ?? "")
        && typeof payload.execution?.outcome?.summary === "string"
          ? payload.execution.outcome.summary
          : "";
      if (resultChatId && (shellResult || payload.execution?.error || completionNotice)) {
        appendToChat(resultChatId, {
          id: `result-${approvalId}-${Date.now()}`,
          type: "result",
          approvalId,
          result: shellResult,
          ...(shellResult && payload.execution?.detailRef ? { detailRef: payload.execution.detailRef } : {}),
          error: payload.execution?.error || completionNotice,
        });
      }
      appendContinuation(payload.continuation);
      await refreshDecision();
      const effects = recoveryEffects(payload.approval?.targetTool || pendingTargetTool, payload.execution);
      if (stillVisible() && effects.history) await reloadChatStorageState();
      if (stillVisible() && (visible.current.checkpointsVisible || effects.checkpoints)) await loadCheckpoints();
    } catch {
      if (receivedApproval) {
        if (stillVisible()) setError(t("approval.decisionResultRefreshFailed"));
        return;
      }
      // Losing the reply does not tell us whether the write finished. Read
      // back this exact approval; do not send the write request again.
      const approval = externalApproval ? undefined : await readAppliedApproval(endpoint, approvalId, approvalScope);
      receivedApproval = Boolean(approval);
      if (!stillVisible()) return;
      if (approval) {
        const effects = recoveryEffects(approval.targetTool || pendingTargetTool, { status: approval.status });
        await Promise.allSettled([
          refresh(),
          refreshRuntimeRuns(false),
          ...(effects.history ? [reloadChatStorageState()] : []),
          ...(visible.current.checkpointsVisible || effects.checkpoints ? [loadCheckpoints()] : []),
        ]);
        if (stillVisible()) setRuntimeNotice(t("approval.decisionResultApplied"));
      } else {
        setError(t("approval.decisionResultUnconfirmed"));
      }
    } finally {
      clearApprovalAction(approvalId, receivedApproval);
    }
  }

  async function rejectShell(approvalId: string) {
    if (!beginApprovalAction(approvalId, "reject")) return;
    setError("");
    const approvalScope = scopeForApproval(approvalId);
    let accepted = false;
    try {
      const payload = await rejectAgentApproval(endpoint, approvalId, approvalScope);
      if (!payload.ok) {
        throw new Error(payload.message || `Approval ${approvalId} could not be rejected.`);
      }
      accepted = true;
      if (externalApprovalItems.some((item) => item.id === approvalId)) {
        if (stillVisible()) await refresh();
        return;
      }
      if (stillVisible() && payload.continuationError) {
        setRuntimeNotice(payload.continuationError);
      }
      const approval = pendingApprovalItems.find((item) => item.id === approvalId);
      const taskSessionId = approval?.taskContext?.sessionId || "";
      const ownerChatId = chatIdForSessionId(taskSessionId);
      const resultChatId = taskSessionId ? ownerChatId : "";
      if (resultChatId) {
        appendToChat(resultChatId, {
          id: `result-${approvalId}-${Date.now()}`,
          type: "result",
          approvalId,
          error: "rejected",
        });
      }
      appendContinuation(payload.continuation);
      await refreshDecision();
    } catch (cause) {
      if (stillVisible()) setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      clearApprovalAction(approvalId, accepted);
    }
  }

  function clearApprovalAction(approvalId: string, accepted: boolean) {
    if (accepted && visible.current.endpoint === endpoint) setAcknowledged(current => new Set(current).add(approvalId));
    activeApprovalActions.current.delete(approvalId);
    setSubmissions((current) => {
      const next = { ...current };
      delete next[approvalId];
      return next;
    });
  }

  function scopeForApproval(approvalId: string, allowFutureCategory = false) {
    const externalApproval = externalApprovalItems.find((item) => item.id === approvalId);
    const approval = externalApproval || pendingApprovalItems.find((item) => item.id === approvalId);
    const projectRoot = approval
      ? approval.projectRoot?.trim() || ""
      : activeRuntimeProjectPath.trim();
    return {
      expectedProjectRoot: projectRoot || undefined,
      globalOnly: !projectRoot,
      ...(allowFutureCategory && !externalApproval ? { allowFutureCategory: true } : {}),
    };
  }

  return {
    approvalActions,
    executingApprovals,
    awaitingDecision,
    pendingApprovalForResponse,
    modifyApprovalInComposer,
    approveShell,
    rejectShell,
  };
}
