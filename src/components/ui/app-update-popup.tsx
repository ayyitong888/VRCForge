import { useCallback, useRef } from "react";
import { useTranslation } from "react-i18next";
import type { AppUpdatePromptState } from "../../lib/api/app-update";
import { AppReleaseBadge, AppReleaseButton } from "./app-release";
import { Button } from "./button";
import { Checkbox } from "./checkbox";
import { ModalShell } from "./modal-shell";

export function AppUpdatePopup({
  prompt,
  automaticCheckEnabled,
  onAutomaticCheckEnabledChange,
  onDismiss,
}: {
  prompt: AppUpdatePromptState | null;
  automaticCheckEnabled: boolean;
  onAutomaticCheckEnabledChange: (enabled: boolean) => void;
  onDismiss: () => void;
}) {
  const { t } = useTranslation();
  const dismissRef = useRef<HTMLButtonElement>(null);
  const dismiss = useCallback(() => onDismiss(), [onDismiss]);

  if (!prompt) return null;

  const result = prompt.result;
  const updateAvailable = result?.status === "update_available";
  const upToDate = result?.status === "up_to_date";
  const titleKey = updateAvailable
    ? "appUpdate.dialogTitle"
    : upToDate
      ? "appUpdate.upToDateTitle"
      : "appUpdate.failedTitle";
  const bodyKey = updateAvailable
    ? "appUpdate.dialogBody"
    : upToDate
      ? "appUpdate.upToDateBody"
      : "appUpdate.failedBody";

  return (
    <ModalShell open={Boolean(prompt)} onClose={dismiss} closeOnBackdrop initialFocusRef={dismissRef} labelledBy="app-update-popup-title" describedBy="app-update-popup-body"
      dataAttributes={{ "data-vrcforge-app-update-popup": "true" }} className="w-full max-w-md">
        <h2 id="app-update-popup-title" className="flex flex-wrap items-center gap-2 text-base font-semibold">
          {t(titleKey)}
          {updateAvailable ? <AppReleaseBadge prerelease={result.latestPrerelease} /> : null}
        </h2>
        <p id="app-update-popup-body" className="mt-2 text-sm leading-relaxed text-muted-foreground">
          {t(bodyKey, { version: updateAvailable ? result.latestVersion : result?.currentVersion })}
        </p>
        {prompt.source === "startup" ? (
          <label className="mt-4 flex cursor-pointer items-center gap-2 text-sm text-muted-foreground">
            <Checkbox
              checked={!automaticCheckEnabled}
              data-vrcforge-disable-automatic-update-check
              onCheckedChange={(checked) => onAutomaticCheckEnabledChange(!checked)}
            />
            {t("appUpdate.disableAutomaticCheck")}
          </label>
        ) : null}
        <div className="mt-5 flex flex-wrap justify-end gap-2">
          <Button ref={dismissRef} type="button" variant="secondary" data-vrcforge-app-update-dismiss onClick={dismiss}>
            {t("common.dismiss")}
          </Button>
          {updateAvailable ? <AppReleaseButton key={result.releaseUrl} releaseUrl={result.releaseUrl} /> : null}
        </div>
    </ModalShell>
  );
}
