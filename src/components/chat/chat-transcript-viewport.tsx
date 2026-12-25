import { forwardRef, useImperativeHandle, useLayoutEffect, useRef, type ReactElement } from "react";
import { Virtuoso, type VirtuosoHandle } from "react-virtuoso";

export type TranscriptViewportRow = {
  key: string;
  messageIds: string[];
  element: ReactElement;
};

export type TranscriptViewportHandle = {
  scrollToMessage: (messageId: string, align?: "start" | "center", offset?: number) => boolean;
};

const FIRST_INDEX = 1_000_000;

export const ChatTranscriptViewport = forwardRef<TranscriptViewportHandle, {
  rows: TranscriptViewportRow[];
  scroller: HTMLDivElement;
}>(({ rows, scroller }, ref) => {
  const list = useRef<VirtuosoHandle>(null);
  const mountedCount = useRef(0);
  const committed = useRef<{ keys: string[]; messageIds: string[][]; first: number; generation: number }>();
  const previous = committed.current;
  const currentIndex = new Map(rows.map((row, index) => [row.key, index]));
  let previousIndex = previous?.keys.findIndex(key => currentIndex.has(key)) ?? -1;
  let matchedCurrentIndex = previousIndex >= 0 ? currentIndex.get(previous!.keys[previousIndex])! : -1;
  if (previous && previousIndex < 0 && rows.length) {
    // When a prepended page merges into an existing process round, its row key changes
    // even though the underlying messages are still mounted. Match by overlapping messageIds
    // so Virtuoso is not unnecessarily torn down and remounted.
    const indexByMessageId = new Map<string, number>();
    rows.forEach((row, index) => {
      for (const id of row.messageIds) {
        if (!indexByMessageId.has(id)) indexByMessageId.set(id, index);
      }
    });
    for (let i = 0; i < previous.messageIds.length; i += 1) {
      const hit = previous.messageIds[i].find(id => indexByMessageId.has(id));
      if (hit !== undefined) {
        previousIndex = i;
        matchedCurrentIndex = indexByMessageId.get(hit)!;
        break;
      }
    }
  }
  // Use Virtuoso's inverse scrolling only for prepends. Increasing firstItemIndex
  // on eviction leaves stale size estimates on subsequent downward passes.
  // useConversationScroll restores the shared message when reading forward.
  const anchorDelta = previous && previousIndex >= 0 ? matchedCurrentIndex - previousIndex : 0;
  const first = previous && previousIndex >= 0
    ? (anchorDelta > 0 ? previous.first - anchorDelta : previous.first)
    : FIRST_INDEX;
  // Preserve the shared rows while their indices change. The old pixel
  // range can miss them after either a prepend or a leading page eviction.
  const shifted = previous ? Math.max(previousIndex, previous.first - first) : 0;
  const overscan = shifted ? { top: shifted + mountedCount.current, bottom: 0 } : 0;
  const generation = (previous?.generation ?? 0) + (previous?.keys.length && rows.length && previousIndex < 0 ? 1 : 0);
  useLayoutEffect(() => {
    committed.current = { keys: rows.map(row => row.key), messageIds: rows.map(row => row.messageIds), first, generation };
  }, [rows, first, generation]);

  useImperativeHandle(ref, () => ({
    scrollToMessage(messageId, align = "center", offset = 0) {
      const index = rows.findIndex(row => row.messageIds.includes(messageId));
      if (index < 0 || !list.current) return false;
      // Ask Virtuoso for the offscreen row geometry without starting its
      // scrollToIndex retries. The caller owns alignment once the row mounts.
      list.current.scrollIntoView({ index, calculateViewLocation({ itemTop, itemBottom }) {
        // The old offset can exceed the estimated height of an unmeasured row.
        // Land inside the row first, then let the reading anchor correct it.
        const top = align === "start" ? Math.min(itemTop - offset, itemBottom - 1)
          : (itemTop + itemBottom - scroller.clientHeight) / 2;
        list.current?.scrollTo({ top });
        return null;
      } });
      return true;
    },
  }), [rows, scroller]);

  // Measure before scrolling past the estimated range. A frame with no
  // mounted rows would clamp the scroller to zero on a chat change.
  return <Virtuoso key={generation} ref={list} customScrollParent={scroller} data={rows} firstItemIndex={first}
    skipAnimationFrameInResizeObserver minOverscanItemCount={overscan} itemsRendered={items => { mountedCount.current = items.length; }}
    computeItemKey={(_index, row) => row.key} defaultItemHeight={120} increaseViewportBy={400}
    itemContent={(_index, row) => <div className="flow-root pb-6">{row.element}</div>} />;
});
