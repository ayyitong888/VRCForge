import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { openAppReleaseUrl, type AppUpdatePromptState } from "../../lib/api/app-update";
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
  const [openingRelease, setOpeningRelease] = useState(false);
  const [openReleaseError, setOpenReleaseError] = useState("");
  const dismissRef = useRef<HTMLButtonElement>(null);
  const dismiss = useCallback(() => onDismiss(), [onDismiss]);

  useEffect(() => {
    if (!prompt) return;
    setOpeningRelease(false);
    setOpenReleaseError("");
  }, [prompt, dismiss]);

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

  const openRelease = async () => {
    if (!result?.releaseUrl || openingRelease) return;
    setOpeningRelease(true);
    setOpenReleaseError("");
    try {
      await openAppReleaseUrl(result.releaseUrl);
    } catch {
      setOpenReleaseError(t("appUpdate.openReleaseFailed"));
    } finally {
      setOpeningRelease(false);
    }
  };

  return (
    <ModalShell open={Boolean(prompt)} onClose={dismiss} closeOnBackdrop initialFocusRef={dismissRef} labelledBy="app-update-popup-title" describedBy="app-update-popup-body"
      dataAttributes={{ "data-vrcforge-app-update-popup": "true" }} className="w-full max-w-md">
        <h2 id="app-update-popup-title" className="text-base font-semibold">
          {t(titleKey)}
        </h2>
        <p id="app-update-popup-body" className="mt-2 text-sm leading-relaxed text-muted-foreground">
          {t(bodyKey, { version: result?.latestVersion || result?.currentVersion || "" })}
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
        {openReleaseError ? (
          <p className="mt-3 text-sm text-destructive" role="alert">
            {openReleaseError}
          </p>
        ) : null}
        <div className="mt-5 flex flex-wrap justify-end gap-2">
          <Button ref={dismissRef} type="button" variant="secondary" data-vrcforge-app-update-dismiss onClick={dismiss}>
            {t("common.dismiss")}
          </Button>
          {updateAvailable ? (
            <Button
              type="button"
              data-vrcforge-app-update-open
              disabled={openingRelease}
              onClick={() => void openRelease()}
            >
              {t("appUpdate.openRelease")}
            </Button>
          ) : null}
        </div>
    </ModalShell>
  );
}
