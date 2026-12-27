import { invoke } from "@tauri-apps/api/core";
import { listen } from "@tauri-apps/api/event";
import { useLayoutEffect, useRef } from "react";
import type { AppUpdateResult } from "../../lib/api/app-update";
import { flushChatsBeforeQuit } from "../../lib/app-quit";
import { isTauriRuntime } from "../../lib/app-runtime";

type TrayActions = {
  hasActiveChat: boolean;
  showChat(): void;
  openTemporaryChat(): void;
  checkForAppUpdateNow(): Promise<AppUpdateResult | null>;
  showUpdate(result: AppUpdateResult): void;
  flush(): Promise<void>;
  reportSaveFailure(): void;
  reportQuitFailure(): void;
};

export function useTrayAndQuit(actions: TrayActions) {
  const latest = useRef(actions);
  useLayoutEffect(() => { latest.current = actions; });

  useLayoutEffect(() => {
    if (!isTauriRuntime()) return;
    let active = true;
    let quitting = false;
    const cleanups: Array<() => void> = [];

    function subscribe(event: string, handle: () => void) {
      void listen(event, () => {
        if (active) handle();
      }).then((unlisten) => {
        if (active) cleanups.push(unlisten);
        else unlisten();
      }).catch(() => undefined);
    }

    subscribe("vrcforge-tray-open-chat", () => {
      const { showChat, hasActiveChat, openTemporaryChat } = latest.current;
      showChat();
      if (!hasActiveChat) openTemporaryChat();
    });
    subscribe("vrcforge-tray-check-update", () => {
      void latest.current.checkForAppUpdateNow().then((result) => {
        if (active && result?.shouldNotify) latest.current.showUpdate(result);
      }).catch(() => undefined);
    });
    // Windows tray Quit exits natively. Only graceful requests wait for history.
    subscribe("vrcforge-app-quit-requested", () => {
      if (quitting) return;
      quitting = true;
      void flushChatsBeforeQuit(latest.current.flush, async () => {
        if (active) await invoke("confirm_app_quit");
      }).then((result) => {
        if (active && result === "persistence_failed") {
          quitting = false;
          latest.current.reportSaveFailure();
        }
      }).catch(() => {
        quitting = false;
        if (active) latest.current.reportQuitFailure();
      });
    });

    return () => {
      active = false;
      for (const unlisten of cleanups) unlisten();
    };
  }, []);
}
