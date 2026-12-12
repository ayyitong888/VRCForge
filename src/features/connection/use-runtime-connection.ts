import { invoke } from "@tauri-apps/api/core";
import { listen } from "@tauri-apps/api/event";
import { useCallback, useEffect, useRef, useState, type Dispatch, type SetStateAction } from "react";
import { useTranslation } from "react-i18next";
import { FALLBACK_ENDPOINT, isRuntimeSessionVerificationError, isTauriRuntime } from "../../lib/app-runtime";
import { isStartupSimulation, reportStartupStatus, type BackendStartupStatus } from "../../lib/startup-splash";
import {
  fetchAppHealth, fetchAppSession, fetchBootstrap, refreshProjects, setAppSessionToken,
  type AppBootstrap, type ProjectSnapshot,
} from "../../lib/api";

type BackendStartResult = {
  endpoint: string;
  started: boolean;
  already_running: boolean;
  mode: string;
  message: string;
  startupStatus?: BackendStartupStatus;
};

const PROJECT_SNAPSHOT_CACHE_KEY = "vrcforge_project_snapshot_cache";

function loadCachedProjectSnapshot(): ProjectSnapshot | null {
  try {
    const raw = window.localStorage.getItem(PROJECT_SNAPSHOT_CACHE_KEY);
    if (!raw) {
      return null;
    }
    const parsed = JSON.parse(raw) as ProjectSnapshot;
    return parsed && typeof parsed === "object" && Array.isArray(parsed.projects) ? parsed : null;
  } catch {
    return null;
  }
}

function cacheProjectSnapshot(snapshot: ProjectSnapshot): void {
  try {
    window.localStorage.setItem(PROJECT_SNAPSHOT_CACHE_KEY, JSON.stringify(snapshot));
  } catch {
    // A blocked or full preference store must not delay startup.
  }
}

