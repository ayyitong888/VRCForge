import { useEffect, useState, type ReactNode } from "react";
import { getVersion } from "@tauri-apps/api/app";
import { isTauri } from "@tauri-apps/api/core";
import { getCurrentWindow } from "@tauri-apps/api/window";
import { Copy, Minus, Moon, PanelLeft, PanelLeftClose, PanelRight, PanelRightClose, Square, Sun, X } from "lucide-react";
import { useTranslation } from "react-i18next";
import type { ThemeMode } from "../../lib/app-preferences";

export function DesktopTitlebar({
  theme,
  onToggleTheme,
  leftSidebarCollapsed,
  onToggleLeftSidebar,
  rightSidebarCollapsed,
  rightSidebarAvailable,
  onToggleRightSidebar,
}: {
  theme: ThemeMode;
  onToggleTheme: () => void;
  leftSidebarCollapsed?: boolean;
  onToggleLeftSidebar?: () => void;
  rightSidebarCollapsed?: boolean;
  rightSidebarAvailable?: boolean;
  onToggleRightSidebar?: () => void;
}) {
  const desktop = isTauri();
  const [version, setVersion] = useState("");
  const [maximized, setMaximized] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    if (!desktop) return;
    const appWindow = getCurrentWindow();
    let disposed = false;
    let unlisten: (() => void) | undefined;
    const report = (cause: unknown) => {
      if (!disposed) setError(cause instanceof Error ? cause.message : String(cause));
    };
    const updateMaximized = () => appWindow.isMaximized().then((value) => {
      if (!disposed) setMaximized(value);
    });
    void getVersion().then((value) => { if (!disposed) setVersion(value); }).catch(report);
    void updateMaximized().catch(report);
    void appWindow.onResized(() => { void updateMaximized().catch(report); }).then((stop) => {
      if (disposed) stop(); else unlisten = stop;
    }).catch(report);
    return () => { disposed = true; unlisten?.(); };
  }, [desktop]);

  if (!desktop) return null;

  async function control(action: () => Promise<void>) {
    try { await action(); setError(""); }
    catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)); }
  }

  const appWindow = getCurrentWindow();
  return <DesktopTitlebarFrame version={version} theme={theme} maximized={maximized} error={error}
    onToggleTheme={onToggleTheme}
    leftSidebarCollapsed={leftSidebarCollapsed}
    onToggleLeftSidebar={onToggleLeftSidebar}
    rightSidebarCollapsed={rightSidebarCollapsed}
    rightSidebarAvailable={rightSidebarAvailable}
    onToggleRightSidebar={onToggleRightSidebar}
    onMinimize={() => void control(() => appWindow.minimize())}
    onMaximize={() => void control(() => appWindow.toggleMaximize())}
    onClose={() => void control(() => appWindow.close())} />;
}


export function DesktopTitlebarFrame({
  version,
  theme,
  maximized = false,
  error = "",
  compact = false,
  leftSidebarCollapsed = false,
  onToggleLeftSidebar,
  rightSidebarCollapsed = false,
  rightSidebarAvailable = true,
  onToggleRightSidebar,
  onToggleTheme,
  onMinimize,
  onMaximize,
  onClose,
  children,
}: {
  version: string;
  theme: ThemeMode;
  maximized?: boolean;
  error?: string;
  compact?: boolean;
  leftSidebarCollapsed?: boolean;
  onToggleLeftSidebar?: () => void;
  rightSidebarCollapsed?: boolean;
  rightSidebarAvailable?: boolean;
  onToggleRightSidebar?: () => void;
  onToggleTheme?: () => void;
  onMinimize?: () => void;
  onMaximize?: () => void;
  onClose?: () => void;
  children?: ReactNode;
}) {
  const { t } = useTranslation();
  return (
    <header className="desktop-titlebar" data-desktop-titlebar data-tauri-drag-region>
      <div className="desktop-titlebar-brand" data-tauri-drag-region>
        <span data-tauri-drag-region>VRCForge</span>
        <span className="desktop-titlebar-version" data-app-version data-tauri-drag-region>{version}</span>
      </div>
      <span className="desktop-titlebar-space" data-tauri-drag-region />
      {children}
      {error ? <span className="desktop-titlebar-error" role="alert">{error}</span> : null}
      {!compact && onToggleLeftSidebar ? (
        <button
          type="button"
          className="desktop-titlebar-pane-toggle"
          aria-pressed={!leftSidebarCollapsed}
          aria-label={t(leftSidebarCollapsed ? "workspace.showLeftSidebar" : "workspace.hideLeftSidebar")}
          data-app-tooltip={t(leftSidebarCollapsed ? "workspace.showLeftSidebar" : "workspace.hideLeftSidebar")}
          data-vrcforge-left-sidebar-toggle
          onClick={onToggleLeftSidebar}
        >
          {leftSidebarCollapsed ? <PanelLeft size={16} /> : <PanelLeftClose size={16} />}
        </button>
      ) : null}
      {!compact && onToggleRightSidebar ? (
        <span className="desktop-titlebar-pane-slot" data-app-tooltip={rightSidebarAvailable ? undefined : t("workspace.sidebarChatOnly")}>
          <button
            type="button"
            className="desktop-titlebar-pane-toggle"
            disabled={!rightSidebarAvailable}
            aria-pressed={rightSidebarAvailable && !rightSidebarCollapsed}
            aria-label={t(rightSidebarAvailable ? (rightSidebarCollapsed ? "workspace.showSidebar" : "workspace.hideSidebar") : "workspace.sidebarChatOnly")}
            data-app-tooltip={rightSidebarAvailable ? t(rightSidebarCollapsed ? "workspace.showSidebar" : "workspace.hideSidebar") : undefined}
            data-vrcforge-right-sidebar-toggle
            onClick={onToggleRightSidebar}
          >
            {rightSidebarCollapsed || !rightSidebarAvailable ? <PanelRight size={16} /> : <PanelRightClose size={16} />}
          </button>
        </span>
      ) : null}
      {!compact ? <button type="button" className="desktop-titlebar-theme" aria-label={t("window.toggleTheme")}
        data-app-tooltip={t("window.toggleTheme")} onClick={onToggleTheme}>
        {theme === "dark" ? <Sun size={16} /> : <Moon size={16} />}
      </button> : null}
      {!compact && (onToggleLeftSidebar || onToggleRightSidebar) ? (
        <span className="desktop-titlebar-divider" aria-hidden="true" />
      ) : null}
      <button type="button" aria-label={t("window.minimize")} data-app-tooltip={t("window.minimize")} onClick={onMinimize}><Minus size={16} /></button>
      {!compact ? <button type="button" aria-label={t(maximized ? "window.restore" : "window.maximize")}
        data-app-tooltip={t(maximized ? "window.restore" : "window.maximize")} onClick={onMaximize}>
        {maximized ? <Copy size={14} /> : <Square size={14} />}
      </button> : null}
      <button type="button" className="desktop-titlebar-close" aria-label={t("common.close")}
        data-app-tooltip={t("common.close")} onClick={onClose}><X size={16} /></button>
    </header>
  );
}
