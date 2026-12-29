import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  AgentApproval,
  AgentDesktopAction,
  AgentGoal,
  AgentMemory,
  AgentProgress,
  AgentQuestion,
  AgentRuntimeRun,
  DesktopBridgeStatus,
  WorkspaceDiffSummary,
  cancelAgentDesktopAction,
  fetchActiveAgentDesktopActions,
  fetchDesktopRuntimeSnapshot,
  fetchWorkspaceDiff,
} from "../../lib/api";
import { isTauriRuntime } from "../../lib/app-runtime";
import { mergeAgentQuestionUpdate } from "../../lib/agent-question-state";
import { isProjectWorkbenchSmokeMode, markdownSmokeGoals, markdownSmokeMemories, markdownSmokeProgress, markdownSmokeRuns } from "../../lib/markdown-smoke";
import { normalizeProjectPathKey } from "../../lib/project-path";
import { isActiveRuntimeRunStatus } from "../../lib/runtime-run-status";

type SnapshotParams = {
  endpoint: string;
  runtimeConnected: boolean;
  sessionId: string;
  activeRuntimeProjectPath: string;
  sending: boolean;
  pendingApprovals: number;
  applyApprovals: (approvals: AgentApproval[] | null) => void;
  notifyPendingAgentQuestions: (questions: AgentQuestion[]) => void;
  reportNotice: (message: string) => void;
  reportError: (message: string) => void;
};

const ACTIVE_QUESTION_CONTINUATION_STATUSES = new Set(["queued", "claimed", "running", "cancelling"]);

function isActiveAgentQuestion(question: AgentQuestion) {
  return question.status === "pending"
    || ACTIVE_QUESTION_CONTINUATION_STATUSES.has(question.runtimeContinuationStatus || "")
    || ACTIVE_QUESTION_CONTINUATION_STATUSES.has(question.runtimeContinuation?.status || "");
}

function retainRecentAgentQuestions(questions: AgentQuestion[]) {
  let history = 0;
  return questions.filter((question) => question.retiredLoopPause || isActiveAgentQuestion(question) || history++ < 8);
}

