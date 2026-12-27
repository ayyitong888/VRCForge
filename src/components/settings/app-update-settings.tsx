import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { checkSelectedAppUpdate } from "../../hooks/use-app-update";
import type { AppUpdateResult } from "../../lib/api/app-update";
import { getAppUpdateSelection, selectAppUpdateChannel } from "../../lib/app-preferences";
import { AppSelect } from "../ui/app-select";
import { AppReleaseButton, AppReleaseBadge } from "../ui/app-release";
import { Button } from "../ui/button";

export function AppUpdateSettings({ endpoint }: { endpoint: string }) {
  const { t } = useTranslation();
  const [channel, setChannel] = useState(() => getAppUpdateSelection().channel);
  const [check, setCheck] = useState<AppUpdateResult | "checking" | "failed" | null>(null);
  const pending = useRef<AbortController>();
  useEffect(() => () => pending.current?.abort(), []);

  const runCheck = async () => {
    pending.current?.abort();
    const controller = new AbortController();
    pending.current = controller;
    setCheck("checking");
    try {
      const result = await checkSelectedAppUpdate(endpoint, true, controller.signal);
      if (!controller.signal.aborted) setCheck(result?.ok ? result : "failed");
    } catch {
      if (!controller.signal.aborted) setCheck("failed");
    }
  };

  return (
    <div className="mt-4 border-t border-border pt-4" data-settings-panel="app-update">
      <h3 className="text-sm font-semibold">{t("appUpdate.channel")}</h3>
      <p className="mt-1 text-sm text-muted-foreground" id="app-update-description">
        {t(channel === "pre" ? "appUpdate.preDescription" : "appUpdate.stableDescription")}
      </p>
      <div className="mt-3 flex flex-wrap items-center gap-2">
        <AppSelect
          aria-label={t("appUpdate.channel")}
          aria-describedby="app-update-description"
          className="w-56 max-w-full"
          value={channel}
          options={[
            { value: "stable", label: t("appUpdate.stable") },
            { value: "pre", label: t("appUpdate.pre") },
          ]}
          onValueChange={(value) => {
            if (value !== "stable" && value !== "pre") return;
            selectAppUpdateChannel(value);
            setChannel(value);
            void runCheck();
          }}
        />
        <Button type="button" variant="outline" disabled={check === "checking"} onClick={() => void runCheck()}>
          {t(check === "checking" ? "appUpdate.checking" : "appUpdate.check")}
        </Button>
      </div>
      <div role="status" className="flex flex-wrap items-center gap-2 text-sm text-muted-foreground empty:hidden mt-3">
        {check === "failed" ? (
          <span className="text-destructive">{t("appUpdate.failedBody")}</span>
        ) : check && check !== "checking" ? check.status === "update_available" ? (
          <>
            <AppReleaseBadge prerelease={check.latestPrerelease} />
            <span>{t("appUpdate.dialogBody", { version: check.latestVersion })}</span>
            <AppReleaseButton releaseUrl={check.releaseUrl} />
          </>
        ) : (
          <span>{t("appUpdate.upToDateBody", { version: check.currentVersion })}</span>
        ) : null}
      </div>
    </div>
  );
}
