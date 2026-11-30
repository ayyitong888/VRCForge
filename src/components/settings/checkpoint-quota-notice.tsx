import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { fetchCheckpointArchiveUsage } from "../../lib/api/connectors";
import { Button } from "../ui/button";
import { ModalShell } from "../ui/modal-shell";
import { checkpointQuotaWarning, shouldShowCheckpointQuotaWarning } from "./checkpoint-quota-warning";
import type { CheckpointQuotaWarning } from "./checkpoint-quota-warning";

type Props = {
  endpoint: string;
  connected: boolean;
  refreshTrigger: unknown;
  onManage: () => void;
};

export function CheckpointQuotaNotice({ endpoint, connected, refreshTrigger, onManage }: Props) {
  const { t } = useTranslation();
  const [notice, setNotice] = useState<CheckpointQuotaWarning | null>(null);
  const acknowledged = useRef<CheckpointQuotaWarning | null>(null);

  useEffect(() => {
    acknowledged.current = null;
    setNotice(null);
  }, [endpoint, connected]);

  useEffect(() => {
    if (!connected || !endpoint) return;
    // App-owned, read-only quota checks use the existing authenticated IPC/API.
    // One request at a time, no connector scan; stop/abort on disconnect/unmount.
    let stopped = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const abort = new AbortController();
    async function check() {
      try {
        const usage = await fetchCheckpointArchiveUsage(endpoint, abort.signal);
        if (stopped || usage.ok !== true) return;
        const next = checkpointQuotaWarning(usage);
        if (!next) {
          acknowledged.current = null;
          setNotice(null);
        } else {
          if (acknowledged.current?.protectedOverage && !next.protectedOverage) {
            acknowledged.current = { ...acknowledged.current, protectedOverage: undefined };
          }
          setNotice(shouldShowCheckpointQuotaWarning(next, acknowledged.current) ? next : null);
        }
      } catch {
        // Missing/temporarily unavailable measurements are not zero usage.
      } finally {
        if (!stopped) timer = setTimeout(() => void check(), 60_000);
      }
    }
    void check();
    return () => {
      stopped = true;
      abort.abort();
      clearTimeout(timer);
    };
  }, [endpoint, connected, refreshTrigger]);

  function dismiss() {
    acknowledged.current = notice;
    setNotice(null);
  }

  const size = (bytes: number) => {
    const mb = bytes / 1024 / 1024;
    const format = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 });
    return mb > 0 && mb < 0.01 ? `<${format.format(0.01)} MB` : `${format.format(mb)} MB`;
  };
  return (
    <ModalShell open={Boolean(notice)} labelledBy="checkpoint-quota-title"
      describedBy="checkpoint-quota-description checkpoint-quota-guidance"
      onClose={dismiss} className="p-6">
      {notice ? <>
        <h2 id="checkpoint-quota-title" className="text-lg font-semibold">{t("settings.checkpointQuotaTitle")}</h2>
        <p id="checkpoint-quota-description" className="mt-3 text-sm text-muted-foreground">
          {t("settings.checkpointQuotaDescription", { used: size(notice.sizeBytes), limit: `${notice.maxSizeMb} MB`, excess: size(notice.excessBytes) })}
        </p>
        {notice.protectedOverage ? (
          <p id="checkpoint-quota-guidance" className="mt-3 text-sm text-warning">
            {t("settings.checkpointQuotaProtectedOverage", {
              protected: size(notice.protectedOverage.sizeBytes), excess: size(notice.protectedOverage.excessBytes),
            })}
          </p>
        ) : (
          <p id="checkpoint-quota-guidance" className="mt-3 text-sm text-muted-foreground">{t("settings.checkpointQuotaRetentionHint")}</p>
        )}
        <div className="mt-5 flex justify-end gap-2">
          <Button autoFocus variant="outline" onClick={dismiss}>{t("settings.checkpointQuotaLater")}</Button>
          <Button onClick={() => { dismiss(); onManage(); }}>{t("settings.checkpointQuotaManage")}</Button>
        </div>
      </> : null}
    </ModalShell>
  );
}
