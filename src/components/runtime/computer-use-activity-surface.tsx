import { AlertCircle, Check, LoaderCircle, MonitorUp, Pause, Square, X } from "lucide-react";
import { getCurrentWindow } from "@tauri-apps/api/window";
import { useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { useTranslation } from "react-i18next";
import type { ThemeMode } from "../../lib/app-preferences";
import type { AgentDesktopAction } from "../../lib/api";
import { hasTauriInternals } from "../../lib/api/http";
import {
  resolveComputerUseVisualTokens,
  type ComputerUseVisualPhase,
} from "../../lib/computer-use-visuals";
import { cn } from "../../lib/utils";
import { Button } from "../ui/button";

type ComputerUseActivitySurfaceProps = {
  actions: AgentDesktopAction[];
  recentActions?: AgentDesktopAction[];
  cancellingActionIds: string[];
  theme: ThemeMode;
  onChooseApp?: (actionId: string, app: string, choice: string) => void;
  onOpenApp?: (actionId: string) => void | Promise<void>;
  onCancel: (actionId: string) => void | Promise<void>;
};

const EMBEDDED_NATIVE_PROVIDER = "embedded-ctypes-win32";
const NO_ACTIONS: AgentDesktopAction[] = [];

export function usesNativeComputerUseOverlay(action: AgentDesktopAction): boolean {
  if (action.provider === EMBEDDED_NATIVE_PROVIDER) {
    return true;
  }
  const candidates = action.bridgeCandidates ?? [];
  return (
    action.status === "requested" &&
    candidates.length > 0 &&
    candidates.every((candidate) => candidate.provider === EMBEDDED_NATIVE_PROVIDER)
  );
}

function activeDesktopAction(actions: AgentDesktopAction[]): AgentDesktopAction | null {
  const eligible = actions.filter((action) =>
    ["computer_use", "desktop_rescue"].includes(action.action || "") &&
    ["requested", "claimed", "running", "waiting_for_user", "cancel_requested"].includes(action.status || "") &&
    (Boolean(action.appConsent) || !usesNativeComputerUseOverlay(action)),
  );
  return (
    eligible.find((action) => action.status === "cancel_requested") ??
    eligible.find((action) => activityPhase(action) === "waiting_for_user") ??
    eligible.find((action) => activityPhase(action) === "running") ??
    eligible[0] ??
    null
  );
}

function activityPhase(action: AgentDesktopAction): ComputerUseVisualPhase {
  if (action.status === "cancel_requested") {
    return "stopping";
  }
  if (action.appConsent || action.status === "waiting_for_user") return "waiting_for_user";
  if (["completed", "succeeded"].includes(action.status || "")) return "completed";
  if (["failed", "error"].includes(action.status || "")) return "error";
  return ["claimed", "running", "in_progress"].includes(action.status || "") ? "running" : "starting";
}

function actionMetadata(action: AgentDesktopAction): Record<string, unknown> {
  return { ...(action.paramsSummary || {}), ...(action.params || {}), ...(action.resultSummary || {}), ...(action.result || {}) };
}

function stringMetadata(action: AgentDesktopAction, keys: string[]): string {
  const metadata = actionMetadata(action);
  for (const key of keys) {
    const value = metadata[key];
    if (typeof value === "string" && value.trim()) return value.trim();
  }
  return "";
}

export function ComputerUseActivitySurface({
  actions,
  recentActions = NO_ACTIONS,
  cancellingActionIds,
  theme,
  onCancel, onChooseApp, onOpenApp,
}: ComputerUseActivitySurfaceProps) {
  const { t } = useTranslation();
  const active = activeDesktopAction(actions);
  const activeId = active?.actionId || active?.id || "";
  const consentApp = active?.status !== "cancel_requested" ? active?.appConsent : undefined;
  const [lastActiveId, setLastActiveId] = useState("");
  const terminal = !active && lastActiveId
    ? recentActions.find(item => (item.actionId || item.id) === lastActiveId
      && !usesNativeComputerUseOverlay(item) && ["completed", "failed", "error"].includes(item.status || ""))
    : undefined;
  useEffect(() => {
    if (activeId) setLastActiveId(activeId);
  }, [activeId]);
  useEffect(() => {
    if (!terminal) return;
    const timeout = window.setTimeout(() => setLastActiveId(""), terminal.status === "completed" ? 1400 : 3500);
    return () => window.clearTimeout(timeout);
  }, [terminal?.actionId, terminal?.status]);
  useEffect(() => {
    if (!consentApp || !onChooseApp) return;
    const confirmOnce = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.repeat || event.key !== "Enter"
        || !event.ctrlKey || !event.shiftKey || event.altKey || event.metaKey) return;
      event.preventDefault();
      onChooseApp(activeId, consentApp, "once");
    };
    window.addEventListener("keydown", confirmOnce);
    return () => window.removeEventListener("keydown", confirmOnce);
  }, [activeId, consentApp, onChooseApp]);

  const action = active || terminal;
  if (!action || typeof document === "undefined") {
    return null;
  }

  const actionId = action.actionId || action.id || "";
  const phase = activityPhase(action);
  const cancelling = phase === "stopping" || cancellingActionIds.includes(actionId);
  const title = t(`computerUse.${phase}`);
  const appLabel = (action.appConsent || stringMetadata(action, ["appLabel", "appName", "application", "targetApp", "app"]))
    .split(/[\\/]/).at(-1)?.replace(/\.exe$/i, "") || "";
  const liveStep = stringMetadata(action, ["liveStep", "currentStep", "step", "stepLabel", "operation"]);
  const waiting = phase === "waiting_for_user";
  const detail = waiting ? t("computerUse.waiting_for_user")
    : phase === "error" ? action.error || title
      : liveStep || action.promptSummary || t("computerUse.defaultDetail");
  const Icon = phase === "completed" ? Check : phase === "error" ? AlertCircle
    : waiting ? Pause : phase === "starting" ? LoaderCircle : MonitorUp;
  const visuals = resolveComputerUseVisualTokens(theme, phase);
  const openApp = async () => {
    try {
      if (onOpenApp) await onOpenApp(actionId);
      else if (hasTauriInternals()) await getCurrentWindow().setFocus();
    } catch (error) {
      console.error("Could not focus VRCForge from the Computer Use banner.", error);
    } finally {
      setLastActiveId(current => current === actionId ? "" : current);
    }
  };

  return createPortal(
    <div
      className="computer-use-overlay pointer-events-none fixed inset-0 z-toast"
      style={visuals.style}
      data-vrcforge-computer-use
      data-state={phase}
      data-action-id={actionId}
      data-app-label={appLabel || undefined}
      data-live-step={liveStep || undefined}
      data-visual-palette={visuals.palette}
    >
      <div
        aria-hidden="true"
        className="computer-use-glow absolute inset-0"
        data-vrcforge-computer-use-glow
      />

      <div
        className={cn("computer-use-banner absolute left-1/2 top-3 flex -translate-x-1/2 items-center gap-2 rounded-[var(--radius)] px-2",
          waiting ? "min-h-16 w-[min(760px,calc(100vw-36px))]" : "min-h-10 w-[min(560px,calc(100vw-36px))]")}
        data-vrcforge-computer-use-banner
      >
        <div className="computer-use-icon grid h-6 w-6 shrink-0 place-items-center rounded-md">
          <Icon className="h-4 w-4" strokeWidth={2} aria-hidden="true" />
        </div>
        <div className="flex min-w-0 flex-1 items-center gap-2 text-sm" role="status" aria-live="polite" aria-atomic="true">
          {waiting ? <div className="min-w-0">
            <div className="truncate font-semibold leading-5" data-app-tooltip={action.appConsent ? t("computerUse.allowApp", { app: appLabel }) : appLabel}>
              {action.appConsent ? t("computerUse.allowApp", { app: appLabel }) : appLabel || title}
            </div>
            <div className="truncate text-xs text-muted-foreground">{detail}</div>
          </div> : <>
            {appLabel && !terminal && <span className="computer-use-icon max-w-28 shrink-0 truncate rounded-md px-1.5 py-0.5 text-xs font-semibold" data-app-tooltip={appLabel}>{appLabel}</span>}
            <div className="min-w-0 truncate" data-app-tooltip={phase === "completed" ? title : detail}>
              {phase === "completed" || phase === "starting" && !liveStep ? title : detail}
            </div>
          </>}
        </div>
        {consentApp && onChooseApp && <div className="flex shrink-0 items-center gap-1">
          {(["once", "always", "deny"] as const).map((choice) => (
            <Button key={choice} type="button" size="xs" variant={choice === "once" ? "primary" : "ghost"}
              className="pointer-events-auto" aria-keyshortcuts={choice === "once" ? "Control+Shift+Enter" : undefined}
              onClick={() => onChooseApp(actionId, consentApp, choice)}>
              {t(`computerUse.${choice}`)}
              {choice === "once" && <kbd aria-hidden="true" className="ml-1 text-2xs" data-vrcforge-computer-use-handoff-hotkey>Ctrl+Shift+Enter</kbd>}
            </Button>
          ))}
        </div>}
        {phase === "error" && <>
          <Button type="button" size="xs" className="pointer-events-auto shrink-0"
            data-vrcforge-computer-use-open-app onClick={() => void openApp()}>
            {t("computerUse.openApp")}
          </Button>
          <Button type="button" size="xs" variant="outline" className="pointer-events-auto shrink-0"
            onClick={() => setLastActiveId("")}>
            <X className="h-3.5 w-3.5" aria-hidden="true" />
            {t("common.close")}
          </Button>
        </>}
        {phase !== "completed" && phase !== "error" && <button
          type="button"
          className="computer-use-stop pointer-events-auto inline-flex h-7 shrink-0 items-center gap-1.5 rounded-md px-2.5 text-xs font-semibold transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-55"
          onClick={() => void onCancel(actionId)}
          disabled={!actionId || cancelling}
          data-app-tooltip={t("computerUse.cancel")} aria-label={t("computerUse.cancel")}
          data-vrcforge-computer-use-cancel
        >
          <Square className="h-3.5 w-3.5 fill-current" />
          <span>{cancelling ? t("computerUse.cancelling") : t("computerUse.cancel")}</span>
        </button>}
      </div>
    </div>,
    document.body,
  );
}
