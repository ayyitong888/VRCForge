import { useState } from "react";
import { useTranslation } from "react-i18next";
import { openAppReleaseUrl } from "../../lib/api/app-update";
import { Badge } from "./badge";
import { Button } from "./button";

export function AppReleaseBadge({ prerelease }: { prerelease: boolean }) {
  const { t } = useTranslation();
  return (
    <Badge tone={prerelease ? "warn" : "ok"}>
      {t(prerelease ? "appUpdate.pre" : "appUpdate.stableRelease")}
    </Badge>
  );
}

export function AppReleaseButton({ releaseUrl }: { releaseUrl: string }) {
  const { t } = useTranslation();
  const [opening, setOpening] = useState(false);
  const [failed, setFailed] = useState(false);

  const open = async () => {
    setOpening(true);
    setFailed(false);
    try {
      await openAppReleaseUrl(releaseUrl);
    } catch {
      setFailed(true);
    } finally {
      setOpening(false);
    }
  };

  return (
    <>
      {failed ? <p className="w-full text-sm text-destructive" role="alert">{t("appUpdate.openReleaseFailed")}</p> : null}
      <Button type="button" data-vrcforge-app-update-open disabled={opening || !releaseUrl} onClick={() => void open()}>
        {t("appUpdate.openRelease")}
      </Button>
    </>
  );
}