export function useRuntimeSnapshot({
  endpoint, runtimeConnected, sessionId, activeRuntimeProjectPath, sending, pendingApprovals,
  applyApprovals, notifyPendingAgentQuestions, reportNotice, reportError,
}: SnapshotParams) {
  const { t } = useTranslation();
  const [workspaceDiff, setWorkspaceDiff] = useState<WorkspaceDiffSummary | null>(null);
  const [loadingWorkspaceDiff, setLoadingWorkspaceDiff] = useState(false);
  const [workspaceDiffError, setWorkspaceDiffError] = useState("");
  const [workspaceDiffReviewOpen, setWorkspaceDiffReviewOpen] = useState(false);
  const [loadingWorkspaceDiffPatch, setLoadingWorkspaceDiffPatch] = useState(false);
  const [runtimeRuns, setRuntimeRuns] = useState<AgentRuntimeRun[]>(() => markdownSmokeRuns());
  const [runtimeRunsError, setRuntimeRunsError] = useState("");
  const [desktopActions, setDesktopActions] = useState<AgentDesktopAction[]>([]);
  const [activeDesktopActions, setActiveDesktopActions] = useState<AgentDesktopAction[]>([]);
  const [desktopBridge, setDesktopBridge] = useState<DesktopBridgeStatus | null>(null);
  const [cancellingDesktopActionIds, setCancellingDesktopActionIds] = useState<string[]>([]);
  const [agentGoals, setAgentGoals] = useState<AgentGoal[]>(() => markdownSmokeGoals());
  const [agentProgress, setAgentProgress] = useState<AgentProgress[]>(() => markdownSmokeProgress());
  const [agentQuestions, setAgentQuestions] = useState<AgentQuestion[]>([]);
  const [agentMemory, setAgentMemory] = useState<AgentMemory[]>(() => markdownSmokeMemories());
  const [memoryReviewUnreadCount, setMemoryReviewUnreadCount] = useState(0);
  const [memoryReviewNeedsAttention, setMemoryReviewNeedsAttention] = useState(false);
  const runtimeRefreshSeqRef = useRef(0);
  const activeDesktopRefreshSeqRef = useRef(0);
  const scope = useMemo(() => ({
    endpoint, runtimeConnected, sessionId, projectRoot: activeRuntimeProjectPath || "",
  }), [runtimeConnected, endpoint, sessionId, activeRuntimeProjectPath]);
  const runtimeScopeRef = useRef(scope);
  const inFlight = useRef(new Map<string, { dirty: boolean }>());
  const patchMode = useRef(false);
  const diffRequest = useRef(0);
  const refreshRuntimeRunsRef = useRef(refreshRuntimeRuns);

  function clearScopedRuntimeProjection(keepActiveQuestions = false) {
    if (isProjectWorkbenchSmokeMode()) {
      return;
    }
    setRuntimeRuns([]);
    setRuntimeRunsError("");
    setDesktopActions([]);
    setDesktopBridge(null);
    setAgentGoals([]);
    setAgentProgress([]);
    setAgentQuestions((items) => keepActiveQuestions ? items.filter(isActiveAgentQuestion) : []);
    setAgentMemory([]);
    setMemoryReviewUnreadCount(0);
    setMemoryReviewNeedsAttention(false);
  }

  useLayoutEffect(() => {
    // Project/session changes must invalidate the visible runtime projection
    // before the next paint. Otherwise a failed or slow snapshot can leave a
    // previous project's Save-as-Skill source actionable in the new project.
    const keepActiveQuestions = runtimeConnected && runtimeScopeRef.current.endpoint === endpoint;
    runtimeScopeRef.current = scope;
    clearScopedRuntimeProjection(keepActiveQuestions);
    setWorkspaceDiff(null);
    setWorkspaceDiffError("");
    setLoadingWorkspaceDiff(false);
    setLoadingWorkspaceDiffPatch(false);
    if (!runtimeConnected) {
      activeDesktopRefreshSeqRef.current += 1;
      setActiveDesktopActions([]);
      return;
    }
    if (!sessionId.trim()) {
      void refreshActiveDesktopActionState();
      return;
    }
    void refreshRuntimeRuns(false);
  }, [runtimeConnected, endpoint, sessionId, activeRuntimeProjectPath]);

  useEffect(() => {
    if (!runtimeConnected || !sessionId.trim()) {
      return;
    }
    const intervalMs = isTauriRuntime() ? (sending || pendingApprovals > 0 ? 5000 : 15000) : sending || pendingApprovals > 0 ? 2500 : 5000;
    const timer = window.setInterval(() => {
      void refreshRuntimeRuns(false);
    }, intervalMs);
    return () => window.clearInterval(timer);
  }, [runtimeConnected, endpoint, sessionId, activeRuntimeProjectPath, sending, pendingApprovals]);

  async function refreshWorkspaceDiff(showLoading = true, includePatch = workspaceDiffReviewOpen) {
    const isCurrent = () => runtimeScopeRef.current === scope;
    if (!runtimeConnected || !isCurrent()) {
      return;
    }
    const seq = ++diffRequest.current;
    setLoadingWorkspaceDiff(showLoading);
    setLoadingWorkspaceDiffPatch(includePatch);
    try {
      const payload = await fetchWorkspaceDiff(endpoint, activeRuntimeProjectPath, includePatch);
      if (!isCurrent() || seq !== diffRequest.current) return;
      setWorkspaceDiff(payload);
      setWorkspaceDiffError(payload.ok ? "" : payload.error || t("workspace.diffUnavailable"));
    } catch (cause) {
      if (isCurrent() && seq === diffRequest.current) setWorkspaceDiffError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      if (isCurrent() && seq === diffRequest.current) {
        setLoadingWorkspaceDiff(false);
        setLoadingWorkspaceDiffPatch(false);
      }
    }
  }

  async function refreshActiveDesktopActionState(showError = false, target = endpoint) {
    if (!runtimeConnected || runtimeScopeRef.current !== scope || target !== endpoint) return;
    const seq = ++activeDesktopRefreshSeqRef.current;
    const isCurrent = () => runtimeScopeRef.current === scope && activeDesktopRefreshSeqRef.current === seq;
    try {
      // A new conversation still needs the application-wide stop control.
      const payload = await fetchActiveAgentDesktopActions(target);
      if (isCurrent()) setActiveDesktopActions(payload.actions ?? []);
    } catch (cause) {
      if (showError && isCurrent()) reportNotice(cause instanceof Error ? cause.message : String(cause));
    }
  }

  async function refreshRuntimeRuns(showError = false, target = endpoint) {
    if (runtimeScopeRef.current !== scope || target !== endpoint) return;
    if (!runtimeConnected) {
      clearScopedRuntimeProjection();
      setActiveDesktopActions([]);
      applyApprovals(null);
      return;
    }
    if (!sessionId.trim()) {
      clearScopedRuntimeProjection(true);
      await refreshActiveDesktopActionState(showError, target);
      return;
    }
    const includePatch = patchMode.current;
    const projectRoot = scope.projectRoot || undefined;
    const key = JSON.stringify([target, sessionId, projectRoot, includePatch]);
    const pending = inFlight.current.get(key);
    if (pending) {
      pending.dirty = true;
      return;
    }
    const request = { dirty: false };
    inFlight.current.set(key, request);
    const seq = ++runtimeRefreshSeqRef.current;
    const isCurrent = () => runtimeScopeRef.current === scope && runtimeRefreshSeqRef.current === seq && !request.dirty;
    try {
      const params = { sessionId, projectRoot, globalOnly: !projectRoot, includePatch };
      let snapshot = await fetchDesktopRuntimeSnapshot(target, params);
      for (let attempt = 0; snapshot.refreshing && attempt < 8; attempt += 1) {
        await new Promise<void>((resolve) => setTimeout(resolve, 200));
        if (!isCurrent()) return;
        snapshot = await fetchDesktopRuntimeSnapshot(target, params);
      }
      if (!isCurrent() || snapshot.refreshing) return;
      if (!snapshot.ok && snapshot.error) {
        throw new Error(snapshot.error);
      }
      if (snapshot.workspaceDiff && includePatch === patchMode.current) {
        setWorkspaceDiff(snapshot.workspaceDiff);
        setWorkspaceDiffError(snapshot.workspaceDiff.ok ? "" : snapshot.workspaceDiff.error || t("workspace.diffUnavailable"));
      }
      applyApprovals(snapshot.approvals?.approvals ?? []);
      setRuntimeRuns(snapshot.runs?.runs ?? []);
      setDesktopActions(snapshot.desktopActions?.actions ?? []);
      setActiveDesktopActions(snapshot.activeDesktopActions?.actions ?? []);
      setDesktopBridge(snapshot.desktopBridge ?? null);
      setAgentGoals(snapshot.goals?.goals ?? []);
      setAgentProgress(snapshot.progress?.items ?? []);
      const nextQuestions = snapshot.questions?.questions ?? [];
      const scopedSessionId = sessionId.trim();
      const normalizeScopedRoot = (value?: string) => normalizeProjectPathKey(value).replace(/[\\]+$/, "");
      const scopedProjectRoot = normalizeScopedRoot(scope.projectRoot);
      setAgentQuestions((current) => {
        const currentById = new Map(current.map((question) => [question.questionId, question]));
        const merged = nextQuestions.map((question) => mergeAgentQuestionUpdate(currentById.get(question.questionId), question));
        const outOfScope = current.filter((question) => {
          const questionSessionId = String(question.sessionId || "").trim();
          const questionProjectRoot = normalizeScopedRoot(question.projectRoot);
          return (scopedSessionId && questionSessionId !== scopedSessionId)
            || (!scopedSessionId && questionSessionId)
            || (scopedProjectRoot && questionProjectRoot !== scopedProjectRoot)
            || (!scopedProjectRoot && questionProjectRoot);
        });
        return retainRecentAgentQuestions([...merged, ...outOfScope]);
      });
      notifyPendingAgentQuestions(nextQuestions);
      setAgentMemory(snapshot.memory?.memories ?? []);
      setMemoryReviewUnreadCount(Math.max(0, Number(snapshot.memoryReview?.unreadCount) || 0));
      setMemoryReviewNeedsAttention(snapshot.memoryReview?.needsAttention === true);
      setRuntimeRunsError("");
    } catch (cause) {
      if (!isCurrent()) {
        return;
      }
      const message = cause instanceof Error ? cause.message : String(cause);
      setRuntimeRunsError(message);
      if (showError) {
        reportNotice(message);
      }
    } finally {
      inFlight.current.delete(key);
      // Returning to the same chat or detail mode while a read was pending
      // needs a fresh read for the current view, never the old response.
      const current = runtimeScopeRef.current;
      if (request.dirty && current.runtimeConnected && current.endpoint === target
        && current.sessionId === sessionId && current.projectRoot === scope.projectRoot && patchMode.current === includePatch) {
        void refreshRuntimeRunsRef.current(false, target);
      }
    }
  }
  refreshRuntimeRunsRef.current = refreshRuntimeRuns;

  function toggleWorkspaceDiffReview() {
    const next = !patchMode.current;
    patchMode.current = next;
    setWorkspaceDiffReviewOpen(next);
    if (!next) {
      diffRequest.current += 1;
      setLoadingWorkspaceDiff(false);
      setLoadingWorkspaceDiffPatch(false);
    } else if (!workspaceDiff?.patch) {
      void refreshWorkspaceDiff(false, true);
    }
  }

  function prependDesktopAction(action: AgentDesktopAction) {
    const actionId = action.actionId || action.id || "";
    const current = runtimeScopeRef.current;
    if (!current.runtimeConnected || current.endpoint !== endpoint) return;
    if (current === scope && sessionId.trim()) {
      setDesktopActions((items) => [action, ...items.filter((item) => !actionId || (item.actionId || item.id || "") !== actionId)].slice(0, 8));
    }
    setActiveDesktopActions((items) => {
      const remaining = items.filter((item) => !actionId || (item.actionId || item.id || "") !== actionId);
      return ["requested", "claimed", "running", "waiting_for_user", "cancel_requested"].includes(action.status || "")
        ? [action, ...remaining].slice(0, 8)
        : remaining;
    });
  }

  async function cancelDesktopAction(actionId: string) {
    const normalized = actionId.trim();
    if (!normalized || cancellingDesktopActionIds.includes(normalized)) {
      return;
    }
    setCancellingDesktopActionIds((items) => [...items, normalized]);
    try {
      const payload = await cancelAgentDesktopAction(endpoint, normalized);
      if (payload.action) {
        prependDesktopAction(payload.action);
      }
      if (runtimeScopeRef.current !== scope) return;
      await refreshRuntimeRuns(false);
      if (runtimeScopeRef.current === scope) reportNotice("");
    } catch (cause) {
      const message = cause instanceof Error ? cause.message : String(cause);
      if (runtimeScopeRef.current === scope) {
        reportNotice(message);
        reportError(message);
      }
    } finally {
      setCancellingDesktopActionIds((items) => items.filter((item) => item !== normalized));
    }
  }

  function upsertAgentGoal(goal: AgentGoal) {
    setAgentGoals((items) => [goal, ...items.filter((item) => item.goalId !== goal.goalId)].slice(0, 8));
  }

  function upsertAgentProgress(progress: AgentProgress) {
    setAgentProgress((items) => [progress, ...items.filter((item) => item.progressId !== progress.progressId)].slice(0, 12));
  }

  const upsertAgentQuestion = useCallback((question: AgentQuestion, allowOutOfScope = false) => {
    if (!allowOutOfScope) {
      const scope = runtimeScopeRef.current;
      const scopedSessionId = scope.sessionId.trim();
      const questionSessionId = String(question.sessionId || "").trim();
      if ((scopedSessionId && questionSessionId !== scopedSessionId) || (!scopedSessionId && questionSessionId)) return;
      const normalizeScopedRoot = (value?: string) => normalizeProjectPathKey(value).replace(/[\\]+$/, "");
      const scopedProjectRoot = normalizeScopedRoot(scope.projectRoot);
      const questionProjectRoot = normalizeScopedRoot(question.projectRoot);
      if ((scopedProjectRoot && questionProjectRoot !== scopedProjectRoot) || (!scopedProjectRoot && questionProjectRoot)) return;
    }
    setAgentQuestions((items) => {
      const current = items.find((item) => item.questionId === question.questionId);
      const merged = mergeAgentQuestionUpdate(current, question);
      return merged === current ? items : retainRecentAgentQuestions([merged, ...items.filter((item) => item.questionId !== question.questionId)]);
    });
  }, []);

  function updateAgentQuestionContinuation(
    questionId: string,
    continuation: NonNullable<AgentQuestion["runtimeContinuation"]>,
  ) {
    setAgentQuestions((items) => items.map((item) => item.questionId === questionId
      ? {
          ...item,
          ...(continuation.status ? { runtimeContinuationStatus: continuation.status } : {}),
          ...(continuation.turnId !== undefined ? { runtimeContinuationTurnId: continuation.turnId } : {}),
          ...(continuation.clientTurnId !== undefined ? { runtimeContinuationClientTurnId: continuation.clientTurnId } : {}),
          runtimeContinuation: { ...item.runtimeContinuation, ...continuation, questionId },
        }
      : item));
  }

  const patchRuntimeRun = useCallback((patch: {
    sessionId?: string;
    turnId?: string;
    clientTurnId?: string;
    status?: string;
    nextStep?: string;
    dispatchStopped?: boolean;
    unityWriteMayHaveExecuted?: boolean;
    waitingForStep?: boolean;
    completedAt?: string;
  }) => {
    const patchSessionId = String(patch.sessionId || "").trim();
    const patchTurnId = String(patch.turnId || "").trim();
    const patchClientTurnId = String(patch.clientTurnId || "").trim();
    if (!patchSessionId || (!patchTurnId && !patchClientTurnId)) {
      return;
    }
    setRuntimeRuns((current) => {
      let changed = false;
      const next = current.map((run) => {
        if (String(run.sessionId || "").trim() !== patchSessionId) return run;
        const runTurnId = String(run.turnId || "").trim();
        const runClientTurnId = String(run.clientTurnId || "").trim();
        const matches = patchTurnId && runTurnId
          ? runTurnId === patchTurnId && (!patchClientTurnId || !runClientTurnId || runClientTurnId === patchClientTurnId)
          : Boolean(patchClientTurnId && runClientTurnId === patchClientTurnId && (!patchTurnId || !runTurnId || runTurnId === patchTurnId));
        if (!matches) return run;
        const wasTerminal = run.status !== undefined && !isActiveRuntimeRunStatus(run.status);
        const nextStatus = patch.status && !(wasTerminal && isActiveRuntimeRunStatus(patch.status))
          ? patch.status
          : run.status;
        const nextDispatchStopped = patch.dispatchStopped !== undefined
          ? (run.dispatchStopped || patch.dispatchStopped)
          : run.dispatchStopped;
        const nextWriteExecuted = patch.unityWriteMayHaveExecuted !== undefined
          ? (run.unityWriteMayHaveExecuted || patch.unityWriteMayHaveExecuted)
          : run.unityWriteMayHaveExecuted;
        const waitingForStep = nextStatus === "cancel_requested" ? patch.waitingForStep ?? run.waitingForStep : undefined;
        const resolvedTurnId = runTurnId || patchTurnId || run.turnId;
        const nextStep = patch.nextStep || run.nextStep;
        const completedAt = patch.completedAt || run.completedAt;
        if (
          nextStatus === run.status
          && nextDispatchStopped === run.dispatchStopped
          && nextWriteExecuted === run.unityWriteMayHaveExecuted
          && waitingForStep === run.waitingForStep
          && resolvedTurnId === run.turnId
          && nextStep === run.nextStep
          && completedAt === run.completedAt
        ) {
          return run;
        }
        changed = true;
        return {
          ...run,
          ...(resolvedTurnId ? { turnId: resolvedTurnId } : {}),
          ...(nextStatus ? { status: nextStatus } : {}),
          ...(nextStep ? { nextStep } : {}),
          ...(nextDispatchStopped !== undefined ? { dispatchStopped: nextDispatchStopped } : {}),
          ...(nextWriteExecuted !== undefined ? { unityWriteMayHaveExecuted: nextWriteExecuted } : {}),
          waitingForStep,
          ...(completedAt ? { completedAt } : {}),
        };
      });
      return changed ? next : current;
    });
  }, []);

  function upsertAgentMemory(memory: AgentMemory) {
    setAgentMemory((items) => [memory, ...items.filter((item) => item.memoryId !== memory.memoryId)].slice(0, 8));
  }

  return {
    workspaceDiff,
    loadingWorkspaceDiff,
    workspaceDiffError,
    workspaceDiffReviewOpen,
    loadingWorkspaceDiffPatch,
    runtimeRuns,
    runtimeRunsError,
    desktopActions,
    activeDesktopActions,
    desktopBridge,
    cancellingDesktopActionIds,
    agentGoals,
    agentProgress,
    agentQuestions,
    agentMemory,
    memoryReviewUnreadCount,
    memoryReviewNeedsAttention,
    refreshWorkspaceDiff,
    refreshRuntimeRuns,
    toggleWorkspaceDiffReview,
    prependDesktopAction,
    cancelDesktopAction,
    upsertAgentGoal,
    upsertAgentProgress,
    upsertAgentQuestion,
    updateAgentQuestionContinuation,
    patchRuntimeRun,
    upsertAgentMemory,
  };
}
