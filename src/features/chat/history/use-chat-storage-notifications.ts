import { useCallback, useEffect, useRef } from "react";
import { chatStorageOriginId } from "../../../lib/chat-storage-origin";

export function useChatStorageNotifications(
  endpoint: string, runtimeConnected: boolean, projectPrefsReady: boolean, reloadChatStorageState: () => Promise<boolean>,
) {
  const externalReloadRef = useRef(reloadChatStorageState);
  externalReloadRef.current = reloadChatStorageState;
  const externalReloadTimerRef = useRef<number | null>(null);
  const externalReloadActiveRef = useRef(false);
  const externalReloadInFlightRef = useRef(false);
  const externalReloadPendingRef = useRef(false);
  useEffect(() => {
    externalReloadActiveRef.current = runtimeConnected && projectPrefsReady;
    return () => {
      externalReloadActiveRef.current = false;
      if (externalReloadTimerRef.current !== null) {
        window.clearTimeout(externalReloadTimerRef.current);
        externalReloadTimerRef.current = null;
      }
      externalReloadPendingRef.current = false;
    };
  }, [endpoint, runtimeConnected, projectPrefsReady]);

  const notifyChatStorageChanged = useCallback((originId?: string) => {
    if (originId && originId === chatStorageOriginId()) return;
    if (!externalReloadActiveRef.current) return;
    if (externalReloadTimerRef.current !== null) window.clearTimeout(externalReloadTimerRef.current);
    const reload = () => {
      if (!externalReloadActiveRef.current) return;
      if (externalReloadInFlightRef.current) {
        externalReloadPendingRef.current = true;
        return;
      }
      externalReloadPendingRef.current = false;
      externalReloadInFlightRef.current = true;
      void externalReloadRef.current().catch(() => undefined).finally(() => {
        externalReloadInFlightRef.current = false;
        if (!externalReloadActiveRef.current || !externalReloadPendingRef.current || externalReloadTimerRef.current !== null) {
          return;
        }
        externalReloadPendingRef.current = false;
        externalReloadTimerRef.current = window.setTimeout(() => {
          externalReloadTimerRef.current = null;
          reload();
        }, 150);
      });
    };
    externalReloadTimerRef.current = window.setTimeout(() => {
      externalReloadTimerRef.current = null;
      reload();
    }, 150);
  }, []);

  return notifyChatStorageChanged;
}
