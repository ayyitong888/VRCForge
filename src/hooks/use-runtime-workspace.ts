import { Dispatch, SetStateAction, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  AgentApproval,
  AgentDesktopAction,
  AgentGoal,
  AgentMemory,
  AgentProgress,
  AgentQuestion,
  AgentRuntimeRun,
  AppBootstrap,
  DesktopBridgeStatus,
  DesktopRuntimeSnapshot,
  WorkspaceDiffSummary,
  cancelAgentDesktopAction,
  fetchActiveAgentDesktopActions,
  fetchDesktopRuntimeSnapshot,
  fetchWorkspaceDiff,
  refreshUnityReadiness,
} from "../lib/api";
import { isTauriRuntime } from "../lib/app-runtime";
import {
  isBlockingAgentQuestion,
  loadAgentQuestionNotificationIds,
  markAgentQuestionNotificationDelivered,
  normalizeAgentQuestionNotificationBody,
  saveAgentQuestionNotificationIds,
  shouldStartAgentQuestionNotification,
  showAgentQuestionNotification,
} from "../lib/agent-question-notifications";
import { playNotificationSoundOnce } from "../lib/notification-sound-delivery";
import { isProjectWorkbenchSmokeMode, markdownSmokeGoals, markdownSmokeMemories, markdownSmokeProgress, markdownSmokeRuns } from "../lib/markdown-smoke";
import { normalizeProjectPathKey } from "../lib/project-path";
import { fetchAgentRuns } from "../lib/api/agent-runtime";
import { isActiveRuntimeRunStatus } from "../lib/runtime-run-status";
import { createRuntimeAttentionDelivery, latestRuntimeAttentionCandidates, normalizeRuntimeNotificationText, runtimeAttentionCandidates, runtimeAttentionFromRun } from "../lib/runtime-attention";

