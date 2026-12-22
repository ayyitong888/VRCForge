import { lazy, useEffect, useLayoutEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { fetchDoctor, type ChatRecoveryMarker, type DoctorReport, type DoctorUnityReadiness } from "../../lib/api";
import { formatPayload } from "../../lib/conversation-utils";
import { normalizeProjectPathKey } from "../../lib/project-path";
import { useDoctorFixController } from "./use-doctor-fix-controller";

const DoctorWorkspace = lazy(() =>
  import("../../components/doctor/doctor-workspace").then((module) => ({ default: module.DoctorWorkspace })),
);

type DoctorWorkspaceInputs = {
  active: boolean;
  showDoctor: () => void;
  endpoint: string;
  projectPath: string;
  runtimeConnected: boolean;
  startRuntime: () => Promise<string | null>;
  clearStartupIssue: () => void;
  refreshWithRetry: (endpoint: string) => Promise<unknown>;
  setError: (message: string) => void;
  actionErrorMessage: (key: string, cause: unknown) => string;
  chatRecoveries: ChatRecoveryMarker[];
  chatPersistenceBlocked: boolean;
  resolvingChatStorageConflict: boolean;
  reloadChatStorageState: () => Promise<boolean>;
  resolveChatStorageConflict: () => Promise<boolean>;
  reportChatSaveError: (cause: unknown) => void;
  exportingSupportBundle: boolean;
  createSupportBundle: () => Promise<string | undefined>;
  developerOptionsEnabled: boolean;
  openGeneralSettings: () => void;
  onUnityReadiness: (payload: DoctorUnityReadiness) => void;
};

export function useDoctorWorkspace({
  active, showDoctor, endpoint, projectPath, runtimeConnected, startRuntime, clearStartupIssue,
  refreshWithRetry, setError, actionErrorMessage, chatRecoveries, chatPersistenceBlocked,
  resolvingChatStorageConflict, reloadChatStorageState, resolveChatStorageConflict, reportChatSaveError,
  exportingSupportBundle, createSupportBundle, developerOptionsEnabled, openGeneralSettings,
  onUnityReadiness,
}: DoctorWorkspaceInputs) {
  const { t } = useTranslation();
  const scope = JSON.stringify([endpoint, normalizeProjectPathKey(projectPath)]);
  const currentScope = useRef(scope);
  const requestId = useRef(0);
  const [report, setReport] = useState<DoctorReport | null>(null);
  const [loadingDoctor, setLoadingDoctor] = useState(false);
  const [feedback, setFeedback] = useState<{ message: string; tone: "ok" | "warn" | "danger" } | null>(null);

  useLayoutEffect(() => {
    currentScope.current = scope;
    requestId.current++;
    setReport(null);
    setLoadingDoctor(false);
    setFeedback(null);
  }, [scope]);

  function openDoctor() {
    showDoctor();
    setError("");
    if (!runtimeConnected || active) void loadDoctor();
  }

  useEffect(() => {
    if (active && runtimeConnected) void loadDoctor();
  }, [active, runtimeConnected, endpoint, projectPath]);

  async function loadDoctor() {
    if (currentScope.current !== scope) return;
    const request = ++requestId.current;
    setLoadingDoctor(true);
    setFeedback(null);
    try {
      const target = runtimeConnected ? endpoint : await startRuntime();
      if (!target || request !== requestId.current) return;
      const payload = await fetchDoctor(target, projectPath);
      if (request !== requestId.current) return;
      const { unityReadiness, ...visibleReport } = payload;
      if (unityReadiness) onUnityReadiness({ projectPath, components: unityReadiness.components });
      setReport(visibleReport);
      clearStartupIssue();
    } catch (cause) {
      if (request === requestId.current) setError(actionErrorMessage("appActionError.loadDoctor", cause));
    } finally {
      if (request === requestId.current) setLoadingDoctor(false);
    }
  }

  async function refreshDoctorAndChatRecovery() {
    if (chatPersistenceBlocked || chatRecoveries.length > 0) {
      try {
        await reloadChatStorageState();
      } catch (cause) {
        reportChatSaveError(cause);
        return;
      }
    }
    await loadDoctor();
  }

  const { fixingCheckId, lastFixResult, fixCheck } = useDoctorFixController({
    endpoint,
    projectPath,
    onRefresh: async (result) => {
      if (result.checkId === "session.storage") await reloadChatStorageState();
      await loadDoctor();
      if (currentScope.current === scope) await refreshWithRetry(endpoint);
    },
    onMessage: (message, tone) => setFeedback({ message, tone }),
    onError: (message, checkId) => {
      if (checkId === "session.storage") {
        if (message) reportChatSaveError(new Error(message));
      } else {
        setError(message);
      }
    },
  });

  async function copyReport() {
    if (!report) return;
    try {
      await navigator.clipboard.writeText(JSON.stringify(report, null, 2));
      if (currentScope.current === scope) setFeedback({ message: t("doctor.copiedSummary"), tone: "ok" });
    } catch (cause) {
      if (currentScope.current === scope) setError(actionErrorMessage("appActionError.copyDoctor", cause));
    }
  }

  async function exportSupportBundle() {
    setFeedback(null);
    const message = await createSupportBundle();
    if (message && currentScope.current === scope) setFeedback({ message, tone: "ok" });
  }

  const doctorWorkspace = active ? (
    <DoctorWorkspace
      key={scope}
      report={report}
      loading={loadingDoctor}
      message={feedback?.message ?? ""}
      messageTone={feedback?.tone ?? "ok"}
      fixingCheckId={fixingCheckId}
      lastFixResult={lastFixResult}
      chatRecoveries={chatRecoveries}
      chatPersistenceBlocked={chatPersistenceBlocked}
      resolvingChatStorageConflict={resolvingChatStorageConflict}
      exportingSupportBundle={exportingSupportBundle}
      developerOptionsEnabled={developerOptionsEnabled}
      onRefresh={refreshDoctorAndChatRecovery}
      onFix={(checkId, mode) => {
        if (report) void fixCheck(checkId, mode);
      }}
      onResolveChatConflict={() => void resolveChatStorageConflict().catch(reportChatSaveError)}
      onOpenSettings={openGeneralSettings}
      onExportSupportBundle={exportSupportBundle}
      onCopy={copyReport}
      formatPayload={formatPayload}
    />
  ) : null;

  return { openDoctor, loadingDoctor, doctorWorkspace };
}
