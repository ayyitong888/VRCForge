import type { AppUpdateChannel } from "../app-preferences";
import { hasTauriInternals, invokeTauriWithAbort, requestJson } from "./http";

export type AppUpdateStatus = "update_available" | "up_to_date" | "unavailable" | "cancelled";

export type AppUpdateResult = {
  ok: boolean;
  schema: "vrcforge.app_update.v1";
  status: AppUpdateStatus;
  channel: AppUpdateChannel;
  currentVersion: string;
  currentPrerelease?: boolean;
  latestVersion: string;
  latestPrerelease: boolean;
  releaseUrl: string;
  shouldNotify: boolean;
};

export type AppUpdatePromptState = {
  source: "startup" | "tray";
  result: AppUpdateResult | null;
};

export async function checkAppUpdate(
  endpoint: string,
  channel: AppUpdateChannel,
  refresh = false,
  signal?: AbortSignal,
): Promise<AppUpdateResult> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort<AppUpdateResult>("check_app_update", {
      request: { timeoutMs: 4000, channel, refresh },
    }, signal);
  }
  return requestJson<AppUpdateResult>(`${endpoint}/api/app/update?channel=${channel}&refresh=${refresh}`, { timeoutMs: 4000, signal });
}

export async function openAppReleaseUrl(releaseUrl: string): Promise<void> {
  if (hasTauriInternals()) {
    await invokeTauriWithAbort<void>("open_app_release_url", {
      request: { releaseUrl },
    });
    return;
  }
  // noopener returns null even when the browser opens the release page.
  window.open(releaseUrl, "_blank", "noopener,noreferrer");
}
