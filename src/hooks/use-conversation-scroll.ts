import { useCallback, useLayoutEffect, useRef, useState, type RefObject } from "react";
import { captureContent, contentDelta, type ReadingContent } from "./conversation-reading-position";

type ReadingPosition = { content?: ReadingContent; top: number; pinned: boolean; anchorId?: string; offset?: number };
type ActiveScroll = {
  key: string;
  node: HTMLDivElement;
  pinned: boolean;
  top: number;
  height: number;
  viewport: number;
  order: string[];
  restoring?: boolean;
  navigation?: AbortSignal;
  frame?: number;
  awaitingRows?: boolean;
  fillDirection?: "older" | "newer";
};
type PageLoad = (commitToken: object, visibleItems: () => Set<string>) => Promise<boolean>;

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

function readerMovement(scroll: ActiveScroll, remaining: number, saved?: ReadingPosition) {
  const delta = scroll.node.scrollTop - scroll.top;
  // A smaller scroll range can clamp the old position without reader input.
  if (!delta || (delta < 0 && remaining <= 0)) return 0;
  // A prepend can move scrollTop while the same text stays put. Count only
  // movement in the direction the visible content actually slid.
  if (!scroll.pinned && saved?.anchorId && saved.offset !== undefined) {
    const anchor = findItem(scroll.node, saved.anchorId);
    if (anchor) {
      const offset = anchor.getBoundingClientRect().top - scroll.node.getBoundingClientRect().top;
      if ((saved.offset - offset) * Math.sign(delta) < 0.5) return 0;
    }
  }
  return delta;
}

function observeLayout(node: HTMLElement, list: HTMLElement | null, resize: () => void) {
  const sizes = new ResizeObserver(resize);
  sizes.observe(node);
  if (list) sizes.observe(list);
  // Virtuoso and local folds can commit after the parent's layout effect.
  // Measure that change before the next frame, even if the list still reports
  // its old height. Only the current reading item can trigger this correction.
  let item: HTMLElement | undefined;
  const changes = new MutationObserver(records => {
    if (item && (!item.isConnected || records.some(record => item?.contains(record.target)))) resize();
  });
  function watch(next?: HTMLElement) {
    if (item === next) return;
    if (item) sizes.unobserve(item);
    item = next;
    if (item) {
      sizes.observe(item);
      changes.observe(node, { subtree: true, childList: true, attributeFilter: ["aria-expanded"] });
      window.addEventListener("resize", resize);
    } else {
      changes.disconnect();
      window.removeEventListener("resize", resize);
    }
  }
  return { watch, disconnect() { watch(); sizes.disconnect(); } };
}

