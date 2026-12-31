import { useLayoutEffect, useState } from "react";
import { AgentApproval, AppBootstrap, refreshUnityReadiness } from "../lib/api";
import { useRuntimeSnapshot } from "../features/runtime/use-runtime-snapshot";
import { useQuestionNotifications } from "../features/attention/use-question-notifications";
import { useRuntimeNotifications } from "../features/attention/use-runtime-notifications";

type UseRuntimeWorkspaceParams = {
  endpoint: string;
  runtimeConnected: boolean;
  sessionId: string;
  activeRuntimeProjectPath: string;
  sending: boolean;
  pendingApprovals: number;
  applyConfirmedHealth: (target: string, health: AppBootstrap["health"]) => void;
  setAgentApprovals: (approvals: AgentApproval[] | null) => void;
  setError: (message: string) => void;
  chatForSessionId?: (sessionId: string) => { id: string; title: string } | undefined;
};

export function useRuntimeWorkspace({
  endpoint,
  runtimeConnected,
  sessionId,
  activeRuntimeProjectPath,
  sending,
  pendingApprovals,
  applyConfirmedHealth,
  setAgentApprovals,
  setError,
  chatForSessionId,
}: UseRuntimeWorkspaceParams) {
  const notifyPendingAgentQuestions = useQuestionNotifications(chatForSessionId);
  const [loadingUnityStatus, setLoadingUnityStatus] = useState(false);
  const [unityRefreshError, setUnityRefreshError] = useState("");
  const [runtimeNotice, setRuntimeNotice] = useState("");
  const snapshot = useRuntimeSnapshot({
    endpoint, runtimeConnected, sessionId, activeRuntimeProjectPath, sending, pendingApprovals,
    applyApprovals: setAgentApprovals, notifyPendingAgentQuestions, reportNotice: setRuntimeNotice, reportError: setError,
  });
  const { runtimeRuns } = snapshot;
  useLayoutEffect(() => setUnityRefreshError(""), [runtimeConnected, endpoint, sessionId, activeRuntimeProjectPath]);
  const { runtimeAttention, refreshRuntimeNotifications } = useRuntimeNotifications(endpoint, runtimeConnected, runtimeRuns, chatForSessionId, setRuntimeNotice);

  async function refreshUnityStatus(target = endpoint) {
    if (!runtimeConnected || loadingUnityStatus) {
      return;
    }
    setLoadingUnityStatus(true);
    try {
      const payload = await refreshUnityReadiness(target);
      applyConfirmedHealth(target, payload.health);
      setUnityRefreshError("");
    } catch (cause) {
      const message = cause instanceof Error ? cause.message : String(cause);
      setUnityRefreshError(message);
    } finally {
      setLoadingUnityStatus(false);
    }
  }

  return {
    ...snapshot,
    runtimeAttention,
    refreshRuntimeNotifications,
    runtimeNotice,
    setRuntimeNotice,
    notifyPendingAgentQuestions,
    loadingUnityStatus,
    unityRefreshError,
    refreshUnityStatus,
  };
}
