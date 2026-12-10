import { useCallback, useLayoutEffect, useRef, useState, type RefObject } from "react";

type ReadingPosition = { top: number; pinned: boolean; anchorId?: string; offset?: number };
type ActiveScroll = {
  key: string;
  node: HTMLDivElement;
  pinned: boolean;
  top: number;
  height: number;
  viewport: number;
  order: string[];
};
type PageLoad = (commitToken: object) => Promise<boolean>;

const itemSelector = "[data-conversation-item-id]";

function findItem(node: HTMLDivElement, id: string) {
  return node.querySelector<HTMLElement>(`[data-conversation-item-id="${CSS.escape(id)}"]`);
}

function moveScroll(scroll: ActiveScroll, top: number) {
  const { node } = scroll;
  const target = Math.max(0, Math.min(top, node.scrollHeight - node.clientHeight));
  if (Math.abs(target - node.scrollTop) >= 0.5) node.scrollTop = target;
  // The browser may clamp the assignment and deliver its scroll event later.
  scroll.top = node.scrollTop;
  scroll.height = node.scrollHeight;
  scroll.viewport = node.clientHeight;
}

function readerMovement(scroll: ActiveScroll, remaining: number) {
  const delta = scroll.node.scrollTop - scroll.top;
  // A smaller scroll range can clamp the old position without reader input.
  return delta < 0 && remaining <= 0 ? 0 : delta;
}

