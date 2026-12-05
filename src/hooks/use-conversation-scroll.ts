import { useCallback, useEffect, useLayoutEffect, useRef, useState, type RefObject } from "react";

type ReadingPosition = { top: number; pinned: boolean; anchorId?: string; offset?: number };

/** Follow a growing transcript only while its reader is at the bottom. */
export function useConversationScroll({ chatKey, endRef, loadOlder, loadNewer, loadLatest, rememberAnchor }: {
  chatKey: string;
  endRef: RefObject<HTMLDivElement>;
  loadOlder?: () => Promise<boolean>;
  loadNewer?: () => Promise<boolean>;
  loadLatest?: () => Promise<boolean>;
  rememberAnchor?: (itemId?: string) => void;
}) {
  const positions = useRef(new Map<string, ReadingPosition>());
  const active = useRef<{ key: string; node: HTMLDivElement; pinned: boolean; firstId?: string }>();
  const restoration = useRef<ReadingPosition>();
  const observer = useRef<ResizeObserver>();
  const [pinned, setPinned] = useState(true);
  const prepend = useRef<{ node: HTMLDivElement; anchor?: Element; top: number; first: Element | null; last: Element | null }>();

  // A layout pass covers text/timeline replacement within an existing item.
  // ResizeObserver also covers images, expanded details and viewport resizing.
  useLayoutEffect(() => {
    const node = endRef.current?.closest<HTMLDivElement>("[data-chat-history-scroll]");
    if (!node) {
      observer.current?.disconnect();
      active.current = undefined;
      return;
    }
    const changed = active.current?.key !== chatKey || active.current.node !== node;
    if (changed) {
      observer.current?.disconnect();
      prepend.current = undefined;
      const saved = positions.current.get(chatKey);
      const following = saved?.pinned ?? true;
      active.current = { key: chatKey, node, pinned: following };
      restoration.current = following ? undefined : saved;
      node.scrollTop = following ? node.scrollHeight : saved?.top ?? 0;
      setPinned(following);
      observer.current = new ResizeObserver(() => {
        if (active.current?.node === node && active.current.pinned) node.scrollTop = node.scrollHeight;
      });
      observer.current.observe(node);
      if (endRef.current?.parentElement) observer.current.observe(endRef.current.parentElement);
    }
    const firstId = node.querySelector<HTMLElement>("[data-conversation-item-id]")?.dataset.conversationItemId;
    if (!changed && !active.current?.pinned && !prepend.current && active.current?.firstId !== firstId) {
      // A catalog revision can replace the same chat window around its reading anchor.
      restoration.current = positions.current.get(chatKey);
    }
    if (active.current) active.current.firstId = firstId;
    const saved = restoration.current;
    if (saved?.anchorId) {
      const anchor = node.querySelector<HTMLElement>(`[data-conversation-item-id="${CSS.escape(saved.anchorId)}"]`);
      if (anchor) {
        node.scrollTop += anchor.getBoundingClientRect().top - node.getBoundingClientRect().top - (saved.offset || 0);
        restoration.current = undefined;
      }
    }
    if (prepend.current?.node === node && prepend.current.anchor?.isConnected) {
      const { anchor, top } = prepend.current;
      const distance = anchor.getBoundingClientRect().top - top;
      const entries = node.querySelectorAll("[data-conversation-item-id]");
      if (prepend.current.first !== entries[0] || prepend.current.last !== entries[entries.length - 1]) {
        node.scrollTop += distance;
        prepend.current = undefined;
      }
    } else if (active.current?.pinned) {
      node.scrollTop = node.scrollHeight;
    }
  });

  useEffect(() => () => {
    observer.current?.disconnect();
    active.current = undefined;
  }, []);

  const onScroll = useCallback((node: HTMLDivElement, requestOlder = false) => {
    const current = active.current;
    if (!current || current.key !== chatKey || current.node !== node) return;
    const previousTop = positions.current.get(chatKey)?.top ?? node.scrollHeight;
    const remaining = node.scrollHeight - node.scrollTop - node.clientHeight;
    current.pinned = !loadNewer && !requestOlder && remaining < 24;
    const top = node.getBoundingClientRect().top;
    const anchor = !current.pinned ? [...node.querySelectorAll<HTMLElement>("[data-conversation-item-id]")].find(
      item => item.getBoundingClientRect().bottom > top,
    ) : undefined;
    const anchorId = anchor?.dataset.conversationItemId;
    positions.current.set(chatKey, { top: node.scrollTop, pinned: current.pinned, anchorId,
      offset: anchor ? anchor.getBoundingClientRect().top - top : undefined });
    rememberAnchor?.(anchorId);
    setPinned(current.pinned);
    const margin = Math.max(72, node.clientHeight / 2);
    const load = (requestOlder || node.scrollTop < previousTop) && node.scrollTop <= margin ? loadOlder
      : !requestOlder && node.scrollTop > previousTop && remaining <= margin ? loadNewer : undefined;
    if (!load || current.pinned || prepend.current) return;
    const entries = node.querySelectorAll("[data-conversation-item-id]");
    const position = { node, anchor, top: anchor?.getBoundingClientRect().top ?? 0, first: entries[0], last: entries[entries.length - 1] };
    prepend.current = position;
    void load().then(loaded => {
      if (!loaded && prepend.current === position) prepend.current = undefined;
    });
  }, [chatKey, loadOlder, loadNewer, rememberAnchor]);

  const scrollToBottom = useCallback(() => {
    const current = active.current;
    if (!current || current.key !== chatKey) return;
    if (loadNewer) void loadLatest?.();
    rememberAnchor?.();
    current.pinned = true;
    current.node.scrollTop = current.node.scrollHeight;
    positions.current.set(chatKey, { top: current.node.scrollTop, pinned: true });
    setPinned(true);
  }, [chatKey, loadNewer, loadLatest, rememberAnchor]);

  const revealItem = useCallback((itemId: string) => {
    const current = active.current;
    if (!current || current.key !== chatKey) return false;
    const target = current.node.querySelector<HTMLElement>(`[data-conversation-item-id="${CSS.escape(itemId)}"]`);
    if (!target) return false;
    current.pinned = false;
    target.scrollIntoView({ block: "center" });
    target.focus({ preventScroll: true });
    positions.current.set(chatKey, { top: current.node.scrollTop, pinned: false });
    setPinned(false);
    return true;
  }, [chatKey]);

  return { pinned, onScroll, scrollToBottom, revealItem };
}
