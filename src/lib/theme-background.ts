import { convertFileSrc, invoke } from "@tauri-apps/api/core";
import { isTauriRuntime } from "./app-runtime";
import type { ComputerUseAppearance } from "./computer-use-visuals";

const LEGACY_DATA_URL_PATTERN = /^data:image\/(png|jpeg|webp|gif);base64,/i;
let appearanceSync = Promise.resolve();

export async function syncThemeAppearance(appearance: ComputerUseAppearance): Promise<void> {
  if (!isTauriRuntime()) return;
  const sync = () => invoke<void>("sync_theme_appearance", { appearance });
  // Keep rapid palette changes in selection order even when an earlier write fails.
  appearanceSync = appearanceSync.then(sync, sync);
  await appearanceSync;
}

export async function pickThemeBackground(): Promise<string | null> {
  if (!isTauriRuntime()) {
    throw new Error("Background images require the desktop App.");
  }
  return invoke<string | null>("pick_theme_background");
}

export async function clearThemeBackground(): Promise<void> {
  if (!isTauriRuntime()) return;
  await invoke("clear_theme_background");
}

export async function authorizeThemeBackground(path: string): Promise<string> {
  if (!isTauriRuntime()) throw new Error("Background images require the desktop App.");
  return invoke<string>("authorize_theme_background", { path });
}

export async function migrateLegacyThemeBackground(dataUrl: string): Promise<string> {
  const match = dataUrl.match(LEGACY_DATA_URL_PATTERN);
  if (!match || !isTauriRuntime()) {
    throw new Error("The previous background image cannot be migrated in this environment.");
  }
  const response = await fetch(dataUrl);
  const bytes = Array.from(new Uint8Array(await response.arrayBuffer()));
  return invoke<string>("import_legacy_theme_background", {
    bytes,
    extension: match[1].toLowerCase(),
  });
}

export function themeBackgroundAssetUrl(path: string): string {
  return path && isTauriRuntime() ? convertFileSrc(path) : "";
}