type UseRuntimeWorkspaceParams = {
  endpoint: string;
  runtimeConnected: boolean;
  sessionId: string;
  activeRuntimeProjectPath: string;
  sending: boolean;
  pendingApprovals: number;
  setBootstrap: Dispatch<SetStateAction<AppBootstrap | null>>;
  setAgentApprovals: Dispatch<SetStateAction<AgentApproval[] | null>>;
  setError: Dispatch<SetStateAction<string>>;
  chatForSessionId?: (sessionId: string) => { id: string; title: string } | undefined;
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

export function useRuntimeWorkspace({
  endpoint,
  runtimeConnected,
  sessionId,
  activeRuntimeProjectPath,
  sending,
  pendingApprovals,
  setBootstrap,
  setAgentApprovals,
  setError,
  chatForSessionId,
}: UseRuntimeWorkspaceParams) {
  const { t } = useTranslation();
  const [workspaceDiff, setWorkspaceDiff] = useState<WorkspaceDiffSummary | null>(null);
  const [loadingWorkspaceDiff, setLoadingWorkspaceDiff] = useState(false);
  const [workspaceDiffError, setWorkspaceDiffError] = useState("");
  const [workspaceDiffReviewOpen, setWorkspaceDiffReviewOpen] = useState(false);
  const [loadingWorkspaceDiffPatch, setLoadingWorkspaceDiffPatch] = useState(false);
  const [loadingUnityStatus, setLoadingUnityStatus] = useState(false);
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
  const [unityRefreshError, setUnityRefreshError] = useState("");
  const [runtimeNotice, setRuntimeNotice] = useState("");
  const runtimeRefreshSeqRef = useRef(0);
  const activeDesktopRefreshSeqRef = useRef(0);
  const runtimeScopeToken = useMemo(
    () => Symbol("runtime-workspace-scope"),
    [runtimeConnected, endpoint, sessionId, activeRuntimeProjectPath],
  );
  const runtimeScopeRef = useRef({
    token: runtimeScopeToken,
    endpoint,
    runtimeConnected,
    sessionId,
    projectRoot: activeRuntimeProjectPath || "",
  });
  const runtimeSnapshotInFlightRef = useRef(new Map<string, Promise<DesktopRuntimeSnapshot>>());
  const runtimeSnapshotDirtyRef = useRef(new Set<string>());
  const refreshRuntimeRunsRef = useRef<(showError?: boolean, target?: string) => Promise<void>>();
  const agentQuestionNotificationIdsRef = useRef<Set<string>>(loadAgentQuestionNotificationIds());
  const agentQuestionNotificationInflightRef = useRef<Set<string>>(new Set());
  const agentQuestionNotificationStatusRef = useRef(new Map<string, string>());
  const chatLookupRef = useRef(chatForSessionId);
  chatLookupRef.current = chatForSessionId;
  const deliverAttention = useRef(createRuntimeAttentionDelivery());
  const [notificationRuns, setNotificationRuns] = useState<AgentRuntimeRun[]>([]);
  // Notification observation belongs to the application, not the selected chat.
  useEffect(() => {
    if (!runtimeConnected || !isTauriRuntime()) return;
    let current = true;
    let busy = false;
    const sinceBySession = new Map<string, number>();
    const watched = new Set<string>();
    const refresh = async () => {
      if (busy) return;
      busy = true;
      try {
        const ledger = await fetchAgentRuns(endpoint, { limit: 200, scope: "notifications" });
        if (!current) return;
        const runs = (ledger.runs || []).filter(run => run.sessionId && run.clientTurnId && run.turnId);
        const started = (run: AgentRuntimeRun) => Date.parse(run.startedAt || run.createdAt || run.updatedAt || "") || 0;
        // Resume each conversation independently; a newer conversation must not
        // suppress another conversation's terminal event on application launch.
        for (const session of new Set(runs.map(run => run.sessionId))) {
          if (session && !sinceBySession.has(session)) {
            sinceBySession.set(session, Math.max(0, ...runs.filter(run => run.sessionId === session).map(started)));
          }
        }
        for (const run of runs) {
          if (started(run) >= (sinceBySession.get(run.sessionId || "") || 0) || ["running", "starting", "cancel_requested"].includes(run.status || "")) {
            watched.add(JSON.stringify([run.sessionId, run.clientTurnId, run.turnId]));
          }
        }
        setNotificationRuns(runs.filter(run => watched.has(JSON.stringify([run.sessionId, run.clientTurnId, run.turnId]))));
      } catch (cause) {
        if (current) setRuntimeNotice(String(cause instanceof Error ? cause.message : cause));
      } finally { busy = false; }
    };
    void refresh();
    const timer = window.setInterval(() => { void refresh(); }, 15000);
    return () => { current = false; window.clearInterval(timer); };
  }, [endpoint, runtimeConnected]);
  const attentionCandidates = useMemo(() => runtimeAttentionCandidates(notificationRuns), [notificationRuns]);
  const runtimeAttention = useMemo(() => runtimeConnected
    ? latestRuntimeAttentionCandidates([...notificationRuns, ...runtimeRuns]).filter(run => run.status === "blocked")
    : [], [notificationRuns, runtimeConnected, runtimeRuns]);

  useEffect(() => {
    let current = true;
    if (!runtimeConnected) return;
    const native = isTauriRuntime();
    for (const run of attentionCandidates) {
      const item = runtimeAttentionFromRun(run);
      if (!item) continue;
      // The question observer owns the clickable notification for this blocked turn.
      if (!native || (item.status === "blocked" && run.notificationQuestionId)) continue;
      const kind = item.status === "blocked" ? "Blocked" : item.status === "completed" ? "Completed" : item.status === "failed" ? "Failed" : "Stopped";
      const statusTitle = t(`workspace.notification${kind}Title`);
      const title = normalizeRuntimeNotificationText(chatLookupRef.current?.(item.sessionId)?.title, 120)
        || normalizeRuntimeNotificationText(run.messageSummary, 120) || statusTitle;
      const preview = normalizeRuntimeNotificationText(run.notificationPreview, 420);
      const body = !preview ? t(`workspace.notification${kind}Body`)
        : kind === "Completed" || title === statusTitle ? preview : `${statusTitle} · ${preview}`;
      void deliverAttention.current(endpoint, item, title, body, () => current).catch((cause) => {
        // Failed native submissions remain retryable and visible.
        if (current) setRuntimeNotice(t("workspace.notificationSendFailed") + String(cause instanceof Error ? cause.message : cause));
      });
    }
    return () => { current = false; };
  }, [endpoint, runtimeConnected, attentionCandidates, t]);

  function notifyPendingAgentQuestions(questions: AgentQuestion[]) {
    if (!isTauriRuntime()) return;
    for (const question of questions) {
      const questionId = String(question.questionId || "").trim();
      if (!questionId) continue;
      agentQuestionNotificationStatusRef.current.set(questionId, question.status || "");
      if (question.status !== "pending") {
        agentQuestionNotificationIdsRef.current.delete(questionId);
      }
    }
    saveAgentQuestionNotificationIds(agentQuestionNotificationIdsRef.current);
    const pending = questions.filter((question) => question.status === "pending" && question.notifyOnCreate === true);
    for (const question of pending) {
      const questionId = String(question.questionId || "").trim();
      if (!questionId) continue;
      if (
        !shouldStartAgentQuestionNotification(
          questionId,
          agentQuestionNotificationIdsRef.current,
          agentQuestionNotificationInflightRef.current,
        )
      ) continue;
      const chat = chatForSessionId?.(String(question.sessionId || "").trim());
      const chatId = chat?.id || "";
      const notificationChatId = chatId || `question-${questionId.replace(/[^a-zA-Z0-9_-]+/g, "-").slice(0, 96)}`;
      agentQuestionNotificationInflightRef.current.add(questionId);
      const blocking = question.blocking !== false && isBlockingAgentQuestion(question);
      void playNotificationSoundOnce(`question:${questionId}`, blocking ? "blocking" : "ordinary").then((soundPlayed) => {
        return showAgentQuestionNotification({
          questionId,
          chatId: notificationChatId,
          title: normalizeRuntimeNotificationText(chat?.title, 120) || t("questionCard.label"),
          body: normalizeAgentQuestionNotificationBody(question.question || question.header || questionId),
          silent: soundPlayed,
        });
      }).then(() => {
        if (agentQuestionNotificationStatusRef.current.get(questionId) === "pending") {
          markAgentQuestionNotificationDelivered(questionId, agentQuestionNotificationIdsRef.current);
        } else {
          agentQuestionNotificationIdsRef.current.delete(questionId);
          saveAgentQuestionNotificationIds(agentQuestionNotificationIdsRef.current);
        }
      }).catch(() => {
        agentQuestionNotificationIdsRef.current.delete(questionId);
        saveAgentQuestionNotificationIds(agentQuestionNotificationIdsRef.current);
      }).finally(() => {
        agentQuestionNotificationInflightRef.current.delete(questionId);
      });
    }
  }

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
    setUnityRefreshError("");
  }

  useLayoutEffect(() => {
    // Project/session changes must invalidate the visible runtime projection
    // before the next paint. Otherwise a failed or slow snapshot can leave a
    // previous project's Save-as-Skill source actionable in the new project.
    const keepActiveQuestions = runtimeConnected && runtimeScopeRef.current.endpoint === endpoint;
    runtimeScopeRef.current = {
      token: runtimeScopeToken,
      endpoint,
      runtimeConnected,
      sessionId,
      projectRoot: activeRuntimeProjectPath || "",
    };
    runtimeRefreshSeqRef.current += 1;
    runtimeSnapshotDirtyRef.current.clear();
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

  async function refreshUnityStatus(target = endpoint) {
    if (!runtimeConnected || loadingUnityStatus) {
      return;
    }
    setLoadingUnityStatus(true);
    try {
      const payload = await refreshUnityReadiness(target);
      setBootstrap((current) => (current ? { ...current, health: payload.health } : current));
      setUnityRefreshError("");
    } catch (cause) {
      const message = cause instanceof Error ? cause.message : String(cause);
      setUnityRefreshError(message);
    } finally {
      setLoadingUnityStatus(false);
    }
  }

  async function refreshWorkspaceDiff(showLoading = true, includePatch = workspaceDiffReviewOpen) {
    const isCurrent = () => runtimeScopeRef.current.token === runtimeScopeToken;
    if (!runtimeConnected || !isCurrent()) {
      return;
    }
    if (showLoading) {
      setLoadingWorkspaceDiff(true);
    }
    if (includePatch) {
      setLoadingWorkspaceDiffPatch(true);
    }
    try {
      const payload = await fetchWorkspaceDiff(endpoint, activeRuntimeProjectPath, includePatch);
      if (!isCurrent()) return;
      setWorkspaceDiff(payload);
      setWorkspaceDiffError(payload.ok ? "" : payload.error || t("workspace.diffUnavailable"));
    } catch (cause) {
      if (isCurrent()) setWorkspaceDiffError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      if (isCurrent() && showLoading) {
        setLoadingWorkspaceDiff(false);
      }
      if (isCurrent() && includePatch) {
        setLoadingWorkspaceDiffPatch(false);
      }
    }
  }

  function fetchRuntimeSnapshotOnce(
    key: string,
    target: string,
    params: { sessionId?: string; projectRoot?: string; includePatch?: boolean; globalOnly?: boolean },
  ) {
    const existing = runtimeSnapshotInFlightRef.current.get(key);
    if (existing) {
      return existing;
    }
    const request = fetchDesktopRuntimeSnapshot(target, params).finally(() => {
      if (runtimeSnapshotInFlightRef.current.get(key) === request) {
        runtimeSnapshotInFlightRef.current.delete(key);
      }
    });
    runtimeSnapshotInFlightRef.current.set(key, request);
    return request;
  }

  async function refreshActiveDesktopActionState(showError = false, target = endpoint) {
    const requestScopeToken = runtimeScopeToken;
    const requestEndpoint = endpoint;
    const refreshSeq = activeDesktopRefreshSeqRef.current + 1;
    activeDesktopRefreshSeqRef.current = refreshSeq;
    if (!runtimeConnected || target !== requestEndpoint) {
      return;
    }
    try {
      // Active Computer Use actions are App-wide safety state, not session
      // history. Keep the stop surface available in a fresh conversation
      // without loading the full historical runtime snapshot.
      const payload = await fetchActiveAgentDesktopActions(target);
      const latestScope = runtimeScopeRef.current;
      if (
        activeDesktopRefreshSeqRef.current !== refreshSeq
        || latestScope.token !== requestScopeToken
        || latestScope.endpoint !== requestEndpoint
        || !latestScope.runtimeConnected
      ) {
        return;
      }
      setActiveDesktopActions(payload.actions ?? []);
    } catch (cause) {
      if (showError && activeDesktopRefreshSeqRef.current === refreshSeq) {
        setRuntimeNotice(cause instanceof Error ? cause.message : String(cause));
      }
    }
  }

  async function refreshRuntimeRuns(showError = false, target = endpoint) {
    const requestScopeToken = runtimeScopeToken;
    const requestEndpoint = endpoint;
    const requestRuntimeConnected = runtimeConnected;
    const requestSessionId = sessionId;
    const requestProjectRoot = activeRuntimeProjectPath || "";
    const currentScope = runtimeScopeRef.current;
    if (
      currentScope.token !== requestScopeToken
      || target !== requestEndpoint
      || currentScope.endpoint !== requestEndpoint
      || currentScope.runtimeConnected !== requestRuntimeConnected
      || currentScope.sessionId !== requestSessionId
      || currentScope.projectRoot !== requestProjectRoot
    ) {
      return;
    }
    const projectRoot = requestProjectRoot || undefined;
    const includePatch = workspaceDiffReviewOpen;
    const snapshotKey = JSON.stringify([target, requestSessionId || "", projectRoot || "", includePatch ? "patch" : "summary"]);
    if (runtimeSnapshotInFlightRef.current.has(snapshotKey)) {
      runtimeSnapshotDirtyRef.current.add(snapshotKey);
      return;
    }
    const refreshSeq = runtimeRefreshSeqRef.current + 1;
    runtimeRefreshSeqRef.current = refreshSeq;
    const isLatestRefresh = () => {
      const latestScope = runtimeScopeRef.current;
      return runtimeRefreshSeqRef.current === refreshSeq
        && latestScope.token === requestScopeToken
        && latestScope.endpoint === requestEndpoint
        && latestScope.runtimeConnected === requestRuntimeConnected
        && latestScope.sessionId === requestSessionId
        && latestScope.projectRoot === requestProjectRoot;
    };
    if (!requestRuntimeConnected) {
      clearScopedRuntimeProjection();
      activeDesktopRefreshSeqRef.current += 1;
      setActiveDesktopActions([]);
      setAgentApprovals(null);
      return;
    }
    if (!requestSessionId.trim()) {
      clearScopedRuntimeProjection(true);
      await refreshActiveDesktopActionState(showError, target);
      return;
    }
    try {
      const params = {
        sessionId: requestSessionId || undefined,
        projectRoot,
        globalOnly: !projectRoot,
        includePatch,
      };
      let snapshot = await fetchRuntimeSnapshotOnce(snapshotKey, target, params);
      for (let attempt = 0; snapshot.refreshing && attempt < 8; attempt += 1) {
        await new Promise<void>((resolve) => setTimeout(resolve, 200));
        if (!isLatestRefresh() || runtimeSnapshotDirtyRef.current.has(snapshotKey)) {
          return;
        }
        snapshot = await fetchRuntimeSnapshotOnce(snapshotKey, target, params);
      }
      if (!isLatestRefresh() || runtimeSnapshotDirtyRef.current.has(snapshotKey)) {
        return;
      }
      if (snapshot.refreshing) {
        return;
      }
      if (!snapshot.ok && snapshot.error) {
        throw new Error(snapshot.error);
      }
      if (snapshot.workspaceDiff) {
        setWorkspaceDiff(snapshot.workspaceDiff);
        setWorkspaceDiffError(snapshot.workspaceDiff.ok ? "" : snapshot.workspaceDiff.error || t("workspace.diffUnavailable"));
      }
      setAgentApprovals(snapshot.approvals?.approvals ?? []);
      setRuntimeRuns(snapshot.runs?.runs ?? []);
      setDesktopActions(snapshot.desktopActions?.actions ?? []);
      setActiveDesktopActions(snapshot.activeDesktopActions?.actions ?? []);
      setDesktopBridge(snapshot.desktopBridge ?? null);
      setAgentGoals(snapshot.goals?.goals ?? []);
      setAgentProgress(snapshot.progress?.items ?? []);
      const nextQuestions = snapshot.questions?.questions ?? [];
      const scopedSessionId = requestSessionId.trim();
      const normalizeScopedRoot = (value?: string) => normalizeProjectPathKey(value).replace(/[\\]+$/, "");
      const scopedProjectRoot = normalizeScopedRoot(requestProjectRoot);
      setAgentQuestions((current) => retainRecentAgentQuestions([
        ...nextQuestions,
        ...current.filter((question) => {
          const questionSessionId = String(question.sessionId || "").trim();
          const questionProjectRoot = normalizeScopedRoot(question.projectRoot);
          return (scopedSessionId && questionSessionId !== scopedSessionId)
            || (!scopedSessionId && questionSessionId)
            || (scopedProjectRoot && questionProjectRoot !== scopedProjectRoot)
            || (!scopedProjectRoot && questionProjectRoot);
        }),
      ]));
      notifyPendingAgentQuestions(nextQuestions);
      setAgentMemory(snapshot.memory?.memories ?? []);
      setMemoryReviewUnreadCount(Math.max(0, Number(snapshot.memoryReview?.unreadCount) || 0));
      setMemoryReviewNeedsAttention(snapshot.memoryReview?.needsAttention === true);
      setRuntimeRunsError("");
    } catch (cause) {
      if (!isLatestRefresh()) {
        return;
      }
      const message = cause instanceof Error ? cause.message : String(cause);
      setRuntimeRunsError(message);
      if (showError) {
        setRuntimeNotice(message);
      }
    } finally {
      if (runtimeSnapshotDirtyRef.current.delete(snapshotKey) && isLatestRefresh()) {
        void refreshRuntimeRunsRef.current?.(false, target);
      }
    }
  }
  refreshRuntimeRunsRef.current = refreshRuntimeRuns;

  function toggleWorkspaceDiffReview() {
    setWorkspaceDiffReviewOpen((open) => {
      const next = !open;
      if (next && runtimeConnected && !workspaceDiff?.patch) {
        void refreshWorkspaceDiff(false, true);
      }
      return next;
    });
  }

  function prependDesktopAction(action: AgentDesktopAction) {
    const actionId = action.actionId || action.id || "";
    setDesktopActions((items) => [action, ...items.filter((item) => !actionId || (item.actionId || item.id || "") !== actionId)].slice(0, 8));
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
      await refreshRuntimeRuns(false);
      setRuntimeNotice("");
    } catch (cause) {
      const message = cause instanceof Error ? cause.message : String(cause);
      setRuntimeNotice(message);
      setError(message);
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
    if (allowOutOfScope) {
      setAgentQuestions((items) => retainRecentAgentQuestions([question, ...items.filter((item) => item.questionId !== question.questionId)]));
      return;
    }
    const scope = runtimeScopeRef.current;
    const scopedSessionId = scope.sessionId.trim();
    const questionSessionId = String(question.sessionId || "").trim();
    if ((scopedSessionId && questionSessionId !== scopedSessionId) || (!scopedSessionId && questionSessionId)) {
      return;
    }
    const normalizeScopedRoot = (value?: string) => normalizeProjectPathKey(value).replace(/[\\]+$/, "");
    const scopedProjectRoot = normalizeScopedRoot(scope.projectRoot);
    const questionProjectRoot = normalizeScopedRoot(question.projectRoot);
    if ((scopedProjectRoot && questionProjectRoot !== scopedProjectRoot) || (!scopedProjectRoot && questionProjectRoot)) {
      return;
    }
    setAgentQuestions((items) => retainRecentAgentQuestions([question, ...items.filter((item) => item.questionId !== question.questionId)]));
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
        const resolvedTurnId = runTurnId || patchTurnId || run.turnId;
        const nextStep = patch.nextStep || run.nextStep;
        const completedAt = patch.completedAt || run.completedAt;
        if (
          nextStatus === run.status
          && nextDispatchStopped === run.dispatchStopped
          && nextWriteExecuted === run.unityWriteMayHaveExecuted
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
    loadingUnityStatus,
    runtimeRuns,
    runtimeAttention,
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
    unityRefreshError,
    runtimeNotice,
    setRuntimeNotice,
    refreshUnityStatus,
    refreshWorkspaceDiff,
    refreshRuntimeRuns,
    toggleWorkspaceDiffReview,
    prependDesktopAction,
    cancelDesktopAction,
    upsertAgentGoal,
    upsertAgentProgress,
    upsertAgentQuestion,
    notifyPendingAgentQuestions,
    updateAgentQuestionContinuation,
    patchRuntimeRun,
    upsertAgentMemory,
  };
}
