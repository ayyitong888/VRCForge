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
  navigation?: AbortController;
  latest?: AbortController;
  dragTop?: number;
  downwardInput?: boolean;
  frame?: number;
  awaitingRows?: boolean;
  fillDirection?: "older" | "newer";
};
type PageLoad = (commitToken: object, visibleItems: () => Set<string>) => Promise<boolean>;

const itemSelector = "[data-conversation-item-id]";

function findItem(node: HTMLDivElement, id: string) {
  return node.querySelector<HTMLElement>(`[data-conversation-item-id="${CSS.escape(id)}"]`);
}

function stopPositioning(scroll?: ActiveScroll) {
  if (!scroll) return;
  scroll.navigation?.abort();
  scroll.navigation = undefined;
  scroll.latest?.abort();
  scroll.latest = undefined;
  scroll.dragTop = undefined;
  if (scroll.frame) cancelAnimationFrame(scroll.frame);
  scroll.frame = undefined;
  scroll.restoring = false;
  scroll.awaitingRows = false;
  scroll.fillDirection = undefined;
}

function moveScroll(scroll: ActiveScroll, top: number) {
  const { node } = scroll;
  const target = Math.max(0, Math.min(top, node.scrollHeight - node.clientHeight));
  if (Math.abs(target - node.scrollTop) > 0.5) node.scrollTop = target;
  // The browser may clamp the assignment and deliver its scroll event later.
  if (scroll.dragTop !== undefined) scroll.dragTop += node.scrollTop - scroll.top;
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

function observeLayout(
  scroll: ActiveScroll,
  list: HTMLElement | null,
  resize: () => void,
  onScrollBy: (requestedTop: number) => boolean,
) {
  const { node } = scroll;
  const hadOwnScrollBy = Object.prototype.hasOwnProperty.call(node, "scrollBy");
  const prevScrollBy = node.scrollBy;
  const nativeScrollBy = prevScrollBy.bind(node);
  node.scrollBy = ((arg1?: ScrollToOptions | number, arg2?: number) => {
    const requestedTop = typeof arg1 === "number" ? (arg2 ?? 0) : (arg1?.top ?? 0);
    const requestedLeft = typeof arg1 === "number" ? arg1 : (arg1?.left ?? 0);
    if (!requestedTop) {
      if (typeof arg1 === "number") nativeScrollBy(arg1, arg2 ?? 0);
      else nativeScrollBy(arg1);
      return;
    }
    if (requestedLeft) nativeScrollBy(requestedLeft, 0);
    if (onScrollBy(requestedTop)) {
      nativeScrollBy({ top: requestedTop, behavior: "auto" });
    }
  }) as typeof node.scrollBy;
  const sizes = new ResizeObserver(resize);
  sizes.observe(node);
  if (list) sizes.observe(list);
  // Virtuoso and local folds can commit after the parent's layout effect.
  // Measure that change before the next frame, even if the list still reports
  // its old height. When following, content can overflow the estimated list
  // before its box resizes. While reading, only watch the anchored row.
  let item: HTMLElement | undefined;
  const changes = new MutationObserver(records => {
    // Removing virtual rows can clamp scrollTop before the list fills again.
    // Account for that drop before the delayed scroll event looks like reader input.
    if (scroll.pinned && records.some(({ target, removedNodes }) =>
      removedNodes.length && target instanceof Element && !target.closest(itemSelector))
      && node.scrollTop < scroll.top) {
      moveScroll(scroll, node.scrollHeight);
      return;
    }
    const anchor = item;
    if (scroll.restoring || (anchor && !anchor.isConnected) || records.some(({ target }) =>
      anchor ? target.contains(anchor) || anchor.contains(target)
        : scroll.pinned && (target instanceof Element ? target : target.parentElement)?.closest(itemSelector))) resize();
  });
  changes.observe(node, { subtree: true, childList: true, characterData: true, attributeFilter: ["aria-expanded", "style"] });
  function watch(next?: HTMLElement) {
    if (item === next) return;
    if (item) sizes.unobserve(item);
    item = next;
    if (item) {
      sizes.observe(item);
      window.addEventListener("resize", resize);
    } else {
      window.removeEventListener("resize", resize);
    }
  }
  return {
    watch,
    disconnect() {
      watch();
      changes.disconnect();
      sizes.disconnect();
      if (hadOwnScrollBy) node.scrollBy = prevScrollBy;
      else delete (node as { scrollBy?: unknown }).scrollBy;
    },
  };
}

/** Follow a growing transcript only while its reader is at the bottom. */
export function useConversationScroll({ chatKey, endRef, loadOlder, loadNewer, loadLatest, rememberAnchor, pageCommit, scrollToMessage, onReaderInput, loadAround }: {
  chatKey: string;
  endRef: RefObject<HTMLDivElement>;
  loadOlder?: PageLoad;
  loadNewer?: PageLoad;
  loadLatest?: (commitToken: object, signal: AbortSignal) => Promise<boolean>;
  rememberAnchor?: (itemId?: string) => void;
  pageCommit?: object;
  scrollToMessage?: (itemId: string, align?: "start" | "center", offset?: number) => boolean;
  onReaderInput?: () => void;
  loadAround?: (itemId: string, signal: AbortSignal) => Promise<boolean>;
}) {
  const positions = useRef(new Map<string, ReadingPosition>());
  const active = useRef<ActiveScroll>();
  const observer = useRef<ReturnType<typeof observeLayout>>();
  const resize = useRef<() => void>();
  const scrollByHandler = useRef<(requestedTop: number) => boolean>();
  const pending = useRef<{ newer: boolean }>();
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
          if (active.current === scroll && scroll.awaitingRows) capture(scroll, false);
        });
      }
      return;
    }
    scroll.awaitingRows = false;
    scroll.order = entries.map(item => item.dataset.conversationItemId!);
    const content = anchor && captureContent(anchor, viewport, clicked);
    observer.current?.watch(anchor ?? undefined);
    const anchorId = anchor?.dataset.conversationItemId;
    const previousSaved = positions.current.get(scroll.key);
    if (!anchor && !scroll.pinned && previousSaved?.anchorId) {
      positions.current.set(scroll.key, { ...previousSaved, top: scroll.top, pinned: false });
      return;
    }
    positions.current.set(scroll.key, { top: scroll.top, pinned: scroll.pinned, anchorId, content,
      offset: anchor ? anchor.getBoundingClientRect().top - top : undefined });
    rememberAnchor?.(anchorId);
  }, [rememberAnchor, scrollToMessage]);

  const onScroll = useCallback((node: HTMLDivElement, edge?: "older" | "newer") => {
    const scroll = active.current;
    if (!scroll || scroll.key !== chatKey || scroll.node !== node) return;
    if (!node.clientHeight || !node.clientWidth) return;
    if (scroll.navigation && !scroll.navigation.signal.aborted) return;
    if (scroll.restoring && !edge) return;
    const remaining = Math.max(0, node.scrollHeight - node.clientHeight - node.scrollTop);
    const delta = readerMovement(scroll, remaining, positions.current.get(scroll.key));
    // Upward movement takes precedence over measurements in the same frame.
    if (scroll.pinned && !edge && delta >= 0 && (scroll.latest || scroll.height !== node.scrollHeight || scroll.viewport !== node.clientHeight)) {
      moveScroll(scroll, node.scrollHeight);
      return;
    }
    // Virtuoso compensates a prepend and subsequent size estimates with a
    // scrollBy equal to the range change. Keep the reader's original anchor
    // until ResizeObserver can measure it against the committed layout.
    const heightChange = node.scrollHeight - scroll.height;
    if (!edge && heightChange !== 0 && Math.abs(delta - heightChange) <= 1
      && (delta < 0 || (!scroll.pinned && !scroll.downwardInput && scroll.dragTop === undefined))) return;
    const edgeLoad = edge === "older" ? loadOlder : edge === "newer" ? loadNewer : undefined;
    // Events from our own corrections report the position already recorded.
    if (!edgeLoad && !delta) {
      scroll.top = node.scrollTop;
      return;
    }
    if (scroll.dragTop !== undefined) {
      // A native thumb can round back between mouse positions. Keep the
      // new reading offset but don't page until the thumb itself moves.
      const travel = (node.scrollTop - scroll.dragTop) * node.clientHeight / node.scrollHeight;
      if (!edge && Math.abs(travel) < 0.5 && node.scrollTop > 0 && remaining > 0) {
        captureReadingPosition(scroll);
        return;
      }
      scroll.dragTop = node.scrollTop;
    }
    if (scroll.latest) stopPositioning(scroll);
    scroll.fillDirection = undefined;
    // Near the bottom, only a deliberate downward gesture resumes following.
    // A small rebound after scrolling up must not recapture a live stream.
    scroll.pinned = !edgeLoad && delta > 0 && !loadNewer && (remaining < 1 || (scroll.downwardInput === true && remaining < 24));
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
    if (scroll.navigation && !scroll.navigation.signal.aborted) return;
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
    // After a loading screen the scroller mounts before its virtual rows.
    // Keep the saved target until the viewport can locate an offscreen row.
    if (scroll.restoring && !anchor && !node.querySelector(itemSelector)) return;
    if (scroll.restoring || shifted) {
      if (!anchor && scrollToMessage?.(saved.anchorId, "start", saved.offset)) {
        scroll.restoring = true;
        // A location from estimated row sizes can still miss. Reconcile on
        // the next mount or measurement, until the actual target is present.
        scroll.top = node.scrollTop;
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
    if (matched) observer.current?.watch(anchor);
    const content = saved.content && matched ? contentDelta(anchor, saved.content, top) : undefined;
    const offset = same ? (saved.offset ?? 0) : Math.max(0, saved.offset ?? 0);
    const delta = content ?? anchor.getBoundingClientRect().top - top - offset;
    // During native animated scrolling a measurement can precede the
    // scroll event. If the content coordinate is unchanged there is no
    // layout shift to compensate. Let the pending event capture the row.
    if (measured && same && scroll.height === node.scrollHeight && scroll.top !== node.scrollTop
        && Math.abs(delta + node.scrollTop - scroll.top) <= 0.5) return;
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
      stopPositioning(active.current);
      active.current = undefined;
      pending.current = undefined;
      return;
    }
    let scroll = active.current;
    if (scroll?.key !== chatKey || scroll.node !== node) {
      observer.current?.disconnect();
      pending.current = undefined;
      stopPositioning(active.current);
      const saved = positions.current.get(chatKey);
      scroll = { key: chatKey, node, pinned: saved?.pinned ?? true, top: node.scrollTop,
        height: node.scrollHeight, viewport: node.clientHeight, order: [], restoring: Boolean(saved?.anchorId) };
      active.current = scroll;
      moveScroll(scroll, scroll.pinned ? node.scrollHeight : saved?.top ?? 0);
      setPinned(scroll.pinned);
      const bound = scroll;
      observer.current = observeLayout(
        bound,
        end?.parentElement ?? null,
        () => resize.current?.(),
        (requestedTop) => scrollByHandler.current ? scrollByHandler.current(requestedTop) : true,
      );
    }
    const bound = scroll;
    scrollByHandler.current = (requestedTop) => {
      if (active.current !== bound) return true;
      if (bound.navigation && !bound.navigation.signal.aborted) return true;
      if (bound.pinned) {
        moveScroll(bound, node.scrollHeight);
        return false;
      }
      const savedPosition = positions.current.get(bound.key);
      const anchor = savedPosition?.anchorId ? findItem(node, savedPosition.anchorId) : null;
      if (anchor) {
        const movement = pending.current
          ? readerMovement(bound, node.scrollHeight - node.clientHeight - node.scrollTop, savedPosition)
          : 0;
        const viewportTop = node.getBoundingClientRect().top;
        const content = savedPosition?.content ? contentDelta(anchor, savedPosition.content, viewportTop) : undefined;
        const delta = content ?? anchor.getBoundingClientRect().top - viewportTop - (savedPosition?.offset ?? 0);
        if (Math.abs(delta + movement) > 0.5) {
          moveScroll(bound, node.scrollTop + delta + movement);
          if (movement) captureReadingPosition(bound);
        } else {
          bound.height = node.scrollHeight;
          bound.viewport = node.clientHeight;
        }
        return false;
      }
      // Only allow speculative Virtuoso scrollBy offsets during a page commit or restore.
      // Outside those transitions, unanchored upward-scrolling compensation can jump thousands of pixels.
      return Boolean((pending.current || bound.restoring) && requestedTop);
    };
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
    stopPositioning(active.current);
    active.current = undefined;
    pending.current = undefined;
    resize.current = undefined;
    scrollByHandler.current = undefined;
  }, []);

  // Detach before expanding work or requesting another turn, even when
  // the destination hasn't mounted yet.
  const beginReading = useCallback((navigation?: AbortController, title?: HTMLElement, input?: "down" | "drag" | "release") => {
    const scroll = active.current;
    if (!scroll || scroll.key !== chatKey) return;
    if (input === "release") {
      scroll.dragTop = undefined;
      return;
    }
    if (title) {
      const rect = title.getBoundingClientRect();
      const viewport = scroll.node.getBoundingClientRect();
      if (rect.bottom <= viewport.top || rect.top >= viewport.bottom) return;
    }
    onReaderInput?.();
    scroll.downwardInput = input === "down";
    const moving = scroll.latest || scroll.restoring || (scroll.navigation && !scroll.navigation.signal.aborted);
    if (!moving && !navigation && !title && input !== "drag" && (input === "down" || !scroll.pinned)) return;
    stopPositioning(scroll);
    if (input === "drag") scroll.dragTop = scroll.node.scrollTop;
    scroll.navigation = navigation;
    scroll.pinned = false;
    captureReadingPosition(scroll, true, title);
    setPinned(false);
  }, [chatKey, captureReadingPosition, onReaderInput]);

  const scrollToBottom = useCallback(() => {
    const scroll = active.current;
    if (!scroll || scroll.key !== chatKey) return;
    onReaderInput?.();
    stopPositioning(scroll);
    pending.current = undefined;
    if (loadNewer && loadLatest) {
      const request = new AbortController();
      scroll.latest = request;
      const finish = () => { if (scroll.latest === request) scroll.latest = undefined; };
      void loadLatest(request, request.signal).then(finish, finish);
    }
    scroll.pinned = true;
    moveScroll(scroll, scroll.node.scrollHeight);
    captureReadingPosition(scroll);
    setPinned(true);
  }, [chatKey, loadNewer, loadLatest, captureReadingPosition, onReaderInput]);

  const revealItem = useCallback((itemId: string, turnAnchor?: HTMLElement, nearest = false) => {
    const scroll = active.current;
    if (!scroll || scroll.key !== chatKey) return false;
    // Rail alignment is a deliberate jump, never a wheel movement that
    // should issue another page request or take focus from the keyboard.
    if (turnAnchor) {
      if (!scroll.node.contains(turnAnchor)) return false;
      if (nearest) {
        onReaderInput?.();
        stopPositioning(scroll);
      }
      scroll.pinned = false;
      const target = turnAnchor.getBoundingClientRect();
      const panel = scroll.node.getBoundingClientRect();
      const offset = nearest && target.top >= panel.top ? Math.max(0, target.bottom - panel.bottom) : target.top - panel.top;
      moveScroll(scroll, scroll.node.scrollTop + offset);
      captureReadingPosition(scroll);
      setPinned(false);
      return true;
    }
    onReaderInput?.();
    stopPositioning(scroll);
    const navigation = new AbortController();
    let attempts = 0;
    const focus = () => {
      if (active.current !== scroll || navigation.signal.aborted) return;
      const target = findItem(scroll.node, itemId);
      if (!target) {
        if (++attempts <= 30) {
          scrollToMessage?.(itemId);
          scroll.frame = requestAnimationFrame(focus);
        } else navigation.abort();
        return;
      }
      navigation.abort();
      const rect = target.getBoundingClientRect();
      moveScroll(scroll, scroll.node.scrollTop + rect.top - scroll.node.getBoundingClientRect().top
        + (rect.height - scroll.node.clientHeight) / 2);
      target.focus({ preventScroll: true });
      captureReadingPosition(scroll);
    };
    const mounted = findItem(scroll.node, itemId);
    const requested = !mounted && scrollToMessage?.(itemId);
    if (!mounted && !requested && !loadAround) return false;
    scroll.navigation = navigation;
    scroll.pinned = false;
    setPinned(false);
    if (mounted) focus();
    else if (requested) scroll.frame = requestAnimationFrame(focus);
    else void loadAround!(itemId, navigation.signal).then(loaded => {
      if (loaded) focus();
      else navigation.abort();
    });
    return true;
  }, [chatKey, captureReadingPosition, scrollToMessage, onReaderInput, loadAround]);

  return { pinned, onScroll, scrollToBottom, revealItem, beginReading };
}