export function useRuntimeConnection({ setError, onEndpointChanged, actionErrorMessage }: {
  setError: Dispatch<SetStateAction<string>>;
  onEndpointChanged: () => void;
  actionErrorMessage: (key: string, cause: unknown) => string;
}) {
  const { t } = useTranslation();
  const [endpoint, setEndpoint] = useState(FALLBACK_ENDPOINT);
  const [bootstrap, setBootstrap] = useState<AppBootstrap | null>(null);
  const [cachedProjectSnapshot, setCachedProjectSnapshot] = useState<ProjectSnapshot | null>(() => loadCachedProjectSnapshot());
  const [loading, setLoading] = useState(false);
  const [backgroundRuntimeReady, setBackgroundRuntimeReady] = useState(false);
  const [startupIssue, setStartupIssue] = useState("");
  const runtimeStartingRef = useRef(false);
  const startupLaunchStartedAtRef = useRef<number | null>(null);
  const backendReadyStatusRef = useRef<"idle" | "starting" | "ready" | "error">("idle");
  const backendReadyFailureRef = useRef<Error>();
  const backendStartupReceiptRef = useRef<{ attempt: number; sequence: number }>();
  const backendReadyEndpointRef = useRef(endpoint);
  const backendReadyWaitersRef = useRef<
    Array<{
      resolve: (endpoint: string) => void;
      reject: (error: Error) => void;
    }>
  >([]);
  const healthRefreshInFlightRef = useRef(false);
  const projectRefreshInFlightRef = useRef(false);
  const bootstrapRequestSequenceRef = useRef(0);
  const bootstrapForegroundRequestRef = useRef(0);
  const bootstrapSilentRefreshPromiseRef = useRef<Promise<void> | null>(null);
  const bootstrapSilentPendingTargetRef = useRef<string | null>(null);
  const runtimeConnected = Boolean(bootstrap?.ok);
  const [loadingProjects, setLoadingProjects] = useState(false);
  const latestScan = useRef<ProjectSnapshot>();
  const isCurrentEndpoint = useCallback((target: string) => target === backendReadyEndpointRef.current, []);

  const applyConfirmedHealth = useCallback((target: string, health: AppBootstrap["health"]) => {
    if (isCurrentEndpoint(target)) setBootstrap((current) => current ? { ...current, health } : current);
  }, [isCurrentEndpoint]);

  function applyPermission(target: string, permission: AppBootstrap["permission"]) {
    if (isCurrentEndpoint(target)) setBootstrap((current) => current ? { ...current, permission } : current);
  }

  function applyAdvancedSettings(target: string, advancedSettings: AppBootstrap["advancedSettings"]) {
    if (isCurrentEndpoint(target)) setBootstrap((current) => current ? { ...current, advancedSettings } : current);
  }

  function updateAgentConnection(component: AppBootstrap["health"]["components"][string]) {
    setBootstrap((current) => current ? {
      ...current,
      health: {
        ...current.health,
        components: { ...current.health.components, externalAgentConnection: component },
      },
    } : current);
  }

  function rememberProjects(projects: ProjectSnapshot) {
    setCachedProjectSnapshot(projects);
    cacheProjectSnapshot(projects);
  }

  function acceptBootstrap(payload: AppBootstrap, scanAtRequest: ProjectSnapshot | undefined) {
    // A manual scan can finish while the cached startup response is still in flight.
    const projects = latestScan.current;
    if (projects && projects !== scanAtRequest) {
      setBootstrap({ ...payload, health: { ...payload.health, projects } });
    } else {
      setBootstrap(payload);
      if (payload.health.projects) rememberProjects(payload.health.projects);
    }
    setStartupIssue("");
  }

  useEffect(() => {
    if (isStartupSimulation) return;
    if (!isTauriRuntime()) {
      void startRuntime({ waitForBootstrap: false });
      return;
    }
    let active = true;
    let unlistenStartStatus: (() => void) | null = null;
    void listen<BackendStartupStatus>("vrcforge-backend-start-status", (event) => {
      if (!active) {
        return;
      }
      handleBackendStartStatus(event.payload);
    })
      .then((unlisten) => {
        if (active) {
          unlistenStartStatus = unlisten;
          void startRuntime({ waitForBootstrap: false });
        } else {
          unlisten();
        }
      })
      .catch(() => {
        if (active) {
          void startRuntime({ waitForBootstrap: false });
        }
      });
    return () => {
      active = false;
      unlistenStartStatus?.();
    };
  }, []);

  function refreshStartupInBackground(target: string, options: { refreshProjects?: boolean } = {}) {
    void refreshStartupWithMetrics(target, options).catch((cause) => {
      const message = cause instanceof Error ? cause.message : String(cause);
      setStartupIssue(message);
    });
  }

  async function refreshStartupWithMetrics(target: string, options: { refreshProjects?: boolean } = {}) {
    const startedAt = performance.now();
    try {
      await refreshWithRetry(target, options);
    } finally {
      const metrics = ((window as any).__vrcforgeStartupMetrics ||= {});
      metrics.bootstrapRefreshMs ??= Math.round(performance.now() - startedAt);
    }
  }

  function resolveBackendReady(target: string, status?: string) {
    backendReadyStatusRef.current = "ready";
    backendReadyEndpointRef.current = target;
    setBackgroundRuntimeReady(true);
    reportStartupStatus({ ok: true, status: "ready" });
    const startedAt = startupLaunchStartedAtRef.current;
    const metrics = ((window as any).__vrcforgeStartupMetrics ||= {});
    metrics.backendReadyEventMs = startedAt === null ? null : Math.round(performance.now() - startedAt);
    metrics.backendReadyMode = status || "ready";
    const waiters = backendReadyWaitersRef.current.splice(0);
    waiters.forEach((waiter) => waiter.resolve(target));
  }

  function rejectBackendReady(message: string) {
    backendReadyStatusRef.current = "error";
    setBackgroundRuntimeReady(false);
    const error = new Error(message);
    backendReadyFailureRef.current = error;
    const waiters = backendReadyWaitersRef.current.splice(0);
    waiters.forEach((waiter) => waiter.reject(error));
  }

  function waitForBackendReady(target = backendReadyEndpointRef.current): Promise<string> {
    if (!isTauriRuntime() || backendReadyStatusRef.current === "ready") {
      return Promise.resolve(target);
    }
    if (backendReadyStatusRef.current === "error" && backendReadyFailureRef.current) {
      return Promise.reject(backendReadyFailureRef.current);
    }
    return new Promise((resolve, reject) => {
      let timeoutId = 0;
      const waiter = {
        resolve: (readyEndpoint: string) => {
          window.clearTimeout(timeoutId);
          resolve(readyEndpoint || target);
        },
        reject: (error: Error) => {
          window.clearTimeout(timeoutId);
          reject(error);
        },
      };
      timeoutId = window.setTimeout(() => {
        backendReadyWaitersRef.current = backendReadyWaitersRef.current.filter((item) => item !== waiter);
        reject(new Error("VRCForge runtime startup timed out."));
      }, 20000);
      backendReadyWaitersRef.current.push(waiter);
    });
  }

  function handleBackendStartStatus(
    payload: BackendStartupStatus | undefined,
    target = backendReadyEndpointRef.current,
    refreshOnReady = true,
  ) {
    if (!payload) return;
    if (payload.attempt !== undefined && payload.sequence !== undefined) {
      const prior = backendStartupReceiptRef.current;
      if (prior && (payload.attempt < prior.attempt
        || (payload.attempt === prior.attempt && payload.sequence <= prior.sequence))) return;
      backendStartupReceiptRef.current = { attempt: payload.attempt, sequence: payload.sequence };
    }
    reportStartupStatus(payload);
    if (payload.ok) {
      resolveBackendReady(target, payload.status);
      if (refreshOnReady) refreshStartupInBackground(target, { refreshProjects: true });
      return true;
    }
    const message = payload.error;
    if (message) {
      if (isRuntimeSessionVerificationError(message)) {
        handleRuntimeSessionFailure(message);
      } else {
        rejectBackendReady(message);
        setStartupIssue(message);
      }
    }
  }

  function invalidateBootstrap() {
    bootstrapRequestSequenceRef.current += 1;
    bootstrapForegroundRequestRef.current = 0;
    bootstrapSilentPendingTargetRef.current = null;
    latestScan.current = undefined;
    setBootstrap(null);
  }

  function handleRuntimeSessionFailure(message: string) {
    reportStartupStatus({ status: "error", error: message });
    rejectBackendReady(message);
    invalidateBootstrap();
    setAppSessionToken("");
    setStartupIssue(message);
  }

  async function startRuntime(options: { waitForBootstrap?: boolean; retry?: boolean } = {}): Promise<string | null> {
    if (isStartupSimulation) return null;
    if (runtimeStartingRef.current) {
      if (options.waitForBootstrap ?? true) {
        try {
          const readyEndpoint = await waitForBackendReady();
          await refreshStartupWithMetrics(readyEndpoint, { refreshProjects: true });
          return readyEndpoint;
        } catch (cause) {
          const message = cause instanceof Error ? cause.message : String(cause);
          setStartupIssue(message);
          return null;
        }
      }
      return endpoint;
    }
    const waitForBootstrap = options.waitForBootstrap ?? true;
    runtimeStartingRef.current = true;
    setLoading(true);
    setError("");
    setStartupIssue("");
    let targetEndpoint = endpoint;
    try {
      if (isTauriRuntime()) {
        void invoke("ensure_agent_notes_file").catch(() => undefined);
        const startedAt = performance.now();
        startupLaunchStartedAtRef.current = startedAt;
        backendReadyStatusRef.current = "starting";
        const result = await invoke<BackendStartResult>("start_backend", options.retry ? { retry: true } : undefined);
        const metrics = ((window as any).__vrcforgeStartupMetrics ||= {});
        metrics.startBackendInvokeMs = Math.round(performance.now() - startedAt);
        metrics.startBackendMode = result.mode;
        metrics.startBackendStarted = result.started;
        metrics.startBackendAlreadyRunning = result.already_running;
        targetEndpoint = result.endpoint;
        backendReadyEndpointRef.current = targetEndpoint;
        if (targetEndpoint !== endpoint) {
          invalidateBootstrap();
          onEndpointChanged();
        }
        setAppSessionToken("");
        setEndpoint(targetEndpoint);
        const resolvedFromReceipt = handleBackendStartStatus(result.startupStatus, targetEndpoint, result.mode === "starting");
        if (result.mode === "starting") {
          if (waitForBootstrap) {
            await waitForBackendReady(targetEndpoint);
            await refreshStartupWithMetrics(targetEndpoint, { refreshProjects: true });
          }
        } else {
          if (!resolvedFromReceipt) resolveBackendReady(targetEndpoint, result.mode);
          await refreshStartupWithMetrics(targetEndpoint, { refreshProjects: true });
        }
      } else {
        try {
          const session = await fetchAppSession(targetEndpoint);
          setAppSessionToken(session.appSessionToken || session.app_session_token || "");
        } catch {
          setAppSessionToken("");
        }
        await refreshStartupWithMetrics(targetEndpoint, { refreshProjects: true });
      }
      return targetEndpoint;
    } catch (cause) {
      const message = cause instanceof Error ? cause.message : String(cause);
      if (isRuntimeSessionVerificationError(message)) {
        handleRuntimeSessionFailure(message);
      } else {
        reportStartupStatus({ status: "error", error: message });
        setStartupIssue(message);
      }
      return null;
    } finally {
      runtimeStartingRef.current = false;
      setLoading(false);
    }
  }

  async function refresh(target = endpoint, options: { refreshProjects?: boolean } = {}) {
    if (!isCurrentEndpoint(target)) return;
    setError("");
    const sequence = ++bootstrapRequestSequenceRef.current;
    const scanAtRequest = latestScan.current;
    bootstrapForegroundRequestRef.current = sequence;
    bootstrapSilentPendingTargetRef.current = null;
    try {
      const payload = await fetchBootstrap(target, { ...options, deferAgentCatalog: true, includeContinuations: false });
      if (sequence !== bootstrapRequestSequenceRef.current) {
        return;
      }
      acceptBootstrap(payload, scanAtRequest);
    } catch (cause) {
      if (sequence !== bootstrapRequestSequenceRef.current) {
        return;
      }
      throw cause;
    } finally {
      if (bootstrapForegroundRequestRef.current === sequence) {
        bootstrapForegroundRequestRef.current = 0;
        const pendingTarget = bootstrapSilentPendingTargetRef.current;
        bootstrapSilentPendingTargetRef.current = null;
        if (pendingTarget !== null) {
          void refreshSilently(pendingTarget);
        }
      }
    }
  }

  async function refreshSilently(target = endpoint) {
    if (!isCurrentEndpoint(target)) return;
    if (bootstrapForegroundRequestRef.current !== 0) {
      bootstrapSilentPendingTargetRef.current = target;
      return bootstrapSilentRefreshPromiseRef.current ?? undefined;
    }
    const existing = bootstrapSilentRefreshPromiseRef.current;
    if (existing) {
      bootstrapSilentPendingTargetRef.current = target;
      // Keep progress visible during steady polling. Switching endpoints already
      // invalidates the previous response when the new start receipt arrives.
      return existing;
    }

    const runRefreshes = async () => {
      let nextTarget: string | null = target;
      while (nextTarget !== null) {
        if (bootstrapForegroundRequestRef.current !== 0) {
          bootstrapSilentPendingTargetRef.current = nextTarget;
          return;
        }
        const activeTarget = nextTarget;
        nextTarget = null;
        const sequence = ++bootstrapRequestSequenceRef.current;
        const scanAtRequest = latestScan.current;
        try {
          const payload = await fetchBootstrap(activeTarget, { deferAgentCatalog: true, includeContinuations: false });
          if (sequence === bootstrapRequestSequenceRef.current) {
            acceptBootstrap(payload, scanAtRequest);
            setError((current) => (current.toLowerCase().includes("fetch") ? "" : current));
          }
        } catch (cause) {
          if (sequence === bootstrapRequestSequenceRef.current) {
            const message = cause instanceof Error ? cause.message : String(cause);
            if (isRuntimeSessionVerificationError(message)) {
              handleRuntimeSessionFailure(message);
            }
            // Keep the current UI usable; explicit retry remains available.
          }
        }

        const pendingTarget = bootstrapSilentPendingTargetRef.current;
        bootstrapSilentPendingTargetRef.current = null;
        if (bootstrapForegroundRequestRef.current !== 0) {
          if (pendingTarget !== null) {
            bootstrapSilentPendingTargetRef.current = pendingTarget;
          }
          return;
        }
        nextTarget = pendingTarget;
      }
    };

    const promise = runRefreshes();
    bootstrapSilentRefreshPromiseRef.current = promise;
    try {
      await promise;
    } finally {
      if (bootstrapSilentRefreshPromiseRef.current === promise) {
        bootstrapSilentRefreshPromiseRef.current = null;
        if (bootstrapForegroundRequestRef.current === 0) {
          const pendingTarget = bootstrapSilentPendingTargetRef.current;
          bootstrapSilentPendingTargetRef.current = null;
          if (pendingTarget !== null) {
            void refreshSilently(pendingTarget);
          }
        }
      }
    }
  }

  async function refreshFullHealth(target = endpoint) {
    if (!isCurrentEndpoint(target) || healthRefreshInFlightRef.current) {
      return;
    }
    healthRefreshInFlightRef.current = true;
    try {
      const health = await fetchAppHealth(target);
      applyConfirmedHealth(target, health);
    } catch {
      // Full diagnostics are secondary; bootstrap keeps the chat surface usable.
    } finally {
      healthRefreshInFlightRef.current = false;
    }
  }

  async function refreshProjectList(
    target = endpoint,
    options: { allowDuringStartup?: boolean; throwOnError?: boolean } = {},
  ) {
    if (!isCurrentEndpoint(target) || (!runtimeConnected && !options.allowDuringStartup) || projectRefreshInFlightRef.current) {
      return;
    }
    projectRefreshInFlightRef.current = true;
    setLoadingProjects(true);
    try {
      const projectsPayload = await refreshProjects(target);
      if (!isCurrentEndpoint(target)) return;
      latestScan.current = projectsPayload;
      setBootstrap((current) =>
        current
          ? {
              ...current,
              health: {
                ...current.health,
                projects: projectsPayload,
              },
            }
          : current,
      );
      rememberProjects(projectsPayload);
      setError((current) => (current === t("appActionError.refreshProjects") ? "" : current));
    } catch (cause) {
      if (options.throwOnError) {
        throw cause;
      }
      setError(actionErrorMessage("appActionError.refreshProjects", cause));
    } finally {
      projectRefreshInFlightRef.current = false;
      setLoadingProjects(false);
    }
  }

  async function refreshWithRetry(target = endpoint, options: { refreshProjects?: boolean } = {}) {
    let lastError: unknown = null;
    for (let attempt = 0; attempt < 16; attempt += 1) {
      try {
        await refresh(target, options);
        return;
      } catch (cause) {
        lastError = cause;
        await new Promise((resolve) => window.setTimeout(resolve, 450));
      }
    }
    throw lastError instanceof Error ? lastError : new Error(String(lastError || "Failed to fetch runtime bootstrap."));
  }

  const hasStartupIssue = startupIssue.trim().length > 0;
  async function retryStartupOrHealth() {
    if (hasStartupIssue || !runtimeConnected) {
      await startRuntime({ retry: true });
      return;
    }
    try {
      await refresh();
    } catch (cause) {
      const message = cause instanceof Error ? cause.message : String(cause);
      setStartupIssue(message);
    }
  }

  return {
    endpoint, bootstrap, cachedProjectSnapshot, runtimeConnected, backgroundRuntimeReady,
    loading, loadingProjects, startupIssue, hasStartupIssue, isCurrentEndpoint,
    startRuntime, retryStartupOrHealth, clearStartupIssue: () => setStartupIssue(""),
    handleRuntimeSessionFailure, refresh, refreshSilently, refreshFullHealth, refreshProjectList,
    refreshWithRetry, applyConfirmedHealth, applyPermission, applyAdvancedSettings, updateAgentConnection,
  };
}