/** Follow a growing transcript only while its reader is at the bottom. */
export function useConversationScroll({ chatKey, endRef, loadOlder, loadNewer, loadLatest, rememberAnchor, pageCommit, scrollToMessage }: {
  chatKey: string;
  endRef: RefObject<HTMLDivElement>;
  loadOlder?: PageLoad;
  loadNewer?: PageLoad;
  loadLatest?: PageLoad;
  rememberAnchor?: (itemId?: string) => void;
  pageCommit?: object;
  scrollToMessage?: (itemId: string) => boolean;
}) {
  const positions = useRef(new Map<string, ReadingPosition>());
  const active = useRef<ActiveScroll>();
  const observer = useRef<ResizeObserver>();
  const resize = useRef<() => void>();
  const pending = useRef<object>();
  const selectingLatest = useRef<object>();
  const [pinned, setPinned] = useState(true);

  const captureReadingPosition = useCallback((scroll: ActiveScroll) => {
    const { node } = scroll;
    scroll.top = node.scrollTop;
    scroll.height = node.scrollHeight;
    scroll.viewport = node.clientHeight;
    const entries = scroll.pinned ? [] : Array.from(node.querySelectorAll<HTMLElement>(itemSelector));
    scroll.order = entries.map(item => item.dataset.conversationItemId!);
    const top = node.getBoundingClientRect().top;
    const anchor = entries.find(item => {
      const rect = item.getBoundingClientRect();
      return rect.height > 0 && rect.bottom > top;
    });
    const anchorId = anchor?.dataset.conversationItemId;
    positions.current.set(scroll.key, { top: scroll.top, pinned: scroll.pinned, anchorId,
      offset: anchor ? anchor.getBoundingClientRect().top - top : undefined });
    rememberAnchor?.(anchorId);
  }, [rememberAnchor]);

  const onScroll = useCallback((node: HTMLDivElement, edge?: "older" | "newer") => {
    const scroll = active.current;
    if (!scroll || scroll.key !== chatKey || scroll.node !== node) return;
    if (scroll.pinned && !edge && (selectingLatest.current || scroll.height !== node.scrollHeight || scroll.viewport !== node.clientHeight)) {
      // Virtual row measurement can change both the range and the position
      // before the browser sends its scroll event. Keep following the tail.
      moveScroll(scroll, node.scrollHeight);
      return;
    }
    const remaining = Math.max(0, node.scrollHeight - node.clientHeight - node.scrollTop);
    const delta = readerMovement(scroll, remaining);
    const edgeLoad = edge === "older" ? loadOlder : edge === "newer" ? loadNewer : undefined;
    // Events from our own corrections report the position already recorded.
    if (!edgeLoad && !delta) return;
    scroll.pinned = !edgeLoad && delta > 0 && !loadNewer && remaining < 24;
    captureReadingPosition(scroll);
    setPinned(scroll.pinned);

    const margin = Math.max(72, node.clientHeight / 2);
    const load = edgeLoad ?? (delta < 0 && node.scrollTop <= margin ? loadOlder
      : delta > 0 && remaining <= margin ? loadNewer : undefined);
    if (!load || scroll.pinned || pending.current) return;
    const token = {};
    pending.current = token;
    const release = () => {
      if (pending.current === token) pending.current = undefined;
    };
    void load(token).then(release, release);
  }, [chatKey, loadOlder, loadNewer, captureReadingPosition]);

  const reconcile = (scroll: ActiveScroll, pageCommitted = false) => {
    // A native scroll can move the viewport before its scroll event runs. Read
    // the movement before a parent layout pass or ResizeObserver corrects it.
    if (!pageCommitted) onScroll(scroll.node);
    const { node } = scroll;
    if (scroll.pinned) {
      moveScroll(scroll, node.scrollHeight);
      return;
    }
    const saved = positions.current.get(scroll.key);
    if (!saved?.anchorId) return;
    // If the page commits before a native scroll event is delivered, apply
    // that movement to the last offset measured against the previous rows.
    const movement = pageCommitted ? readerMovement(scroll, node.scrollHeight - node.clientHeight - node.scrollTop) : 0;
    let anchor = findItem(node, saved.anchorId);
    if (!anchor) {
      // When the bounded window evicts this message, prefer the closest
      // surviving message from the previous window in reading order.
      const index = scroll.order.indexOf(saved.anchorId);
      for (let distance = 1; index >= 0 && !anchor && distance < scroll.order.length; distance++) {
        for (const id of [scroll.order[index + distance], scroll.order[index - distance]]) {
          if (id && (anchor = findItem(node, id))) break;
        }
      }
    }
    if (!anchor) {
      if (pageCommitted) captureReadingPosition(scroll);
      return;
    }
    const same = anchor.dataset.conversationItemId === saved.anchorId;
    const offset = same ? (saved.offset ?? 0) - movement : Math.max(0, saved.offset ?? 0);
    const delta = anchor.getBoundingClientRect().top - node.getBoundingClientRect().top - offset;
    moveScroll(scroll, node.scrollTop + delta);
    if (!same || movement) captureReadingPosition(scroll);
  };

  // Layout effects see the new rows before paint, including remounts inside a
  // different turn group. ResizeObserver handles subsequent height changes.
  useLayoutEffect(() => {
    const end = endRef.current;
    const node = end?.closest<HTMLDivElement>("[data-chat-history-scroll]");
    if (!node) {
      observer.current?.disconnect();
      active.current = undefined;
      pending.current = undefined;
      selectingLatest.current = undefined;
      return;
    }
    let scroll = active.current;
    if (scroll?.key !== chatKey || scroll.node !== node) {
      observer.current?.disconnect();
      pending.current = undefined;
      selectingLatest.current = undefined;
      const saved = positions.current.get(chatKey);
      scroll = { key: chatKey, node, pinned: saved?.pinned ?? true, top: node.scrollTop,
        height: node.scrollHeight, viewport: node.clientHeight, order: [] };
      active.current = scroll;
      moveScroll(scroll, scroll.pinned ? node.scrollHeight : saved?.top ?? 0);
      setPinned(scroll.pinned);
      observer.current = new ResizeObserver(() => resize.current?.());
      observer.current.observe(node);
      if (end?.parentElement) observer.current.observe(end.parentElement);
    }
    resize.current = () => {
      if (active.current === scroll) reconcile(scroll);
    };
    const pageCommitted = pageCommit !== undefined && pending.current === pageCommit;
    reconcile(scroll, pageCommitted);
    if (pageCommitted) pending.current = undefined;
  });

  useLayoutEffect(() => () => {
    observer.current?.disconnect();
    active.current = undefined;
    pending.current = undefined;
    selectingLatest.current = undefined;
    resize.current = undefined;
  }, []);

  const scrollToBottom = useCallback(() => {
    const scroll = active.current;
    if (!scroll || scroll.key !== chatKey) return;
    pending.current = undefined;
    if (loadNewer && loadLatest) {
      const selection = {};
      selectingLatest.current = selection;
      const finish = () => { if (selectingLatest.current === selection) selectingLatest.current = undefined; };
      void loadLatest(selection).then(finish, finish);
    }
    scroll.pinned = true;
    moveScroll(scroll, scroll.node.scrollHeight);
    captureReadingPosition(scroll);
    setPinned(true);
  }, [chatKey, loadNewer, loadLatest, captureReadingPosition]);

  const revealItem = useCallback((itemId: string) => {
    const scroll = active.current;
    if (!scroll || scroll.key !== chatKey) return false;
    const target = findItem(scroll.node, itemId);
    if (!target && !scrollToMessage?.(itemId)) return false;
    scroll.pinned = false;
    target?.scrollIntoView({ block: "center" });
    target?.focus({ preventScroll: true });
    captureReadingPosition(scroll);
    setPinned(false);
    return true;
  }, [chatKey, captureReadingPosition, scrollToMessage]);

  return { pinned, onScroll, scrollToBottom, revealItem };
}
