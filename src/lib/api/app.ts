import { ApiError, hasTauriInternals, invokeTauriWithAbort, requestJson } from "./http";
import type { AdvancedSettingsState, ApiConfig, AppBootstrap, AppHealth, AppSessionHandshake, DeveloperOptionsChallenge, DiagnosticLogLevel, DiagnosticsStatus, DoctorFixMode, DoctorFixResult, DoctorReport, PermissionState, ProjectSelectionState, ProjectSnapshot, ProviderApiType, ProviderCapabilityKey, ProviderGatewayConfig, ProviderModelInfo, ScopedUnityReadiness, SupportBundlePreview, SupportBundleResult, SupportFeedbackPreview, UnityMcpRepairResult, UnityReadinessRefresh, VisionConfig, WorkspaceDiffSummary } from "./types";

export async function fetchBootstrap(
  endpoint: string,
  options: { refreshProjects?: boolean; deferAgentCatalog?: boolean; includeContinuations?: boolean } = {},
): Promise<AppBootstrap> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort<AppBootstrap>("fetch_app_bootstrap", {
      request: {
        refreshProjects: Boolean(options.refreshProjects),
        deferAgentCatalog: Boolean(options.deferAgentCatalog),
        includeContinuations: options.includeContinuations,
        timeoutMs: 30000,
      },
    });
  }
  const url = new URL(`${endpoint}/api/app/bootstrap`);
  if (options.refreshProjects) {
    url.searchParams.set("refreshProjects", "true");
  }
  if (options.deferAgentCatalog) {
    url.searchParams.set("deferAgentCatalog", "true");
  }
  if (options.includeContinuations === false) {
    url.searchParams.set("includeContinuations", "false");
  }
  return requestJson<AppBootstrap>(url.toString(), { preferTauriIpc: true });
}

export function fetchRuntimeContinuations(endpoint: string, signal: AbortSignal): Promise<Array<Record<string, unknown>>> {
  if (hasTauriInternals()) return invokeTauriWithAbort("fetch_runtime_continuations", {}, signal);
  return requestJson(`${endpoint}/api/app/runtime/continuations`, { signal });
}

export async function fetchAppHealth(endpoint: string): Promise<AppHealth> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort<AppHealth>("fetch_app_health", {
      request: { timeoutMs: 20000 },
    });
  }
  return requestJson<AppHealth>(`${endpoint}/api/health`, { timeoutMs: 20000 });
}

export async function refreshProjects(endpoint: string): Promise<ProjectSnapshot> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort<ProjectSnapshot>("refresh_projects", {
      request: { timeoutMs: 30000 },
    });
  }
  return requestJson<ProjectSnapshot>(`${endpoint}/api/projects/refresh`, { method: "POST", timeoutMs: 30000 });
}

export async function selectUnityProject(endpoint: string, projectPath: string): Promise<ProjectSelectionState> {
  const request = { projectPath, timeoutMs: 20000 };
  if (hasTauriInternals()) {
    return invokeTauriWithAbort<ProjectSelectionState>("select_unity_project", { request });
  }
  return requestJson<ProjectSelectionState>(`${endpoint}/api/state`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ projectPath }),
    timeoutMs: 20000,
  });
}

function requestUnityReadiness<T>(endpoint: string, projectPath?: string, signal?: AbortSignal): Promise<T> {
  const scope = projectPath === undefined ? undefined : { projectPath };
  if (hasTauriInternals()) {
    return invokeTauriWithAbort<T>("refresh_unity_readiness", { request: { ...scope, timeoutMs: 20000 } }, signal);
  }
  return requestJson<T>(`${endpoint}/api/app/unity/readiness/refresh`, {
    method: "POST",
    ...(scope && { headers: { "Content-Type": "application/json" }, body: JSON.stringify(scope) }),
    timeoutMs: 20000,
    signal,
  });
}

