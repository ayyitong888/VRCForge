import { Loader2, Moon, PanelLeft, PanelLeftClose, PanelRight, PanelRightClose, Sun } from "lucide-react";
import type { ReactNode } from "react";
import { useTranslation } from "react-i18next";
import type { ActiveView } from "../../lib/app-view";
import type { ThemeMode } from "../../lib/app-preferences";
import { cn } from "../../lib/utils";
import { Button } from "../ui/button";
import { HoverScrollText } from "../ui/hover-scroll-text";
import { InlineAlert } from "../ui/inline-alert";

export function WorkspaceHeader({
  hideWindowHeader = false,
  activeProjectLabel,
  activeView,
  activeChatTitle,
  theme,
  leftSidebarCollapsed = false,
  onToggleLeftSidebar,
  rightSidebarCollapsed = false,
  rightSidebarAvailable = true,
  onToggleRightSidebar,
  showDoctorStartupPrompt,
  hasStartupIssue,
  healthErrors,
  healthWarnings,
  startupIssue,
  developerOptionsEnabled,
  loadingDoctor,
  loading,
  runtimeStarting,
  runtimeStartupPhase,
  cachedListAvailable,
  error,
  chatStorageError,
  chatStorageOwnerTitle,
  chatStorageNeedsDoctor,
  chatStorageRetrying,
  chatStorageRetryUnavailable,
  persistentNotice,
  onToggleTheme,
  onOpenDoctor,
  onRetryStartupOrHealth,
  onDismissDoctorPrompt,
  onDismissError,
  onRetryChatStorage,
}: {
  hideWindowHeader?: boolean;
  activeProjectLabel: string;
  activeView: ActiveView;
  activeChatTitle: string;
  theme: ThemeMode;
  leftSidebarCollapsed?: boolean;
  onToggleLeftSidebar?: () => void;
  rightSidebarCollapsed?: boolean;
  rightSidebarAvailable?: boolean;
  onToggleRightSidebar?: () => void;
  showDoctorStartupPrompt: boolean;
  hasStartupIssue: boolean;
  healthErrors: number;
  healthWarnings: number;
  startupIssue: string;
  developerOptionsEnabled?: boolean;
  loadingDoctor: boolean;
  loading: boolean;
  runtimeStarting?: boolean;
  runtimeStartupPhase?: "starting" | "loadingWorkspace" | "loadingChats";
  cachedListAvailable?: boolean;
  error: string;
  chatStorageError?: string;
  chatStorageOwnerTitle?: string;
  chatStorageNeedsDoctor?: boolean;
  chatStorageRetrying?: boolean;
  chatStorageRetryUnavailable?: boolean;
  persistentNotice?: ReactNode;
  onToggleTheme: () => void;
  onOpenDoctor: () => void;
  onRetryStartupOrHealth: () => void;
  onDismissDoctorPrompt: () => void;
  onDismissError?: () => void;
  onRetryChatStorage?: () => void;
}) {
  const { t } = useTranslation();
  const showErrorBanner = Boolean(error.trim()) && error.trim() !== startupIssue.trim();
  const showChatStorageError = Boolean(chatStorageError?.trim());
  const chatStorageDetail = chatStorageError === t("chat.saveUnavailable") ? undefined : chatStorageError;
  const activeTitle =
    activeView === "doctor"
      ? t("sidebar.doctor")
      : activeView === "skills"
        ? t("sidebar.skills")
        : activeView === "settings"
          ? t("sidebar.settings")
          : activeChatTitle || t("header.newTask");

  return (
    <>
      {!hideWindowHeader && <header className="flex h-12 shrink-0 items-center justify-between border-b border-border/80 px-3 md:px-5">
        <div className="flex min-w-0 items-center gap-2 text-sm">
          {activeView !== "settings" && <>
            <HoverScrollText className="text-muted-foreground" text={activeProjectLabel} />
            <span className="text-muted-foreground">/</span>
          </>}
          <HoverScrollText className="font-medium" text={activeTitle} />
        </div>
        <div className="flex shrink-0 items-center gap-1">
          {onToggleLeftSidebar ? (
            <Button
              variant="ghost"
              size="icon"
              className={cn(leftSidebarCollapsed ? "text-muted-foreground" : "text-foreground")}
              aria-pressed={!leftSidebarCollapsed}
              aria-label={t(leftSidebarCollapsed ? "workspace.showLeftSidebar" : "workspace.hideLeftSidebar")}
              data-app-tooltip={t(leftSidebarCollapsed ? "workspace.showLeftSidebar" : "workspace.hideLeftSidebar")}
              data-vrcforge-left-sidebar-toggle
              onClick={onToggleLeftSidebar}
            >
              {leftSidebarCollapsed ? <PanelLeft className="h-4 w-4" /> : <PanelLeftClose className="h-4 w-4" />}
            </Button>
          ) : null}
          {onToggleRightSidebar ? (
            <span data-app-tooltip={rightSidebarAvailable ? undefined : t("workspace.sidebarChatOnly")}>
              <Button
                variant="ghost"
                size="icon"
                className={cn(rightSidebarCollapsed ? "text-muted-foreground" : "text-foreground")}
                disabled={!rightSidebarAvailable}
                aria-pressed={rightSidebarAvailable && !rightSidebarCollapsed}
                aria-label={t(rightSidebarAvailable ? (rightSidebarCollapsed ? "workspace.showSidebar" : "workspace.hideSidebar") : "workspace.sidebarChatOnly")}
                data-app-tooltip={rightSidebarAvailable ? t(rightSidebarCollapsed ? "workspace.showSidebar" : "workspace.hideSidebar") : undefined}
                data-vrcforge-right-sidebar-toggle
                onClick={onToggleRightSidebar}
              >
                {rightSidebarCollapsed || !rightSidebarAvailable ? <PanelRight className="h-4 w-4" /> : <PanelRightClose className="h-4 w-4" />}
              </Button>
            </span>
          ) : null}
          <Button variant="ghost" size="icon" onClick={onToggleTheme}>
            {theme === "dark" ? <Sun className="h-4 w-4" /> : <Moon className="h-4 w-4" />}
          </Button>
        </div>
      </header>}

      <div className="mx-auto grid w-full max-w-4xl shrink-0 gap-1.5 px-3 py-1.5 empty:hidden md:px-5" data-workspace-persistent-notices>
        {showChatStorageError ? (
          <InlineAlert tone="error" data-workspace-chat-storage-error
            action={(chatStorageNeedsDoctor ? activeView !== "doctor" : onRetryChatStorage) ? (
              <Button
                variant="ghost"
                size="xs"
                disabled={!chatStorageNeedsDoctor && chatStorageRetrying}
                aria-busy={!chatStorageNeedsDoctor && chatStorageRetrying}
                onClick={chatStorageNeedsDoctor ? onOpenDoctor : onRetryChatStorage}
              >
                {t(chatStorageNeedsDoctor ? "sidebar.doctor" : chatStorageRetrying ? "doctor.retrying" : "doctor.retry")}
              </Button>
            ) : null}>
            <div className="space-y-0.5 [overflow-wrap:anywhere]">
              <div className="font-medium">{t(chatStorageOwnerTitle ? "chat.saveUnavailable" : "chat.saveUnavailableApp")}</div>
              {chatStorageOwnerTitle && <div>{t("chat.saveSourceConversation", { title: chatStorageOwnerTitle })}</div>}
              {chatStorageDetail && <div>{chatStorageDetail}</div>}
              {chatStorageRetryUnavailable && <div role="status">{t("chat.saveRetryDisconnected")}</div>}
            </div>
          </InlineAlert>
        ) : null}
        {persistentNotice}
      </div>

      <div className="relative z-popover h-0 shrink-0" data-workspace-notices>
        <div className="pointer-events-none absolute inset-x-0 top-0 mx-auto grid max-w-4xl gap-2 px-3 pt-2 md:px-5">
          {runtimeStartupPhase && !runtimeStarting ? (
            <div role="status" className="flex flex-wrap items-center gap-x-2 gap-y-0.5 rounded-md border border-border bg-card px-3 py-1.5 text-xs text-muted-foreground shadow-floating">
              <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin text-primary/80 motion-reduce:animate-none" aria-hidden="true" />
              <span>{t(`header.runtimeStartup.${runtimeStartupPhase}`)}</span>
              {cachedListAvailable ? <span>{t("header.runtimeStartup.cachedList")}</span> : null}
            </div>
          ) : null}

          {runtimeStarting && !hasStartupIssue ? (
            <div role="status" className="flex items-center gap-2 rounded-md border border-border bg-card px-3 py-1.5 text-xs text-muted-foreground shadow-floating">
              <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin text-primary/80 motion-reduce:animate-none" aria-hidden="true" />
              <span>{t("header.reconnecting")}</span>
            </div>
          ) : null}

          {hasStartupIssue || showDoctorStartupPrompt ? (
            <div className="pointer-events-auto rounded-md bg-card shadow-floating">
              <InlineAlert
                tone={hasStartupIssue ? "error" : "warning"}
                action={<>
                  {activeView !== "doctor" && <Button variant="outline" size="xs" onClick={onOpenDoctor} disabled={loadingDoctor}>
                    {t("sidebar.doctor")}
                  </Button>}
                  <Button variant="ghost" size="xs" onClick={onRetryStartupOrHealth} disabled={loading}>
                    {loading ? t("doctor.retrying") : t("doctor.retry")}
                  </Button>
                  {!hasStartupIssue && <Button variant="ghost" size="xs" onClick={onDismissDoctorPrompt}>
                    {t("common.dismiss")}
                  </Button>}
                </>}
              >
                <div className="space-y-0.5">
                  <div className="font-medium">{hasStartupIssue ? t("header.startupIssueDetected") : t("header.envNeedsAttention")}</div>
                  <div className="break-words">
                    {hasStartupIssue ? t("header.startupIssueDesc") : t("header.envNeedsAttentionDesc", { errors: healthErrors, warnings: healthWarnings })}
                  </div>
                  {hasStartupIssue && developerOptionsEnabled ? <div className="break-words">{startupIssue}</div> : null}
                </div>
              </InlineAlert>
            </div>
          ) : null}

          {showErrorBanner ? (
            <div className="pointer-events-auto rounded-md bg-card shadow-floating">
              <InlineAlert tone="error" data-workspace-error
                action={onDismissError && <Button variant="ghost" size="xs" onClick={onDismissError}>
                  {t("common.dismiss")}
                </Button>}>
                {error}
              </InlineAlert>
            </div>
          ) : null}

        </div>
      </div>
    </>
  );
}
