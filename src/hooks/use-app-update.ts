import { useCallback, useEffect, useRef } from "react";
import { checkAppUpdate, type AppUpdateResult } from "../lib/api/app-update";
import { getAppUpdateSelection } from "../lib/app-preferences";

export async function checkSelectedAppUpdate(endpoint: string, refresh: boolean, signal?: AbortSignal) {
  const selection = getAppUpdateSelection();
  const result = await checkAppUpdate(endpoint, selection.channel, refresh, signal);
  return selection === getAppUpdateSelection() && result.channel === selection.channel ? result : null;
}

export function useAppUpdate(
  endpoint: string,
  backgroundRuntimeReady: boolean,
  automaticCheckEnabled: boolean,
  onUpdateAvailable: (result: AppUpdateResult) => void,
) {
  const startedRef = useRef(false);
  const checkForAppUpdateNow = useCallback(
    () => checkSelectedAppUpdate(endpoint, true),
    [endpoint],
  );

  useEffect(() => {
    if (!backgroundRuntimeReady || !automaticCheckEnabled || startedRef.current) return;
    startedRef.current = true;
    const controller = new AbortController();
    void (async () => {
      try {
        const result = await checkSelectedAppUpdate(endpoint, false, controller.signal);
        if (!controller.signal.aborted && result?.shouldNotify) {
          onUpdateAvailable(result);
        }
      } catch {
        // No update and every check failure are intentionally silent.
      }
    })();
    return () => {
      controller.abort();
    };
  }, [automaticCheckEnabled, backgroundRuntimeReady, endpoint, onUpdateAvailable]);

  return checkForAppUpdateNow;
}