export function refreshUnityReadiness(endpoint: string): Promise<UnityReadinessRefresh> {
  return requestUnityReadiness<UnityReadinessRefresh>(endpoint);
}

export function fetchScopedUnityReadiness(endpoint: string, projectPath: string, signal: AbortSignal): Promise<ScopedUnityReadiness> {
  return requestUnityReadiness<ScopedUnityReadiness>(endpoint, projectPath, signal);
}

export async function fetchAppSession(endpoint: string): Promise<AppSessionHandshake> {
  return requestJson<AppSessionHandshake>(`${endpoint}/api/app/session`, { timeoutMs: 5000 });
}

export async function fetchWorkspaceDiff(endpoint: string, root = "", includePatch = false): Promise<WorkspaceDiffSummary> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort<WorkspaceDiffSummary>("fetch_workspace_diff", {
      request: { root: root.trim() || undefined, includePatch, timeoutMs: 30000 },
    });
  }
  const url = new URL(`${endpoint}/api/app/workspace/diff`);
  if (root.trim()) {
    url.searchParams.set("root", root.trim());
  }
  if (includePatch) {
    url.searchParams.set("includePatch", "true");
  }
  return requestJson<WorkspaceDiffSummary>(url.toString(), { preferTauriIpc: true });
}

export async function fetchDoctor(endpoint: string, projectPath?: string): Promise<DoctorReport> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort<DoctorReport>("fetch_doctor", {
      request: { projectPath, timeoutMs: 30000 },
    });
  }
  const url = new URL(`${endpoint}/api/app/doctor`);
  if (projectPath !== undefined) {
    url.searchParams.set("projectPath", projectPath);
  }
  return requestJson<DoctorReport>(url.toString());
}

