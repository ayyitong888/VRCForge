import { Check } from "lucide-react";
import { useTranslation } from "react-i18next";
import type { ExecutionMode, PermissionState } from "../../lib/api";
import { EXECUTION_MODES, executionModeLabel, permissionVisualState } from "../../lib/permission-ui";
import { cn } from "../../lib/utils";
import { Badge } from "../ui/badge";
import { Button } from "../ui/button";

type Props = {
  computerUseApps?: string[];
  onRemoveDesktopApp?: (app: string) => void;
  permission: PermissionState | null;
  loading: boolean;
  runtimeConnected: boolean;
  onSwitchMode: (mode: ExecutionMode) => void;
};

export function PermissionsSettingsSection({
  computerUseApps,
  onRemoveDesktopApp,
  permission,
  loading,
  runtimeConnected,
  onSwitchMode,
}: Props) {
  const { t } = useTranslation();
  const currentPermissionVisual = permissionVisualState(permission);
  return (
    <section className="pb-6" data-settings-panel="permissions">
      <div className="flex min-w-0 items-center gap-2">
        <h2 className="truncate text-base font-semibold">{t("settings.permissionMode")}</h2>
        <Badge tone={currentPermissionVisual.badgeTone} className="shrink-0">
          {t("settings.currentMode", { mode: executionModeLabel(permission?.executionMode) })}
        </Badge>
      </div>
      <p className="mt-1 text-sm text-muted-foreground">{t("settings.permissionModeDescription")}</p>
      <div className="mt-4 grid gap-3">
        {EXECUTION_MODES.map((mode) => {
          const modeVisual = permissionVisualState(undefined, mode.value);
          const selected = (permission?.executionMode || "approval") === mode.value;
          const showFullPermissionHistory = mode.value === "roslyn_full_auto" && !selected
            && permission?.roslynFullAutoEverEnabled === true;
          const titleColorClass = mode.value === "approval"
            ? (selected ? "text-primary" : "text-foreground")
            : modeVisual.textClass;
          return (
            <button
              key={mode.value}
              type="button"
              disabled={loading || !runtimeConnected}
              onClick={() => onSwitchMode(mode.value)}
              className={cn(
                "grid min-w-0 gap-1 rounded-xl border px-4 py-3 text-left transition-colors disabled:opacity-50",
                selected ? modeVisual.selectedClass : cn("border-border", modeVisual.hoverClass),
              )}
            >
              <div className="flex min-w-0 items-center gap-2">
                <span className={cn("truncate text-sm font-medium", titleColorClass)}>{t(mode.labelKey)}</span>
                {mode.value === "roslyn_full_auto" ? (
                  <Badge tone={modeVisual.badgeTone} className="shrink-0">
                    {t("settings.highRisk")}
                  </Badge>
                ) : null}
                {showFullPermissionHistory ? (
                  <Badge tone="warn" className="shrink-0">
                    {t("settings.everEnabled")}
                  </Badge>
                ) : null}
                {selected ? <Check className={cn("ml-auto h-4 w-4 shrink-0", titleColorClass)} /> : null}
              </div>
              <div className="text-xs text-muted-foreground">{t(mode.descriptionKey)}</div>
              {showFullPermissionHistory ? (
                <div className="text-xs text-warning">{t("settings.fullPermissionHistoryNotice")}</div>
              ) : null}
            </button>
          );
        })}
      </div>
      {Boolean(computerUseApps?.length) && <h2 className="mt-6 text-base font-semibold">{t("settings.computerUse")}</h2>}
      {computerUseApps?.map((app) => <div key={app} className="flex items-center gap-2 break-all">
        <span>{app}</span><Button variant="outline" onClick={() => onRemoveDesktopApp?.(app)}>{t("computerUse.removeApp")}</Button>
      </div>)}
    </section>
  );
}
