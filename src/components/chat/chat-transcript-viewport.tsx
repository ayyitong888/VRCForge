import { forwardRef, useImperativeHandle, useLayoutEffect, useRef, type ReactElement } from "react";
import { Virtuoso, type VirtuosoHandle } from "react-virtuoso";

export type TranscriptViewportRow = {
  key: string;
  messageIds: string[];
  element: ReactElement;
};

export type TranscriptViewportHandle = {
  scrollToLatest: () => void;
  scrollToMessage: (messageId: string, align?: "start" | "center") => boolean;
};

const FIRST_INDEX = 1_000_000;

export const ChatTranscriptViewport = forwardRef<TranscriptViewportHandle, {
  rows: TranscriptViewportRow[];
  scroller: HTMLDivElement;
}>(({ rows, scroller }, ref) => {
  const list = useRef<VirtuosoHandle>(null);
  const mountedCount = useRef(0);
  const committed = useRef<{ keys: string[]; first: number; generation: number }>();
  const previous = committed.current;
  const currentIndex = new Map(rows.map((row, index) => [row.key, index]));
  const previousIndex = previous?.keys.findIndex(key => currentIndex.has(key)) ?? -1;
  // Use Virtuoso's inverse scrolling only for prepends. Increasing firstItemIndex
  // on eviction leaves stale size estimates on subsequent downward passes.
  // useConversationScroll restores the shared message when reading forward.
  const first = previous && previousIndex >= 0
    ? previous.first - currentIndex.get(previous.keys[previousIndex])!
    : FIRST_INDEX;
  // After a prepend, the measured height may exceed the estimate by more
  // than the pixel overscan. Keep the preceding rows mounted while Virtuoso
  // measures them. The trailing edge still uses the normal pixel budget.
  const inserted = previous ? Math.max(0, previous.first - first) : 0;
  const overscan = inserted ? { top: inserted + mountedCount.current, bottom: 0 } : 0;
  const generation = (previous?.generation ?? 0) + (previous?.keys.length && rows.length && previousIndex < 0 ? 1 : 0);
  useLayoutEffect(() => { committed.current = { keys: rows.map(row => row.key), first, generation }; }, [rows, first, generation]);

  useImperativeHandle(ref, () => ({
    scrollToLatest() {
      // Replace any pending index retry, including one queued before a resize.
      if (rows.length) list.current?.scrollToIndex({ index: "LAST", align: "end", offset: scroller.clientHeight });
    },
    scrollToMessage(messageId, align = "center") {
      const index = rows.findIndex(row => row.messageIds.includes(messageId));
      if (index < 0 || !list.current) return false;
      list.current.scrollToIndex({ index, align });
      return true;
    },
  }), [rows, scroller]);

  return <Virtuoso key={generation} ref={list} customScrollParent={scroller} data={rows} firstItemIndex={first}
    minOverscanItemCount={overscan} itemsRendered={items => { mountedCount.current = items.length; }}
    computeItemKey={(_index, row) => row.key} defaultItemHeight={120} increaseViewportBy={400}
    itemContent={(_index, row) => <div className="flow-root pb-6">{row.element}</div>} />;
});
