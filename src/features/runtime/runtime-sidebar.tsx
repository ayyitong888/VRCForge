import { Bot, Box, Folder, Monitor, PlugZap, RefreshCw, Server, Wrench } from "lucide-react";
import { useState, type ReactNode } from "react";
import { useTranslation } from "react-i18next";

import type { AgentDesktopAction, AgentProgress, WorkspaceDiffSummary } from "../../lib/api";
import type { ProjectType } from "../../lib/chat-types";
import { runtimeAuthorizationLabelKey, runtimeAuthorizationMessageKey, type RuntimeAuthorizationStatus } from "../../lib/runtime-authorization-status";
import { cn } from "../../lib/utils";
import { InlineAlert } from "../../components/ui/inline-alert";
import { AgentTodoPanel } from "../../components/runtime/agent-todo-panel";
import { CoreVersionNotice } from "../../components/runtime/core-version-notice";
import { RuntimeInfoRow, RuntimeSection, StatusDot } from "../../components/runtime/runtime-sidebar-ui";
import { RuntimePendingItems, type RuntimePendingItem } from "../../components/runtime/runtime-pending-items";
import { ProjectWorkbenchSections, type UserAttachmentSource } from "../../components/runtime/project-workbench-sections";

type ComponentStatus = { status: string; message?: string; detail?: unknown } | null | undefined;

function normalizedStatus(component: ComponentStatus): string {
  return component?.status || "unknown";
}

function componentValueFromMessage(component: ComponentStatus, localizeHealthMessage: (message?: string) => string, fallback: string) {
  return localizeHealthMessage(component?.message) || fallback;
}