/** Follow a growing transcript only while its reader is at the bottom. */
export function useConversationScroll({ chatKey, endRef, loadOlder, loadNewer, loadLatest, rememberAnchor, pageCommit, scrollToMessage }: {
  chatKey: string;
  endRef: RefObject<HTMLDivElement>;
  loadOlder?: PageLoad;
  loadNewer?: PageLoad;
  loadLatest?: (commitToken: object) => Promise<boolean>;
  rememberAnchor?: (itemId?: string) => void;
  pageCommit?: object;
  scrollToMessage?: (itemId: string) => boolean;
}) {
  const positions = useRef(new Map<string, ReadingPosition>());
  const active = useRef<ActiveScroll>();
  const observer = useRef<ReturnType<typeof observeLayout>>();
  const resize = useRef<() => void>();
  const pending = useRef<{ newer: boolean }>();
  const selectingLatest = useRef<object>();
  const [pinned, setPinned] = useState(true);

  const captureReadingPosition = useCallback(function capture(scroll: ActiveScroll, retry = true, clicked?: HTMLElement) {
    const { node } = scroll;
    if (!node.clientHeight || !node.clientWidth) return;
    scroll.top = node.scrollTop;
    scroll.height = node.scrollHeight;
    scroll.viewport = node.clientHeight;
    const entries = scroll.pinned ? [] : Array.from(node.querySelectorAll<HTMLElement>(itemSelector));

    const viewport = node.getBoundingClientRect();
    const top = viewport.top;
    const anchor = clicked?.closest<HTMLElement>(itemSelector)
      ?? clicked?.closest("[data-chat-process-round]")?.querySelector<HTMLElement>(itemSelector)
      ?? entries.find(item => {
        const rect = item.getBoundingClientRect();
        return rect.height > 0 && rect.bottom > top && rect.top < top + node.clientHeight;
      });
    // A fast native scroll can arrive before Virtuoso mounts the new range.
    // Never replace a valid page cursor with an empty or offscreen row.
    if (!anchor && !scroll.pinned && scrollToMessage) {
      scroll.awaitingRows = retry;
      if (retry) {
        if (scroll.frame) cancelAnimationFrame(scroll.frame);
        scroll.frame = requestAnimationFrame(() => {
          if (active.current === scroll) capture(scroll, false);
        });
      }
      return;
    }
    scroll.awaitingRows = false;
    scroll.order = entries.map(item => item.dataset.conversationItemId!);
    const content = anchor && captureContent(anchor, viewport, clicked);
    observer.current?.watch(content ? anchor : undefined);
    const anchorId = anchor?.dataset.conversationItemId;
    positions.current.set(scroll.key, { top: scroll.top, pinned: scroll.pinned, anchorId, content,
      offset: anchor ? anchor.getBoundingClientRect().top - top : undefined });
    rememberAnchor?.(anchorId);
  }, [rememberAnchor, scrollToMessage]);

  const onScroll = useCallback((node: HTMLDivElement, edge?: "older" | "newer") => {
    const scroll = active.current;
    if (!scroll || scroll.key !== chatKey || scroll.node !== node) return;
    if (!node.clientHeight || !node.clientWidth) return;
    if (scroll.navigation && !scroll.navigation.aborted) return;
    if (scroll.restoring && !edge) return;
    const remaining = Math.max(0, node.scrollHeight - node.clientHeight - node.scrollTop);
    const delta = readerMovement(scroll, remaining, positions.current.get(scroll.key));
    // Upward movement takes precedence over measurements in the same frame.
    if (scroll.pinned && !edge && delta >= 0 && (selectingLatest.current || scroll.height !== node.scrollHeight || scroll.viewport !== node.clientHeight)) {
      moveScroll(scroll, node.scrollHeight);
      return;
    }
    // Virtuoso compensates a prepend and subsequent size estimates with a
    // scrollBy equal to the range change. Keep the reader's original anchor
    // until ResizeObserver can measure it against the committed layout.
    if (!edge && delta < 0 && delta === node.scrollHeight - scroll.height) return;
    const edgeLoad = edge === "older" ? loadOlder : edge === "newer" ? loadNewer : undefined;
    // Events from our own corrections report the position already recorded.
    if (!edgeLoad && !delta) {
      scroll.top = node.scrollTop;
      return;
    }
    scroll.fillDirection = undefined;
    scroll.pinned = !edgeLoad && delta > 0 && !loadNewer && remaining < 24;
    captureReadingPosition(scroll);
    setPinned(scroll.pinned);

    const margin = Math.max(72, node.clientHeight / 2);
    const load = edgeLoad ?? (delta < 0 && node.scrollTop <= margin ? loadOlder
      : delta > 0 && remaining <= margin ? loadNewer : undefined);
    if (!load || scroll.pinned) return;
    const token = { newer: load === loadNewer };
    if (pending.current?.newer === token.newer) return;
    pending.current = token;
    const release = () => {
      if (pending.current === token) pending.current = undefined;
    };
    void load(token, () => {
      const top = node.getBoundingClientRect().top;
      const visible = new Set<string>();
      for (const item of node.querySelectorAll<HTMLElement>(itemSelector)) {
        const rect = item.getBoundingClientRect();
        if (rect.bottom > top && rect.top < top + node.clientHeight) visible.add(item.dataset.conversationItemId!);
      }
      return visible;
    }).then(release, release);
  }, [chatKey, loadOlder, loadNewer, captureReadingPosition]);

  const reconcile = (scroll: ActiveScroll, pageCommitted = false, measured = false) => {
    // A native scroll can move the viewport before its scroll event runs. Read
    // the movement before a parent layout pass or ResizeObserver corrects it.
    if (!scroll.node.clientHeight || !scroll.node.clientWidth) {
      scroll.restoring = !scroll.pinned;
      return;
    }
    // Virtual list corrections during a jump belong to the selected turn,
    // not to the outgoing window's saved anchor or a new paging gesture.
    if (scroll.navigation && !scroll.navigation.aborted) return;
    // Virtuoso can scrollBy the full row growth during measurement, even
    // when that growth is below the reader. Restore the visible anchor
    // before the resulting scroll event can replace it.
    if (!pageCommitted && (!measured || scroll.pinned)) onScroll(scroll.node);
    const { node } = scroll;
    if (scroll.pinned) {
      moveScroll(scroll, node.scrollHeight);
      return;
    }
    if (scroll.awaitingRows) return;
    const saved = positions.current.get(scroll.key);
    if (!saved?.anchorId) {
      scroll.restoring = false;
      return;
    }
    // If the page commits before a native scroll event is delivered, apply
    // that movement to the last offset measured against the previous rows.
    const movement = pageCommitted ? readerMovement(scroll, node.scrollHeight - node.clientHeight - node.scrollTop, saved) : 0;
    let anchor = findItem(node, saved.anchorId);
    const turn = saved.content?.streamingTurn;
    if (!anchor && turn) {
      anchor = node.querySelector(`[data-vrcforge-turn-card="${CSS.escape(turn)}"]`)?.closest<HTMLElement>(itemSelector) ?? null;
    }
    const matched = Boolean(anchor);
    const shifted = pageCommitted && pending.current?.newer;
    if (scroll.restoring || shifted) {
      if ((shifted || !anchor) && scrollToMessage?.(saved.anchorId)) {
        scroll.restoring = true;
        if (scroll.frame) cancelAnimationFrame(scroll.frame);
        scroll.frame = requestAnimationFrame(() => {
          if (active.current !== scroll) return;
          scroll.restoring = false;
          scroll.top = node.scrollTop;
          resize.current?.();
        });
        return;
      }
      scroll.restoring = false;
    }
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
    const top = node.getBoundingClientRect().top;
    if (saved.content && matched) observer.current?.watch(anchor);
    const content = saved.content && matched ? contentDelta(anchor, saved.content, top) : undefined;
    const offset = same ? (saved.offset ?? 0) : Math.max(0, saved.offset ?? 0);
    const delta = content ?? anchor.getBoundingClientRect().top - top - offset;
    moveScroll(scroll, node.scrollTop + delta + (same ? movement : 0));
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
        height: node.scrollHeight, viewport: node.clientHeight, order: [], restoring: Boolean(saved?.anchorId) };
      active.current = scroll;
      moveScroll(scroll, scroll.pinned ? node.scrollHeight : saved?.top ?? 0);
      setPinned(scroll.pinned);
      observer.current = observeLayout(node, end?.parentElement ?? null, () => resize.current?.());
    }
    resize.current = () => {
      if (active.current !== scroll) return;
      reconcile(scroll, false, true);
      // A page shorter than the viewport produces no native scroll events.
      // Wait for the new rows to be measured instead of using the old range.
      const direction = scroll.fillDirection;
      scroll.fillDirection = undefined;
      if (direction && !scroll.pinned && node.clientHeight && node.scrollHeight <= node.clientHeight) {
        onScroll(node, direction);
      }
    };
    const committed = pending.current === pageCommit ? pending.current : undefined;
    reconcile(scroll, Boolean(committed));
    if (committed) {
      scroll.fillDirection = committed.newer ? "newer" : "older";
      pending.current = undefined;
    }
  });

  useLayoutEffect(() => () => {
    observer.current?.disconnect();
    active.current = undefined;
    pending.current = undefined;
    selectingLatest.current = undefined;
    resize.current = undefined;
  }, []);

  // Detach before expanding work or requesting another turn, even when
  // the destination hasn't mounted yet.
  const beginReading = useCallback((navigation?: AbortSignal, title?: HTMLElement) => {
    const scroll = active.current;
    if (!scroll || scroll.key !== chatKey) return;
    if (navigation) {
      if (scroll.frame) cancelAnimationFrame(scroll.frame);
      scroll.restoring = false;
      scroll.awaitingRows = false;
      scroll.navigation = navigation;
    }
    if (title) {
      const rect = title.getBoundingClientRect();
      const viewport = scroll.node.getBoundingClientRect();
      if (rect.bottom <= viewport.top || rect.top >= viewport.bottom) return;
    } else if (!scroll.pinned) return;
    scroll.pinned = false;
    captureReadingPosition(scroll, true, title);
    setPinned(false);
  }, [chatKey, captureReadingPosition]);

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
    if (scroll.frame) cancelAnimationFrame(scroll.frame);
    scroll.restoring = false;
    scroll.pinned = true;
    moveScroll(scroll, scroll.node.scrollHeight);
    captureReadingPosition(scroll);
    setPinned(true);
  }, [chatKey, loadNewer, loadLatest, captureReadingPosition]);

  const revealItem = useCallback((itemId: string, turnAnchor?: HTMLElement) => {
    const scroll = active.current;
    if (!scroll || scroll.key !== chatKey) return false;
    // Rail alignment is a deliberate jump, never a wheel movement that
    // should issue another page request or take focus from the keyboard.
    if (turnAnchor) {
      if (!scroll.node.contains(turnAnchor)) return false;
      if (scroll.frame) cancelAnimationFrame(scroll.frame);
      scroll.restoring = false;
      scroll.pinned = false;
      const offset = turnAnchor.getBoundingClientRect().top - scroll.node.getBoundingClientRect().top;
      moveScroll(scroll, scroll.node.scrollTop + offset);
      captureReadingPosition(scroll);
      setPinned(false);
      return true;
    }
    let attempts = 0;
    const focus = () => {
      if (active.current !== scroll) return;
      const target = findItem(scroll.node, itemId);
      if (!target) {
        if (++attempts <= 30) scroll.frame = requestAnimationFrame(focus);
        return;
      }
      target.scrollIntoView({ block: "center" });
      target.focus({ preventScroll: true });
      captureReadingPosition(scroll);
    };
    if (!findItem(scroll.node, itemId) && !scrollToMessage?.(itemId)) return false;
    if (scroll.frame) cancelAnimationFrame(scroll.frame);
    scroll.restoring = false;
    scroll.pinned = false;
    setPinned(false);
    focus();
    return true;
  }, [chatKey, captureReadingPosition, scrollToMessage]);

  return { pinned, onScroll, scrollToBottom, revealItem, beginReading };
}
