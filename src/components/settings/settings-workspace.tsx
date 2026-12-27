import { Card } from "../ui/card";
import { version as appVersion } from "../../../package.json";
import { RefreshCw } from "lucide-react";
import { type ComponentProps, type ReactNode, useEffect, useLayoutEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import type { SettingsSection } from "../../lib/app-view";
import { focusSettingsSearchResult, type SettingsSearchSelection } from "../../lib/settings-search";
import type { DiagnosticsStatus, DiagnosticLogLevel, ExternalAgentConnectorClient, ExternalAgentConnectorStatus } from "../../lib/api";
import { Button } from "../ui/button";
import { BackgroundGoalSettings } from "./background-goal-settings";
import { UsageSettings } from "./usage-settings";
import { CheckpointStoragePanel } from "./checkpoint-storage-panel";
import { DeveloperOptionsControl } from "./developer-options-control";
import { DiagnosticsSettingsPanel } from "./diagnostics-settings-panel";
import { McpSettingsSection } from "./mcp-settings-section";
import { ExternalAgentConnectorsPanel } from "./external-agent-connectors-panel";
import { MemoryReviewSettings } from "./memory-review-settings";
import { DataRootSettingsPanel } from "./data-root-settings-panel";
import { TelegramSettingsPanel } from "./telegram-settings-panel";
import { AgentQuestionNotificationSoundSettings } from "./agent-question-notification-sound";
import { AppUpdateSettings } from "./app-update-settings";

import { GeneralSettingsSection } from "./general-settings-section";
import { ChatSettingsSection } from "./chat-settings-section";
import { PermissionsSettingsSection } from "./permissions-settings-section";
import { DeveloperSettingsSection } from "./developer-settings-section";
import { InstructionsSettingsSection } from "./instructions-settings-section";

export type ModelSettingsPanel = "subscription" | "api";

type SettingsWorkspaceProps = {
  activeSection: SettingsSection;
  searchSelection?: SettingsSearchSelection | null;
  initialModelSettingsPanel?: ModelSettingsPanel;
  endpoint: string;
  runtimeConnected: boolean;
  developerOptionsEnabled: boolean;
  developerOptionsEverEnabled: boolean;
  savingAdvancedSettings: boolean;
  backgroundGoalNotificationsEnabled: boolean;
  onBackgroundGoalNotificationsChange: (enabled: boolean) => void;
  onRestartOnboarding: () => void;
  onSectionChange: (section: SettingsSection) => void;
  onDeveloperOptionsChange: (enabled: boolean, developerChallengeId?: string) => Promise<void> | void;
  selectedProjectPath: string;
  memoryReviewRefreshSignal?: number;
  general: ComponentProps<typeof GeneralSettingsSection>;
  chat: ComponentProps<typeof ChatSettingsSection>;
  permissions: Omit<ComponentProps<typeof PermissionsSettingsSection>, "runtimeConnected">;
  developer: Omit<ComponentProps<typeof DeveloperSettingsSection>, "diagnosticsStatus" | "savingAdvancedSettings" | "runtimeConnected">;
  instructions: ComponentProps<typeof InstructionsSettingsSection>;
  apiProvider: string;
  renderModels: (navigation: {
    active: boolean;
    visibleProvider: ModelSettingsPanel;
    setProviderPanel: (panel: ModelSettingsPanel) => void;
  }) => ReactNode;
  diagnostics: {
    diagnosticsStatus: DiagnosticsStatus | null;
    diagnosticsMessage: string;
    loadingDiagnostics: boolean;
    exportingSupportBundle: boolean;
    onSetLogLevel: (level: DiagnosticLogLevel) => void;
    onOpenLogsFolder: () => void;
    onCreateSupportBundle: () => void;
  };
  connectors: {
    connectorStatus: ExternalAgentConnectorStatus | null;
    loadingConnectors: boolean;
    connectorMessage: string;
    onLoadConnectors: () => void;
    onUpdateGatewaySettings: (settings: { enabled?: boolean; revokeToken?: boolean }) => void;
    onRunConnectorAction: (client: ExternalAgentConnectorClient, action: "install" | "uninstall") => void;
    onCopyConnectorText: (text: string, label: string) => void;
  };
  storage: ComponentProps<typeof CheckpointStoragePanel>;
};

export function SettingsWorkspace({
  activeSection,
  searchSelection,
  initialModelSettingsPanel,
  endpoint,
  runtimeConnected,
  developerOptionsEnabled,
  developerOptionsEverEnabled,
  savingAdvancedSettings,
  backgroundGoalNotificationsEnabled,
  onBackgroundGoalNotificationsChange,
  onRestartOnboarding,
  onSectionChange,
  onDeveloperOptionsChange,
  selectedProjectPath,
  memoryReviewRefreshSignal = 0,
  general, chat, permissions, developer, instructions, apiProvider, renderModels, diagnostics, connectors, storage,
}: SettingsWorkspaceProps) {
  const { t } = useTranslation();
  const settingsRoot = useRef<HTMLDivElement>(null);
  const focusedSearchSelection = useRef<SettingsSearchSelection | null>(null);
  const [providerPanel, setProviderPanel] = useState<ModelSettingsPanel | null>(initialModelSettingsPanel ?? null);
  const previousProvider = useRef(apiProvider);
  const visibleProvider = providerPanel ?? (apiProvider === "chatgpt" ? "subscription" : "api");
  useEffect(() => {
    if (previousProvider.current === apiProvider) return;
    previousProvider.current = apiProvider;
    setProviderPanel(null);
  }, [apiProvider]);
  const visibleSection: SettingsSection = activeSection === "developer" && !developerOptionsEnabled ? "about" : activeSection;
  useLayoutEffect(() => {
    if (!searchSelection || focusedSearchSelection.current === searchSelection) return;
    const { entry } = searchSelection;
    if (entry.section !== visibleSection || (entry.developerOnly && !developerOptionsEnabled)) return;
    const targetProvider = entry.panel === "account" ? "subscription" : entry.panel === "api" ? "api" : null;
    if (targetProvider && visibleProvider !== targetProvider) {
      setProviderPanel(targetProvider);
      return;
    }
    if (settingsRoot.current) {
      focusSettingsSearchResult(settingsRoot.current, entry, t(entry.labelKey));
      focusedSearchSelection.current = searchSelection;
    }
  }, [searchSelection, visibleSection, visibleProvider, developerOptionsEnabled, t]);
  const updateDeveloperOptions = async (enabled: boolean, developerChallengeId?: string) => {
    await onDeveloperOptionsChange(enabled, developerChallengeId);
    if (!enabled && visibleSection === "developer") {
      onSectionChange("about");
    }
  };

  return (
    <div ref={settingsRoot} className="app-scrollbar min-h-0 flex-1 overflow-y-auto px-4 py-8 sm:px-6 sm:py-10 [&_[data-settings-search-match]]:rounded-sm [&_[data-settings-search-match]]:outline [&_[data-settings-search-match]]:outline-2 [&_[data-settings-search-match]]:outline-offset-4 [&_[data-settings-search-match]]:outline-ring" data-vrcforge-settings-scroll>
      <div className="mx-auto w-full max-w-3xl">
        {visibleSection === "general" ? <GeneralSettingsSection {...general} /> : null}
        {visibleSection === "chat" ? <ChatSettingsSection {...chat} /> : null}

        {visibleSection === "notifications" ? (
          <>
            <h1 className="text-xl font-semibold text-foreground">{t("settings.navNotifications")}</h1>
            <section className="mt-6" data-settings-panel="notifications">
              <BackgroundGoalSettings
                enabled={backgroundGoalNotificationsEnabled}
                saving={savingAdvancedSettings}
                runtimeConnected={runtimeConnected}
                onChange={onBackgroundGoalNotificationsChange}
              />
            </section>

            <section className="mt-6" data-settings-panel="sounds">
              <AgentQuestionNotificationSoundSettings />
            </section>

          </>
        ) : null}

        {visibleSection === "about" ? (
          <>
            <h1 className="text-xl font-semibold text-foreground">{t("settings.navAbout")}</h1>
            <section className="mt-6" data-vrcforge-about data-settings-panel="about">
              <h2 className="text-base font-semibold">{t("settings.aboutTitle")}</h2>
              <Card className="mt-4 p-4">
                <div className="text-sm font-semibold">{t("settings.aboutProduct", { version: appVersion })}</div>
                <div className="mt-2 text-sm text-muted-foreground">{t("settings.aboutMcp")}</div>
                <div className="mt-2 text-sm text-muted-foreground">{t("settings.aboutSafety")}</div>
                <div className="mt-2 text-xs text-muted-foreground">{t("settings.aboutLicense")}</div>
                <AppUpdateSettings endpoint={endpoint} />
                <div className="mt-4 border-t border-border pt-4" data-settings-panel="onboarding">
                  <h3 className="text-sm font-semibold">{t("settings.onboarding")}</h3>
                  <p className="mt-1 text-sm text-muted-foreground">{t("settings.onboardingDesc")}</p>
                  <div className="mt-4">
                    <Button type="button" variant="outline" onClick={onRestartOnboarding}>
                      <RefreshCw className="mr-1 h-4 w-4" />
                      {t("settings.restartOnboarding")}
                    </Button>
                  </div>
                </div>
              </Card>
            </section>

            <section className="mt-6" data-settings-panel="diagnostics">
              <DiagnosticsSettingsPanel
                endpoint={endpoint}
                developerOptionsEnabled={developerOptionsEnabled}
                status={diagnostics.diagnosticsStatus}
                message={diagnostics.diagnosticsMessage}
                loading={diagnostics.loadingDiagnostics}
                exportingSupportBundle={diagnostics.exportingSupportBundle}
                onLogLevelChange={diagnostics.onSetLogLevel}
                onOpenLogsFolder={diagnostics.onOpenLogsFolder}
                onCreateSupportBundle={diagnostics.onCreateSupportBundle}
              />
            </section>

            <section className="mt-6 pb-6" data-settings-panel="developer-toggle">
              <DeveloperOptionsControl
                endpoint={endpoint}
                enabled={developerOptionsEnabled}
                everEnabled={developerOptionsEverEnabled}
                saving={savingAdvancedSettings}
                onChange={updateDeveloperOptions}
              />
            </section>
          </>
        ) : null}

        {visibleSection === "permissions" ? (
          <PermissionsSettingsSection {...permissions} runtimeConnected={runtimeConnected} />
        ) : null}

        {renderModels({ active: visibleSection === "models", visibleProvider, setProviderPanel })}

        {visibleSection === "developer" && developerOptionsEnabled ? (
          <DeveloperSettingsSection
            {...developer}
            diagnosticsStatus={diagnostics.diagnosticsStatus}
          />
        ) : null}

        <section className="pb-6" data-settings-panel="memory" hidden={visibleSection !== "memory"}>
          <MemoryReviewSettings
            endpoint={endpoint}
            runtimeConnected={runtimeConnected}
            selectedProjectPath={selectedProjectPath}
            refreshSignal={memoryReviewRefreshSignal}
          />
        </section>

        {visibleSection === "usage" ? <UsageSettings endpoint={endpoint} /> : null}

        {visibleSection === "storage" ? (
          <>
            <section className="pb-6" data-settings-panel="checkpoints">
              <CheckpointStoragePanel {...storage} />
            </section>
            <section className="pb-6" data-settings-panel="data-root">
              <DataRootSettingsPanel endpoint={endpoint} />
            </section>
          </>
        ) : null}

        {visibleSection === "connectors" ? (
          <McpSettingsSection endpoint={endpoint} runtimeConnected={runtimeConnected} searchSelection={searchSelection}>
            <section className="grid gap-6" data-settings-panel="connectors">
              <ExternalAgentConnectorsPanel
                status={connectors.connectorStatus}
                loading={connectors.loadingConnectors}
                runtimeConnected={runtimeConnected}
                message={connectors.connectorMessage}
                selectedProjectPath={selectedProjectPath}
                onRefresh={connectors.onLoadConnectors}
                onToggleGateway={(enabled) => connectors.onUpdateGatewaySettings({ enabled })}
                onRevoke={() => connectors.onUpdateGatewaySettings({ revokeToken: true })}
                onInstall={(client) => connectors.onRunConnectorAction(client, "install")}
                onUninstall={(client) => connectors.onRunConnectorAction(client, "uninstall")}
                onCopy={connectors.onCopyConnectorText}
              />
              <Card as="details" className="p-3" data-settings-panel="telegram">
                <summary className="cursor-pointer text-sm font-semibold">{t("connector.telegramRemoteAccess")}</summary>
                <div className="mt-4">
                  <TelegramSettingsPanel endpoint={endpoint} selectedProjectPath={selectedProjectPath} />
                </div>
              </Card>
            </section>
          </McpSettingsSection>
        ) : null}

        {visibleSection === "instructions" ? <InstructionsSettingsSection {...instructions} /> : null}
      </div>
    </div>
  );
}
