import { invoke } from "@tauri-apps/api/core";
import type { FormEvent } from "react";
import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import type { ActiveView } from "../lib/app-view";
import { isTauriRuntime } from "../lib/app-runtime";
import {
  exportSupportBundle,
  fetchAgentNotes,
  fetchDiagnostics,
  fetchExternalAgentConnectors,
  installExternalAgentConnector,
  saveAgentNotes,
  uninstallExternalAgentConnector,
  updateDiagnostics,
  updateExternalAgentGateway,
} from "../lib/api";
import type { DiagnosticLogLevel, DiagnosticsStatus, ExternalAgentConnectorClient, ExternalAgentConnectorStatus } from "../lib/api";
import { formatConnectorActionMessage, readGenericMcpConfigPath } from "../lib/connector-ui";
import { markdownSmokeAgentNotes } from "../lib/markdown-smoke";

type GatewaySettingsRequest = {
  enabled?: boolean;
  revokeToken?: boolean;
  autoCheckpointsEnabled?: boolean;
  checkpointArchiveMaxSizeMb?: number;
  deleteCheckpointArchiveIds?: string[];
  checkpointArchiveDirectory?: string;
};

type UseSettingsWorkspaceControllerParams = {
  endpoint: string;
  runtimeConnected: boolean;
  activeProjectPath: string;
  setActiveView: (view: ActiveView) => void;
  startRuntime: () => Promise<string | null>;
  refresh: (target?: string) => Promise<void>;
  setError: (message: string) => void;
};