export async function fixDoctorCheck(
  endpoint: string,
  checkId: string,
  request: { mode?: DoctorFixMode; projectPath?: string } = {},
): Promise<DoctorFixResult> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort<DoctorFixResult>("fix_doctor_check", {
      request: { checkId, ...request, timeoutMs: 120000 },
    });
  }
  return requestJson<DoctorFixResult>(`${endpoint}/api/app/doctor/fix/${encodeURIComponent(checkId)}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(request),
    timeoutMs: 120000,
  });
}

export async function repairUnityMcpBridge(
  endpoint: string,
  request: { projectPath?: string; allowUnityRelaunch?: boolean; waitSeconds?: number; closeTimeoutSeconds?: number } = {},
): Promise<UnityMcpRepairResult> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort<UnityMcpRepairResult>("repair_unity_mcp_bridge", {
      request: { ...request, timeoutMs: 120000 },
    });
  }
  return requestJson<UnityMcpRepairResult>(`${endpoint}/api/app/doctor/unity-mcp/repair`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(request),
  });
}

export async function fetchDiagnostics(endpoint: string): Promise<DiagnosticsStatus> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort<DiagnosticsStatus>("fetch_diagnostics", {
      request: { timeoutMs: 30000 },
    });
  }
  return requestJson<DiagnosticsStatus>(`${endpoint}/api/app/diagnostics`);
}

export async function reportChatStorageFailure(cause: unknown): Promise<void> {
  const error = cause instanceof Error ? cause : undefined;
  const failure = {
    name: error?.name ?? typeof cause,
    message: error?.message ?? String(cause),
    stack: error?.stack,
    status: cause instanceof ApiError ? cause.status : undefined,
    code: cause instanceof ApiError ? cause.code : undefined,
  };
  if (hasTauriInternals()) {
    await invokeTauriWithAbort("report_chat_storage_failure", { failure });
    return;
  }
  console.error("Frontend chat storage failed.", cause);
}

export async function updateDiagnostics(
  endpoint: string,
  request: { logLevel?: DiagnosticLogLevel; debugLogging?: boolean },
): Promise<DiagnosticsStatus> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort<DiagnosticsStatus>("update_diagnostics", {
      request: { ...request, timeoutMs: 30000 },
    });
  }
  return requestJson<DiagnosticsStatus>(`${endpoint}/api/app/diagnostics`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(request),
  });
}

export async function exportSupportBundle(endpoint: string, request: { includeFullPaths?: boolean; logLimit?: number } = {}): Promise<SupportBundleResult> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort<SupportBundleResult>("export_support_bundle", {
      request: { ...request, timeoutMs: 120000 },
    });
  }
  return requestJson<SupportBundleResult>(`${endpoint}/api/app/support-bundle`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(request),
  });
}

export async function previewSupportFeedback(
  endpoint: string,
  request: { summary?: string; steps?: string; expected?: string; actual?: string; supportBundleAvailable?: boolean },
): Promise<SupportFeedbackPreview> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort<SupportFeedbackPreview>("preview_support_feedback", {
      request: { body: request, timeoutMs: 30_000 },
    });
  }
  return requestJson<SupportFeedbackPreview>(`${endpoint}/api/app/support-feedback/preview`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(request),
  });
}

export async function previewLatestSupportBundle(endpoint: string): Promise<SupportBundlePreview> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort<SupportBundlePreview>("preview_support_bundle", {
      request: { timeoutMs: 30_000 },
    });
  }
  return requestJson<SupportBundlePreview>(`${endpoint}/api/app/support-feedback/bundle-preview`);
}

export async function openSupportFeedbackPage(): Promise<void> {
  if (hasTauriInternals()) {
    await invokeTauriWithAbort<void>("open_support_feedback_url", {});
    return;
  }
  const anchor = document.createElement("a");
  anchor.href = "https://github.com/ayyitong888/VRCForge/issues/new?template=bug_report.yml";
  anchor.target = "_blank";
  anchor.rel = "noopener noreferrer";
  anchor.click();
}

export async function updatePermission(
  endpoint: string,
  executionMode: PermissionState["executionMode"],
  acknowledgeRoslynRisk = false,
): Promise<{ ok: boolean; permission: PermissionState }> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort<{ ok: boolean; permission: PermissionState }>("update_permission_mode", {
      request: { execution_mode: executionMode, acknowledge_roslyn_risk: acknowledgeRoslynRisk, timeoutMs: 30000 },
    });
  }
  return requestJson(`${endpoint}/api/app/permission`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      execution_mode: executionMode,
      acknowledge_roslyn_risk: acknowledgeRoslynRisk,
    }),
  });
}

export async function fetchAdvancedSettings(
  endpoint: string,
): Promise<{ ok: boolean; schema: string; settings: AdvancedSettingsState }> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("fetch_advanced_settings", {
      request: { timeoutMs: 15000 },
    });
  }
  return requestJson(`${endpoint}/api/app/advanced-settings`, { timeoutMs: 15000 });
}

export async function beginDeveloperOptionsChallenge(endpoint: string): Promise<DeveloperOptionsChallenge> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort<DeveloperOptionsChallenge>("begin_developer_options_challenge", {
      request: { timeoutMs: 15000 },
    });
  }
  return requestJson<DeveloperOptionsChallenge>(`${endpoint}/api/app/advanced-settings/developer-challenge`, {
    method: "POST",
    timeoutMs: 15000,
  });
}

export async function cancelDeveloperOptionsChallenge(
  endpoint: string,
  challengeId: string,
): Promise<{ ok: boolean; schema?: string; cancelled?: boolean }> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("cancel_developer_options_challenge", {
      request: { challengeId, timeoutMs: 15000 },
    });
  }
  return requestJson(
    `${endpoint}/api/app/advanced-settings/developer-challenge/${encodeURIComponent(challengeId)}`,
    { method: "DELETE", timeoutMs: 15000 },
  );
}

export async function updateAdvancedSettings(
  endpoint: string,
  settings: Pick<
    AdvancedSettingsState,
    "developerOptionsEnabled" | "computerUseEnabled" | "backgroundGoalNotificationsEnabled"
  > & {
    developerChallengeId?: string;
    desktopAppChoice?: { actionId: string; app: string; choice: string };
    removeDesktopApp?: string;
  },
): Promise<{ ok: boolean; schema: string; settings: AdvancedSettingsState }> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("update_advanced_settings", {
      request: { ...settings, timeoutMs: 30000 },
    });
  }
  return requestJson(`${endpoint}/api/app/advanced-settings`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(settings),
  });
}

export async function updateApiConfig(
  endpoint: string,
  config: { provider: string; api_key: string; base_url?: string; model?: string; api_type?: ProviderApiType; thinking_level?: string; gateway?: ProviderGatewayConfig },
) {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort<{ ok?: boolean; apiConfig: ApiConfig; visionConfig?: VisionConfig }>("update_api_config", {
      request: { ...config, timeoutMs: 30000 },
    });
  }
  return requestJson<{ ok?: boolean; apiConfig: ApiConfig; visionConfig?: VisionConfig }>(`${endpoint}/api/config`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(config),
  });
}

export type ModelContextWindow = {
  provider: string;
  model: string;
  contextWindow: string;
  contextWindowSource: "official" | "user" | "default";
  userContextWindow: string | null;
};

export function fetchModelContextWindow(endpoint: string, provider: string, model: string, signal?: AbortSignal) {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort<ModelContextWindow>("fetch_model_context_window", {
      request: { provider, model, timeoutMs: 10000 },
    }, signal);
  }
  const query = new URLSearchParams({ provider, model });
  return requestJson<ModelContextWindow>(`${endpoint}/api/app/models/context-window?${query}`, { signal });
}

export function updateModelContextWindow(endpoint: string, provider: string, model: string, contextWindow: string | null) {
  const request = { provider, model, contextWindow };
  if (hasTauriInternals()) {
    return invokeTauriWithAbort<ModelContextWindow>("update_model_context_window", {
      request: { ...request, timeoutMs: 30000 },
    });
  }
  return requestJson<ModelContextWindow>(`${endpoint}/api/app/models/context-window`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(request),
  });
}

export async function updateVisionConfig(
  endpoint: string,
  config: { provider: string; api_key: string; base_url?: string; model?: string; api_type?: ProviderApiType; enabled: boolean; gateway?: ProviderGatewayConfig },
) {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort<{ ok?: boolean; apiConfig: ApiConfig; visionConfig: VisionConfig }>("update_vision_config", {
      request: { ...config, timeoutMs: 30000 },
    });
  }
  return requestJson<{ ok?: boolean; apiConfig: ApiConfig; visionConfig: VisionConfig }>(`${endpoint}/api/config/vision`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(config),
  });
}

export type ProviderModelList = {
  provider: string;
  providerLabel?: string;
  baseUrl?: string;
  models: ProviderModelInfo[];
  modelCount: number;
  selectedModel?: string;
  api_type?: ProviderApiType;
  apiType?: ProviderApiType;
  resolvedApiType?: Exclude<ProviderApiType, "auto">;
  supportedApiTypes?: ProviderApiType[];
  capabilities?: ProviderCapabilityKey[];
  capabilitySource?: string;
  modelRegistrySchema?: string;
};

export type ProviderTestResult = {
  ok: boolean;
  /** Stable non-secret binding for the credential used by this probe. */
  credentialFingerprint?: string;
  status: "ok" | "warning" | "error" | "skipped" | string;
  capability: "text" | "structured" | "vision" | string;
  provider: string;
  providerLabel?: string;
  model?: string;
  apiType?: ProviderApiType | string;
  resolvedApiType?: ProviderApiType | string;
  message: string;
  responsePreview?: string;
  skipped?: boolean;
  recommendedModel?: string;
  recommendedApiType?: ProviderApiType | string;
  attempts?: Array<{
    model: string;
    apiType: ProviderApiType | string;
    status: "verified" | "failed" | "unsupported" | string;
    message?: string;
  }>;
};

export type ProviderReasoningVariants = {
  schema: "vrcforge.reasoning_variants.v1" | string;
  provider: string;
  model: string;
  apiType?: ProviderApiType | string;
  resolvedApiType?: ProviderApiType | string;
  transport: string;
  defaultKey: "default" | string;
  variants: Array<{
    key: string;
    level: string;
    displayKey: string;
    requestMode: string;
  }>;
};

export async function fetchProviderModels(
  endpoint: string,
  config: { provider: string; api_key?: string; base_url?: string; model?: string; api_type?: ProviderApiType; gateway?: ProviderGatewayConfig },
): Promise<ProviderModelList> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort<ProviderModelList>("fetch_provider_models", {
      request: { ...config, timeoutMs: 30000 },
    });
  }
  return requestJson(`${endpoint}/api/models`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(config),
  });
}

export async function fetchReasoningVariants(
  endpoint: string,
  request: { provider: string; model: string; api_type?: ProviderApiType },
): Promise<ProviderReasoningVariants> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort<ProviderReasoningVariants>("fetch_reasoning_variants", {
      request: { ...request, timeoutMs: 10000 },
    });
  }
  return requestJson<ProviderReasoningVariants>(`${endpoint}/api/app/provider/reasoning-variants`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(request),
    timeoutMs: 10000,
  });
}

export async function testProviderCapability(
  endpoint: string,
  request: { provider: string; api_key?: string; base_url?: string; model?: string; api_type?: ProviderApiType; thinking_level?: string; capability: "text" | "structured" | "vision"; gateway?: ProviderGatewayConfig },
): Promise<ProviderTestResult> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort<ProviderTestResult>("test_provider_capability", {
      request: { ...request, timeoutMs: 30000 },
    });
  }
  return requestJson<ProviderTestResult>(`${endpoint}/api/app/provider/test`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(request),
  });
}

export type DataRootInfo = {
  path: string;
  writable: boolean;
  inProgramFiles: boolean;
  migrated: boolean;
  pendingPath?: string;
  startupError?: string;
  environmentManaged?: boolean;
  retainedRoots?: { path: string; bytes: number; sizeComplete: boolean; containsLiveData: boolean }[];
  split?: {
    currentPath: string;
    targetPath: string;
    currentItems: string[];
    targetItems: string[];
    conflicts: string[];
  } | null;
};

export type DataRootUpdateResult = {
  ok: boolean;
  errors: string[];
  migrated: string[];
  dataRoot?: DataRootInfo;
};

export async function fetchDataRoot(endpoint: string): Promise<DataRootInfo> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort<DataRootInfo>("fetch_data_root", {
      request: { timeoutMs: 30000 },
    });
  }
  return requestJson<DataRootInfo>(`${endpoint}/api/app/settings/data-root`);
}

export async function updateDataRoot(endpoint: string, path: string, adoptExisting = false): Promise<DataRootUpdateResult> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort<DataRootUpdateResult>("update_data_root", {
      request: { path, adoptExisting, timeoutMs: 120000 },
    });
  }
  return requestJson<DataRootUpdateResult>(`${endpoint}/api/app/settings/data-root`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ path, adoptExisting }),
    timeoutMs: 120000,
  });
}

/**
 * Permanently delete a chat's native runtime history. The backend keys its
 * runtime sessions by the session id echoed from the agent run (chat.sessionId),
 * so the path parameter must be the runtime session id — not the client chat id.
 */
export async function deleteChatPermanentlyApi(
  endpoint: string,
  chatId: string,
): Promise<{ ok: boolean; removed?: boolean }> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort<{ ok: boolean; removed?: boolean }>("delete_chat_permanently", {
      request: { chatId, timeoutMs: 30000 },
    });
  }
  return requestJson<{ ok: boolean; removed?: boolean }>(
    `${endpoint}/api/app/agent/chats/${encodeURIComponent(chatId)}`,
    { method: "DELETE", timeoutMs: 30000 },
  );
}
