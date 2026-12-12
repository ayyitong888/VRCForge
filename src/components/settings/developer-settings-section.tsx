import { Card } from "../ui/card";
import { Loader2 } from "lucide-react";
import { useTranslation } from "react-i18next";
import type { DiagnosticsStatus } from "../../lib/api";
import { Badge } from "../ui/badge";
import { Button } from "../ui/button";
import { DiagnosticIdentityMap } from "./diagnostics-settings-panel";

type Props = {
  computerUseEnabled: boolean;
  computerUseEverEnabled: boolean;
  savingAdvancedSettings: boolean;
  runtimeConnected: boolean;
  diagnosticsStatus: DiagnosticsStatus | null;
  compactDebugEntries: Array<{ id: string; text: string; entryCount?: number; createdAt?: string }>;
  onComputerUseChange: (enabled: boolean) => void;
};

export function DeveloperSettingsSection({
  computerUseEnabled,
  computerUseEverEnabled,
  savingAdvancedSettings,
  runtimeConnected,
  diagnosticsStatus,
  compactDebugEntries,
  onComputerUseChange,
}: Props) {
  const { t } = useTranslation();
  return (
    <section className="pb-6" data-settings-panel="computer-use">
      <div className="flex min-w-0 items-center gap-2">
        <h2 className="truncate text-base font-semibold">{t("settings.computerUse")}</h2>
        <Badge tone={computerUseEnabled ? "warn" : "muted"} className="shrink-0">
          {computerUseEnabled ? t("settings.enabled") : t("connector.off")}
        </Badge>
        {!computerUseEnabled && computerUseEverEnabled ? (
          <Badge tone="muted" className="shrink-0">
            {t("settings.everEnabled")}
          </Badge>
        ) : null}
      </div>
      <p className="mt-1 text-sm text-muted-foreground">{t("settings.computerUseDesc")}</p>
      <Card className="mt-4 p-4">
        <div className="flex min-w-0 flex-wrap items-center gap-3">
          <div className="min-w-0 flex-1">
            <div className="text-sm font-medium">{t("settings.computerUseExplicitOnly")}</div>
            <div className="mt-1 text-xs text-muted-foreground">{t("settings.computerUseRisk")}</div>
          </div>
          <Button
            type="button"
            variant={computerUseEnabled ? "outline" : "primary"}
            disabled={savingAdvancedSettings || !runtimeConnected}
            onClick={() => onComputerUseChange(!computerUseEnabled)}
          >
            {savingAdvancedSettings ? <Loader2 className="h-4 w-4 animate-spin" /> : null}
            {computerUseEnabled ? t("settings.turnOff") : t("settings.turnOn")}
          </Button>
        </div>
      </Card>
      <div className="mt-6" data-settings-panel="identity">
        <DiagnosticIdentityMap status={diagnosticsStatus} />
      </div>
      <Card className="mt-6 p-4" data-settings-panel="compaction">
        <div className="text-sm font-medium">{t("settings.compactDebugTitle")}</div>
        <div className="mt-1 text-xs text-muted-foreground">{t("settings.compactDebugDesc")}</div>
        <div className="mt-3 space-y-2">
          {compactDebugEntries.length ? (
            compactDebugEntries.map((entry) => (
              <details key={entry.id} className="rounded-md border border-border bg-background p-3 text-xs">
                <summary className="cursor-pointer font-medium">
                  {t("settings.compactDebugEntry", { count: entry.entryCount ?? 0, time: entry.createdAt || "-" })}
                </summary>
                <pre className="app-scrollbar mt-2 max-h-64 overflow-auto whitespace-pre-wrap break-words text-muted-foreground">
                  {entry.text}
                </pre>
              </details>
            ))
          ) : (
            <div className="text-xs text-muted-foreground">{t("settings.compactDebugEmpty")}</div>
          )}
        </div>
      </Card>
    </section>
  );
}