export function useSettingsWorkspaceController({
  endpoint,
  runtimeConnected,
  activeProjectPath,
  setActiveView,
  startRuntime,
  refresh,
  setError,
}: UseSettingsWorkspaceControllerParams) {
  const { t } = useTranslation();
  const [diagnosticsStatus, setDiagnosticsStatus] = useState<DiagnosticsStatus | null>(null);
  const [loadingDiagnostics, setLoadingDiagnostics] = useState(false);
  const [exportingSupportBundle, setExportingSupportBundle] = useState(false);
  const [diagnosticsMessage, setDiagnosticsMessage] = useState("");
  const [agentNotes, setAgentNotes] = useState(() => markdownSmokeAgentNotes());
  const [agentNotesPath, setAgentNotesPath] = useState("");
  const [agentNotesLoaded, setAgentNotesLoaded] = useState(() => Boolean(markdownSmokeAgentNotes()));
  const [savingNotes, setSavingNotes] = useState(false);
  const [notesMessage, setNotesMessage] = useState("");
  const [connectorStatus, setConnectorStatus] = useState<ExternalAgentConnectorStatus | null>(null);
  const [loadingConnectors, setLoadingConnectors] = useState(false);
  const [connectorMessage, setConnectorMessage] = useState("");
  const [storageMessage, setStorageMessage] = useState<{ text: string; move: boolean; failed: boolean }>();
  const [checkpointArchiveLimitInput, setCheckpointArchiveLimitInput] = useState("4096");
  const diagnosticsRequestSequenceRef = useRef(0);
  const diagnosticsPendingRef = useRef(0);
  const diagnosticsWriteQueueRef = useRef<Promise<void>>(Promise.resolve());
  const settingsInitInflightRef = useRef(new Map<string, Promise<void>>());
  const settingsInitRequestSequenceRef = useRef(0);
  const settingsContextKey = `${endpoint}\u0000${activeProjectPath}`;
  const settingsContextKeyRef = useRef(settingsContextKey);
  settingsContextKeyRef.current = settingsContextKey;
  const connectorsRequestSequenceRef = useRef(0);

  function beginDiagnosticsRequest() {
    diagnosticsPendingRef.current += 1;
    setLoadingDiagnostics(true);
  }

  function endDiagnosticsRequest() {
    diagnosticsPendingRef.current = Math.max(0, diagnosticsPendingRef.current - 1);
    setLoadingDiagnostics(diagnosticsPendingRef.current > 0);
  }

  useEffect(() => {
    const configuredLimit = connectorStatus?.gateway?.checkpointArchiveMaxSizeMb;
    setCheckpointArchiveLimitInput(typeof configuredLimit === "number" ? String(configuredLimit) : "4096");
  }, [connectorStatus?.gateway?.checkpointArchiveMaxSizeMb]);

  async function openSettings() {
    setActiveView("settings");
    setError("");
    setNotesMessage("");
    setDiagnosticsMessage("");
    setStorageMessage(undefined);

    const initKey = settingsContextKey;
    const existing = settingsInitInflightRef.current.get(initKey);
    if (existing) {
      await existing;
      return;
    }
    const requestSequence = ++settingsInitRequestSequenceRef.current;

    const initialize = (async () => {
      try {
        let targetEndpoint = endpoint;
        if (!runtimeConnected) {
          const readyEndpoint = await startRuntime();
          if (!readyEndpoint) {
            return;
          }
          targetEndpoint = readyEndpoint;
        }
        // Independent panels must start loading even if notes are slow or fail.
        void loadConnectors(targetEndpoint);
        void loadDiagnostics(targetEndpoint);
        const notes = await fetchAgentNotes(targetEndpoint);
        if (
          requestSequence !== settingsInitRequestSequenceRef.current
          || settingsContextKeyRef.current !== initKey
        ) {
          return;
        }
        setAgentNotes(notes.content);
        setAgentNotesPath(notes.path);
        setAgentNotesLoaded(true);
      } catch (cause) {
        if (
          requestSequence === settingsInitRequestSequenceRef.current
          && settingsContextKeyRef.current === initKey
        ) {
          setAgentNotesLoaded(false);
          setError(cause instanceof Error ? cause.message : String(cause));
        }
      }
    })();
    settingsInitInflightRef.current.set(initKey, initialize);
    try {
      await initialize;
    } finally {
      settingsInitInflightRef.current.delete(initKey);
    }
  }

  async function loadDiagnostics(target = endpoint) {
    const requestSequence = ++diagnosticsRequestSequenceRef.current;
    beginDiagnosticsRequest();
    try {
      let targetEndpoint = target;
      if (!runtimeConnected && target === endpoint) {
        const readyEndpoint = await startRuntime();
        if (!readyEndpoint) {
          return;
        }
        targetEndpoint = readyEndpoint;
      }
      const payload = await fetchDiagnostics(targetEndpoint);
      if (requestSequence === diagnosticsRequestSequenceRef.current) {
        setDiagnosticsStatus(payload);
      }
    } catch (cause) {
      if (requestSequence === diagnosticsRequestSequenceRef.current) {
        setError(cause instanceof Error ? cause.message : String(cause));
      }
    } finally {
      endDiagnosticsRequest();
    }
  }

  async function setLogLevel(level: DiagnosticLogLevel) {
    const requestSequence = ++diagnosticsRequestSequenceRef.current;
    beginDiagnosticsRequest();
    setDiagnosticsMessage("");
    setError("");
    setDiagnosticsStatus((current) =>
      current
        ? {
            ...current,
            logLevel: level,
            debugLogging: level === "debug" || level === "trace",
          }
        : current,
    );
    // Range changes can arrive faster than the loopback request completes.
    // Preserve invocation order so the user's newest slider position is also
    // the final value persisted by the backend, not merely the newest UI
    // response we happened to accept.
    const operation = diagnosticsWriteQueueRef.current
      .catch(() => undefined)
      .then(async () => {
        let targetEndpoint = endpoint;
        if (!runtimeConnected) {
          const readyEndpoint = await startRuntime();
          if (!readyEndpoint) {
            return null;
          }
          targetEndpoint = readyEndpoint;
        }
        return updateDiagnostics(targetEndpoint, { logLevel: level });
      });
    diagnosticsWriteQueueRef.current = operation.then(
      () => undefined,
      () => undefined,
    );
    try {
      const payload = await operation;
      if (!payload) {
        return;
      }
      if (requestSequence === diagnosticsRequestSequenceRef.current) {
        setDiagnosticsStatus(payload);
        setDiagnosticsMessage(
          t("settings.logLevelUpdated", {
            level: t(`settings.logLevel${level[0].toUpperCase()}${level.slice(1)}`),
          }),
        );
      }
    } catch (cause) {
      if (requestSequence === diagnosticsRequestSequenceRef.current) {
        setError(cause instanceof Error ? cause.message : String(cause));
        void loadDiagnostics();
      }
    } finally {
      endDiagnosticsRequest();
    }
  }

  async function createSupportBundle() {
    setExportingSupportBundle(true);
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
      const payload = await exportSupportBundle(targetEndpoint, { logLimit: 200 });
      const successMessage = t("settings.supportBundleExported", { path: payload.bundlePath });
      setDiagnosticsMessage(successMessage);
      void loadDiagnostics(targetEndpoint);
      return successMessage;
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setExportingSupportBundle(false);
    }
  }

  async function loadConnectors(target = endpoint) {
    const requestSequence = ++connectorsRequestSequenceRef.current;
    setLoadingConnectors(true);
    setConnectorMessage("");
    try {
      let targetEndpoint = target;
      if (!runtimeConnected && target === endpoint) {
        const readyEndpoint = await startRuntime();
        if (!readyEndpoint) {
          return;
        }
        targetEndpoint = readyEndpoint;
      }
      const payload = await fetchExternalAgentConnectors(
        targetEndpoint,
        activeProjectPath || undefined,
        readGenericMcpConfigPath().trim() || undefined,
      );
      if (requestSequence === connectorsRequestSequenceRef.current) {
        setConnectorStatus(payload);
      }
    } catch (cause) {
      if (requestSequence === connectorsRequestSequenceRef.current) {
        setError(cause instanceof Error ? cause.message : String(cause));
      }
    } finally {
      if (requestSequence === connectorsRequestSequenceRef.current) {
        setLoadingConnectors(false);
      }
    }
  }

  async function updateGatewaySettings(request: GatewaySettingsRequest, panel: "connectors" | "storage" = "storage") {
    const move = request.checkpointArchiveDirectory !== undefined;
    setLoadingConnectors(true);
    if (panel === "connectors") setConnectorMessage("");
    else setStorageMessage(undefined);
    setError("");
    try {
      const payload = await updateExternalAgentGateway(endpoint, request);
      setConnectorStatus(payload);
      const relocate = payload.gateway?.checkpointArchiveRelocate;
      const del = payload.gateway?.checkpointArchiveDelete;
      if (panel === "connectors") {
        setConnectorMessage(request.revokeToken ? "Token revoked" : "Gateway updated");
      } else if (move) {
        let text: string;
        if (!relocate?.ok) {
          text = relocate?.code === "destination_not_empty"
            ? t("settings.checkpointArchiveDestinationOccupied")
            : t("settings.checkpointArchiveRelocateFailed", { reason: relocate?.error || relocate?.code || "" });
        } else if (relocate.copiedCount) {
          const remaining = relocate.copiedCount - (relocate.removedOldCount ?? relocate.copiedCount);
          text = t("settings.checkpointArchiveRelocated", { count: relocate.copiedCount });
          if (remaining > 0) text += " " + t("settings.checkpointArchiveOriginalsKept", { count: remaining });
        } else {
          text = t("settings.checkpointArchiveLocationChanged");
        }
        setStorageMessage({ text, move, failed: !relocate?.ok });
      } else if (request.deleteCheckpointArchiveIds !== undefined) {
        const text = del?.ok
          ? t("settings.checkpointArchiveDeleted", { count: del.deletedCount ?? 0 })
          : t("settings.checkpointArchiveDeleteFailed", { reason: del?.error || "" });
        setStorageMessage({ text, move, failed: !del?.ok });
      } else {
        setStorageMessage({ text: t("settings.checkpointArchiveUpdated"), move, failed: false });
      }
    } catch (cause) {
      const detail = cause instanceof Error ? cause.message : String(cause);
      if (panel === "storage") setStorageMessage({ text: detail, move, failed: true });
      else setError(detail);
      return;
    } finally {
      setLoadingConnectors(false);
    }
    await refresh().catch(cause => setError(cause instanceof Error ? cause.message : String(cause)));
  }

  async function saveCheckpointArchiveLimit() {
    const trimmed = checkpointArchiveLimitInput.trim();
    const parsed = Number(trimmed || "0");
    if (!Number.isFinite(parsed) || parsed < 0) {
      setError(t("settings.checkpointArchiveLimitInvalid"));
      return;
    }
    await updateGatewaySettings({ checkpointArchiveMaxSizeMb: Math.round(parsed) });
  }

  async function openCheckpointArchiveFolder() {
    try {
      if (!isTauriRuntime()) {
        throw new Error("Open folder is available in the desktop app.");
      }
      await invoke("open_checkpoint_archive_folder");
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    }
  }

  async function openLogsFolder() {
    setError("");
    try {
      if (!isTauriRuntime()) {
        throw new Error(t("settings.logsFolderDesktopOnly"));
      }
      await invoke("open_logs_folder");
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    }
  }

  async function pickCheckpointArchiveDirectory(currentPath: string) {
    try {
      if (!isTauriRuntime()) {
        throw new Error("Folder picker is available in the desktop app.");
      }
      const selected = await invoke<string | null>("select_folder", {
        initialPath: currentPath || undefined,
      });
      return selected || "";
    } catch (cause) {
      setStorageMessage({ text: cause instanceof Error ? cause.message : String(cause), move: true, failed: true });
      return "";
    }
  }

  async function deleteCheckpointArchives(ids: string[]) {
    if (!ids.length) {
      return;
    }
    await updateGatewaySettings({ deleteCheckpointArchiveIds: ids });
  }

  async function relocateCheckpointArchives(directory: string) {
    const trimmed = directory.trim();
    if (!trimmed) {
      setError(t("settings.checkpointArchiveDirInvalid"));
      return;
    }
    await updateGatewaySettings({ checkpointArchiveDirectory: trimmed });
  }

  async function runConnectorAction(client: ExternalAgentConnectorClient, action: "install" | "uninstall") {
    const configPath = client === "generic" ? readGenericMcpConfigPath().trim() : undefined;
    if (client === "generic" && !configPath) return;
    setLoadingConnectors(true);
    setConnectorMessage("");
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
      const request = { client, projectPath: activeProjectPath || undefined, configPath };
      const payload =
        action === "install"
          ? await installExternalAgentConnector(targetEndpoint, request)
          : await uninstallExternalAgentConnector(targetEndpoint, request);
      setConnectorStatus(payload);
      setConnectorMessage(formatConnectorActionMessage(client, payload.lastConnectorAction));
      await refresh();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setLoadingConnectors(false);
    }
  }

  async function saveNotes(event?: FormEvent) {
    event?.preventDefault();
    if (savingNotes) {
      return;
    }
    setSavingNotes(true);
    setNotesMessage("");
    setError("");
    try {
      const payload = await saveAgentNotes(endpoint, agentNotes);
      setAgentNotesPath(payload.path);
      setNotesMessage(t("settings.saved"));
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setSavingNotes(false);
    }
  }

  function updateAgentNotes(value: string) {
    setAgentNotes(value);
    setNotesMessage("");
  }

  function copyConnectorText(text: string, label: string) {
    void navigator.clipboard
      .writeText(text)
      .then(() => setConnectorMessage(`${label} copied`))
      .catch((cause) => setError(cause instanceof Error ? cause.message : String(cause)));
  }

  return {
    openSettings,
    diagnostics: {
      diagnosticsStatus, diagnosticsMessage, loadingDiagnostics, exportingSupportBundle,
      onSetLogLevel: setLogLevel,
      onOpenLogsFolder: openLogsFolder,
      onCreateSupportBundle: createSupportBundle,
    },
    instructions: {
      agentNotes, agentNotesPath, agentNotesLoaded, savingNotes, notesMessage,
      onAgentNotesChange: updateAgentNotes,
      onSaveNotes: saveNotes,
    },
    connectors: {
      connectorStatus, loadingConnectors, connectorMessage,
      onLoadConnectors: () => loadConnectors(),
      onUpdateGatewaySettings: (request: GatewaySettingsRequest) => updateGatewaySettings(request, "connectors"),
      onRunConnectorAction: runConnectorAction,
      onCopyConnectorText: copyConnectorText,
    },
    storage: {
      status: connectorStatus,
      message: storageMessage,
      loading: loadingConnectors,
      isDesktop: isTauriRuntime(),
      limitInput: checkpointArchiveLimitInput,
      onLimitInputChange: setCheckpointArchiveLimitInput,
      onToggleAutoCheckpointsEnabled: (enabled: boolean) => updateGatewaySettings({ autoCheckpointsEnabled: enabled }),
      onSaveLimit: saveCheckpointArchiveLimit,
      onOpenFolder: openCheckpointArchiveFolder,
      onPickDirectory: pickCheckpointArchiveDirectory,
      onDeleteSelected: deleteCheckpointArchives,
      onRelocate: relocateCheckpointArchives,
    },
  };
}
