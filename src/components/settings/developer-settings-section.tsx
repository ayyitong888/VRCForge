import { Card } from "../ui/card";
import { useTranslation } from "react-i18next";
import type { DiagnosticsStatus } from "../../lib/api";
import { DiagnosticIdentityMap } from "./diagnostics-settings-panel";

type Props = {
  diagnosticsStatus: DiagnosticsStatus | null;
  compactDebugEntries: Array<{ id: string; text: string; entryCount?: number; createdAt?: string }>;
};

export function DeveloperSettingsSection({
  diagnosticsStatus,
  compactDebugEntries,
}: Props) {
  const { t } = useTranslation();
  return (
    <section className="pb-6">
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
