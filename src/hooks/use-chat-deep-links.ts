import { getCurrent, onOpenUrl } from "@tauri-apps/plugin-deep-link";
import { useCallback, useEffect, useRef } from "react";
import { hasTauriInternals } from "../lib/api/http";
import { parseVrcforgeDeepLink, type VrcforgeDeepLink } from "../lib/chat-deep-link";

export function useChatDeepLinks(ready: boolean, openLink: (link: VrcforgeDeepLink) => Promise<void> | void) {
  const handler = useRef(openLink);
  handler.current = openLink;
  const isReady = useRef(false);
  const pending = useRef<VrcforgeDeepLink[]>([]);
  const draining = useRef(false);

  const drain = useCallback(async () => {
    if (!isReady.current || draining.current) return;
    draining.current = true;
    try {
      while (isReady.current && pending.current.length) {
        const link = pending.current.shift()!;
        try {
          await handler.current(link);
        } catch {
          // A failed navigation must leave subsequent links available.
        }
      }
    } finally {
      draining.current = false;
    }
  }, []);

  const receive = useCallback((urls: string[]) => {
    const links = urls.map(parseVrcforgeDeepLink).filter(link => link !== null);
    if (!links.length) return false;
    pending.current.push(...links);
    void drain();
    return true;
  }, [drain]);

  useEffect(() => {
    if (!hasTauriInternals()) return;
    let active = true;
    let receivedEvent = false;
    let unlisten: (() => void) | undefined;
    // A warm event can replace the plugin's startup snapshot before the initial read resolves.
    void onOpenUrl((urls) => { if (active && receive(urls)) receivedEvent = true; }).then(async (cleanup) => {
      if (!active) { cleanup(); return; }
      unlisten = cleanup;
      const urls = await getCurrent();
      if (active && !receivedEvent && urls) receive(urls);
    }).catch(() => { if (active) console.error("[vrcforge:deep-link] Native link subscription failed."); });
    return () => { active = false; unlisten?.(); };
  }, [receive]);

  useEffect(() => {
    isReady.current = ready;
    void drain();
    return () => { isReady.current = false; };
  }, [drain, ready]);

  return useCallback((uri: string) => { receive([uri]); }, [receive]);
}
