import { listen } from "@tauri-apps/api/event";
import { useTranslation } from "react-i18next";

export type PackageProgress = {
  scope: "create" | "agent";
  requestId: string;
  sessionId?: string;
  clientTurnId?: string;
  phase: "resolving" | "downloading" | "cached" | "extracting" | "verifying" | "done" | "failed";
  packages: string[];
  completed?: number;
  total?: number;
  downloadedBytes?: number;
};

export function listenPackageProgress(handler: (data: PackageProgress) => void): Promise<() => void> {
  return listen<{ type: string; payload?: PackageProgress }>("vrcforge-backend-event", ({ payload: event }) => {
    if (event.type === "packageProgress" && event.payload) handler(event.payload);
  });
}

function formatDownloadedSize(bytes: number, locale: string) {
  const units = ["byte", "kilobyte", "megabyte", "gigabyte", "terabyte"];
  let unit = 0;
  let amount = bytes;
  while (amount >= 1000 && unit < units.length - 1) {
    amount /= 1000;
    unit += 1;
  }
  return new Intl.NumberFormat(locale, {
    style: "unit", unit: units[unit], unitDisplay: unit === 0 ? "long" : "short", maximumFractionDigits: 1,
  }).format(amount);
}

export function PackageProgressBar({ progress }: { progress: PackageProgress }) {
  const { t, i18n } = useTranslation();
  const { phase, packages, completed, total, downloadedBytes } = progress;
  const knownCount = total !== undefined && total > 0 && completed !== undefined;
  const hasCompletedPackages = knownCount && completed > 0;
  const label = t(`project.packageProgress.${phase}`);
  const names = packages.join(", ");
  return (
    <div className="min-w-0 space-y-1.5 rounded-md border border-primary/20 bg-primary/5 px-3 py-2.5">
      <div className="flex flex-wrap items-baseline justify-between gap-x-2 gap-y-1 text-xs">
        <span className="font-medium text-foreground">{label}</span>
        {knownCount && <span className="tabular-nums text-muted-foreground">{t("project.packageProgress.count", { completed, total })}</span>}
      </div>
      <div className="relative h-1.5 overflow-hidden rounded-full bg-muted">
        <progress aria-label={label} className="block h-full w-full accent-primary indeterminate:opacity-0 [&[value]::-webkit-progress-bar]:bg-muted [&[value]::-webkit-progress-value]:rounded-full [&[value]::-webkit-progress-value]:bg-primary"
          max={knownCount ? total : undefined} value={hasCompletedPackages ? completed : undefined} />
        {!hasCompletedPackages && (
          <span aria-hidden="true" className="pointer-events-none absolute inset-0 bg-gradient-to-r from-primary/20 via-primary to-primary/20 motion-safe:animate-pulse" />
        )}
      </div>
      {names && <p className="line-clamp-2 break-all text-xs text-muted-foreground" title={names}>{names}</p>}
      {phase === "downloading" && downloadedBytes !== undefined && (
        <p className="text-xs tabular-nums text-muted-foreground">{t("project.packageProgress.bytes", {
          size: formatDownloadedSize(downloadedBytes, i18n.language),
        })}</p>
      )}
    </div>
  );
}