export function RightRuntimeSidebar({
  runtimeConnected,
  loadingUnityStatus,
  unityRefreshError,
  workspaceProjectLabel,
  workspaceProjectPath,
  workspaceProjectType,
  selectedProjectComponent,
  backendComponent,
  mcpPackageComponent,
  unityBridgeComponent,
  unityInstanceComponent,
  unityToolsComponent,
  externalAgentComponent,
  authorizationStatus,
  agentProgress,
  activeTodoIds,
  onOpenTodo,
  projectWorkspace,
  subAgentPanel,
  userAttachmentSources,
  onLocateUserAttachmentSource,
  onOpenUserAttachmentSource,
  pendingApprovals,
  hasExternalPendingApprovals,
  approvalPanel,
  pendingItems = [],
  workspaceSummary,
  activeDesktopActions,
  refreshUnityStatus,
  onTestAgentConnection,
  providerTestAttempted,
  developerOptionsEnabled = false,
  onOpenPendingApprovals,
  localizeHealthMessage,
}: {
  runtimeConnected: boolean;
  loadingUnityStatus: boolean;
  unityRefreshError?: string;
  workspaceProjectLabel: string;
  workspaceProjectPath?: string;
  workspaceProjectType: ProjectType;
  selectedProjectComponent: ComponentStatus;
  backendComponent: ComponentStatus;
  mcpPackageComponent: ComponentStatus;
  unityBridgeComponent: ComponentStatus;
  unityInstanceComponent: ComponentStatus;
  unityToolsComponent: ComponentStatus;
  externalAgentComponent: ComponentStatus;
  authorizationStatus: RuntimeAuthorizationStatus;
  agentProgress: AgentProgress[];
  activeTodoIds?: ReadonlySet<string>;
  onOpenTodo?: (progress: AgentProgress) => void;
  projectWorkspace: boolean;
  subAgentPanel?: ReactNode;
  userAttachmentSources: UserAttachmentSource[];
  onLocateUserAttachmentSource?: (source: UserAttachmentSource) => void;
  onOpenUserAttachmentSource?: (source: UserAttachmentSource) => void;
  pendingApprovals: number;
  hasExternalPendingApprovals?: boolean;
  approvalPanel?: ReactNode;
  pendingItems?: RuntimePendingItem[];
  workspaceSummary: WorkspaceDiffSummary | null;
  activeDesktopActions: AgentDesktopAction[];
  refreshUnityStatus: () => void | Promise<void>;
  onTestAgentConnection?: () => void | Promise<void>;
  providerTestAttempted: boolean;
  developerOptionsEnabled?: boolean;
  onOpenPendingApprovals: () => void;
  localizeHealthMessage: (message?: string) => string;
}) {
  const { t } = useTranslation();
  const [environmentOpen, setEnvironmentOpen] = useState(true);
  const backendStatus = backendComponent?.status || "unknown";
  const backendValue = componentValueFromMessage(
    backendComponent,
    localizeHealthMessage,
    runtimeConnected ? t("workspace.online") : t("workspace.notLoaded"),
  );
  const listedApprovals = pendingItems.filter(item => item.kind === "approval").length;
  const summaryCount = Math.max(pendingApprovals - listedApprovals, hasExternalPendingApprovals && pendingApprovals > 0 ? 1 : 0);

  return (
    <aside
      className="flex h-full min-w-0 flex-col overflow-hidden border-l border-border/80 bg-sidebar"
      data-vrcforge-environment-status={projectWorkspace ? undefined : true}
      data-vrcforge-project-workbench={projectWorkspace || undefined}
      data-vrcforge-project-path={workspaceProjectPath || ""}
    >
      <div className="flex h-12 shrink-0 items-center gap-2 border-b border-border/80 px-3">
        <div className="min-w-0 flex-1 truncate text-sm font-semibold">
          {t(projectWorkspace ? "workspace.title" : "workspace.environment")}
        </div>
        {workspaceProjectType === "unity" ? (
          <button
            type="button"
            className="flex h-8 w-8 shrink-0 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-muted hover:text-foreground disabled:opacity-50"
            onClick={() => void refreshUnityStatus()}
            data-app-tooltip={t("workspace.refreshStatus")} aria-label={t("workspace.refreshStatus")}
            disabled={!runtimeConnected || loadingUnityStatus}
          >
            <RefreshCw className={cn("h-4 w-4", loadingUnityStatus && "animate-spin")} />
          </button>
        ) : null}
      </div>

      {workspaceProjectType === "unity" && unityRefreshError && !loadingUnityStatus ? (
        <InlineAlert tone="error" className="mx-3 mt-2" data-unity-refresh-error>{unityRefreshError}</InlineAlert>
      ) : null}
      <div className="app-scrollbar min-h-0 flex-1 overflow-y-auto space-y-3 p-3">
        <RuntimePendingItems items={pendingItems} summaryCount={summaryCount} onOpenSummary={onOpenPendingApprovals} />
        {approvalPanel}
        {workspaceProjectType === "unity" ? (
          <CoreVersionNotice
            detail={unityToolsComponent?.detail}
            bridgeStatus={normalizedStatus(unityBridgeComponent)}
            toolsStatus={normalizedStatus(unityToolsComponent)}
          />
        ) : null}
        {projectWorkspace ? (
          <ProjectWorkbenchSections
            workspaceProjectLabel={workspaceProjectLabel}
            projectType={workspaceProjectType}
            selectedProjectComponent={selectedProjectComponent}
            backendComponent={backendComponent}
            mcpPackageComponent={mcpPackageComponent}
            unityBridgeComponent={unityBridgeComponent}
            unityInstanceComponent={unityInstanceComponent}
            unityToolsComponent={unityToolsComponent}
            externalAgentComponent={externalAgentComponent}
            authorizationStatus={authorizationStatus}
            runtimeConnected={runtimeConnected}
            localizeHealthMessage={localizeHealthMessage}
            agentProgress={agentProgress}
            activeTodoIds={activeTodoIds}
            onOpenTodo={onOpenTodo}
            subAgentPanel={subAgentPanel}
            userAttachmentSources={userAttachmentSources}
            onLocateUserAttachmentSource={onLocateUserAttachmentSource}
            onOpenUserAttachmentSource={onOpenUserAttachmentSource}
            workspaceSummary={workspaceSummary}
            activeDesktopActions={activeDesktopActions}
            onTestAgentConnection={onTestAgentConnection}
            providerTestAttempted={providerTestAttempted}
            developerOptionsEnabled={developerOptionsEnabled}
          />
        ) : (
          <>
            {subAgentPanel ? <div data-vrcforge-chat-sub-agents>{subAgentPanel}</div> : null}
            <AgentTodoPanel progress={agentProgress} activeTodoIds={activeTodoIds} onOpenTodo={onOpenTodo} />
            <RuntimeSection title={t("workspace.environmentDetails")} collapsed={!environmentOpen}
              onToggle={() => setEnvironmentOpen((current) => !current)} contentClassName="divide-y divide-border/50">
                <div data-vrcforge-status="project">
                  <RuntimeInfoRow
                    icon={<Folder className="h-4 w-4" />}
                    label={t("workspace.project")}
                    value={workspaceProjectLabel}
                    suffix={<StatusDot status={normalizedStatus(selectedProjectComponent)} />}
                  />
                </div>
                {developerOptionsEnabled ? (
                  <div data-vrcforge-status="core">
                    <RuntimeInfoRow
                      icon={<Server className="h-4 w-4" />}
                      label={t("workspace.core")}
                      value={backendValue}
                      suffix={<StatusDot status={backendStatus} />}
                    />
                  </div>
                ) : null}
                <div data-vrcforge-status="external-agent">
                  {authorizationStatus.internalConfigured && !providerTestAttempted && authorizationStatus.source !== "external" && authorizationStatus.status === "warning" && onTestAgentConnection ? (
                    <button type="button" className="w-full text-left" data-app-tooltip={t("workspace.testInternalAgentConnection")} onClick={() => void onTestAgentConnection()}>
                      <RuntimeInfoRow
                        icon={<Bot className="h-4 w-4" />}
                        label={t(runtimeAuthorizationLabelKey(authorizationStatus))}
                        value={t("workspace.internalAgentNotTested")}
                        suffix={<StatusDot status={authorizationStatus.status} />}
                      />
                    </button>
                  ) : (
                    <RuntimeInfoRow
                      icon={<Bot className="h-4 w-4" />}
                      label={t(runtimeAuthorizationLabelKey(authorizationStatus))}
                      value={t(runtimeAuthorizationMessageKey(authorizationStatus, providerTestAttempted))}
                      suffix={<StatusDot status={authorizationStatus.status} />}
                    />
                  )}
                </div>
                {workspaceProjectType === "unity" ? (
                  <>
                    <div data-vrcforge-status="unity" data-vrcforge-unity-row-status={normalizedStatus(unityInstanceComponent)}>
                      <RuntimeInfoRow
                        icon={<Monitor className="h-4 w-4" />}
                        label={t("workspace.unityEditor")}
                        value={componentValueFromMessage(unityInstanceComponent, localizeHealthMessage, t("workspace.runStatusUnknown"))}
                        suffix={<StatusDot status={normalizedStatus(unityInstanceComponent)} />}
                      />
                    </div>
                    {developerOptionsEnabled ? (
                      <>
                        <div data-vrcforge-status="mcp-core">
                          <RuntimeInfoRow
                            icon={<Box className="h-4 w-4" />}
                            label={t("workspace.mcpCore")}
                            value={componentValueFromMessage(mcpPackageComponent, localizeHealthMessage, t("workspace.runStatusUnknown"))}
                            suffix={<StatusDot status={normalizedStatus(mcpPackageComponent)} />}
                          />
                        </div>
                        <div data-vrcforge-status="mcp-bridge">
                          <RuntimeInfoRow
                            icon={<PlugZap className="h-4 w-4" />}
                            label={t("workspace.mcpBridge")}
                            value={componentValueFromMessage(unityBridgeComponent, localizeHealthMessage, t("workspace.runStatusUnknown"))}
                            suffix={<StatusDot status={normalizedStatus(unityBridgeComponent)} />}
                          />
                        </div>
                        <div data-vrcforge-status="tools">
                          <RuntimeInfoRow
                            icon={<Wrench className="h-4 w-4" />}
                            label={t("workspace.vrcForgeTools")}
                            value={componentValueFromMessage(unityToolsComponent, localizeHealthMessage, t("workspace.runStatusUnknown"))}
                            suffix={<StatusDot status={normalizedStatus(unityToolsComponent)} />}
                          />
                        </div>
                      </>
                    ) : null}
                  </>
                ) : null}
            </RuntimeSection>
          </>
        )}
      </div>
    </aside>
  );
}
