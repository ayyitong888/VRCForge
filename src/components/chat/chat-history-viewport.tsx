import { useCallback, useEffect, useRef, useState, type ComponentProps, type ReactNode, type Ref, type RefObject } from "react";
import { ArrowDown } from "lucide-react";
import { useTranslation } from "react-i18next";
import { Button } from "../ui/button";
import { HistoryFragmentContext } from "./chat-markdown";
import { ChatPositionRail } from "./chat-position-rail";
import { ChatTranscriptViewport, type TranscriptViewportHandle, type TranscriptViewportRow } from "./chat-transcript-viewport";

type HistoryViewportProps = Pick<ComponentProps<typeof ChatPositionRail>, "markers" | "onLoadTurn" | "onPreviewTurn"> & {
  onBeginReading: (navigation?: AbortController, title?: HTMLElement, input?: "down" | "drag" | "release") => void;
  scopeKey: string;
  header: ReactNode;
  footer: ReactNode;
  rows: TranscriptViewportRow[];
  deepLinkAnchor?: { chatId: string; messageId: string; sequence: number };
  onDeepLinkAnchorMissing?: () => void;
  onRevealConversationItem: (id: string, turnAnchor?: HTMLElement, nearest?: boolean) => boolean;
  conversationEndRef: Ref<HTMLDivElement>;
  conversationViewportRef?: RefObject<TranscriptViewportHandle>;
  onConversationMouseUp?: () => void;
  onConversationScroll: (node: HTMLDivElement, edge?: "older" | "newer") => void;
  showScrollToBottom: boolean;
  onScrollToBottom: () => void;
};

function belongsToHistory(node: HTMLElement, target: EventTarget | null, deltaY = 0) {
  if (!(target instanceof Node) || !node.contains(target)) return false;
  for (let pane = target instanceof Element ? target : target.parentElement; pane && pane !== node; pane = pane.parentElement) {
    if (pane.scrollHeight > pane.clientHeight && /^(auto|scroll)$/.test(getComputedStyle(pane).overflowY)) {
      if (deltaY < 0 && pane.scrollTop <= 0) continue;
      if (deltaY > 0 && pane.scrollHeight - pane.clientHeight - pane.scrollTop < 1) continue;
      return false;
    }
  }
  return true;
}

export function ChatHistoryViewport({
  scopeKey, header, footer, rows, markers, onLoadTurn, onPreviewTurn,
  deepLinkAnchor, onDeepLinkAnchorMissing, onBeginReading, onRevealConversationItem,
  conversationEndRef, conversationViewportRef, onConversationMouseUp,
  onConversationScroll, showScrollToBottom, onScrollToBottom,
}: HistoryViewportProps) {
  const { t } = useTranslation();
  const historyScrollRef = useRef<HTMLDivElement | null>(null);
  const [historyScroller, setHistoryScroller] = useState<HTMLDivElement | null>(null);
  const setHistoryScrollNode = useCallback((node: HTMLDivElement | null) => {
    historyScrollRef.current = node;
    setHistoryScroller(node);
  }, []);
  const localViewportRef = useRef<TranscriptViewportHandle>(null);
  const viewportRef = conversationViewportRef ?? localViewportRef;
  const actions = useRef({ onBeginReading, onRevealConversationItem, onDeepLinkAnchorMissing });
  actions.current = { onBeginReading, onRevealConversationItem, onDeepLinkAnchorMissing };
  const revealFragment = useCallback((target: HTMLElement) => {
    const item = target.closest<HTMLElement>("[data-conversation-item-id]");
    actions.current.onRevealConversationItem(item?.dataset.conversationItemId ?? "", target, true);
  }, []);
  useEffect(() => {
    if (!historyScroller) return;
    const selectionChanged = () => {
      const selection = document.getSelection();
      if (selection && !selection.isCollapsed && selection.anchorNode && historyScroller.contains(selection.anchorNode)) {
        actions.current.onBeginReading();
      }
    };
    document.addEventListener("selectionchange", selectionChanged);
    return () => document.removeEventListener("selectionchange", selectionChanged);
  }, [historyScroller]);
  useEffect(() => {
    const anchor = deepLinkAnchor;
    if (!anchor || anchor.chatId !== scopeKey || !historyScroller) return;
    let frame = 0;
    let timer = 0;
    let attempts = 0;
    let highlighted: HTMLElement | null = null;
    const clear = () => {
      if (highlighted) delete highlighted.dataset.deepLinkHighlight;
    };
    // Do not restore the old reading anchor while Virtuoso is measuring
    // the destination. Only focus a row once the jump has reached it.
    const navigation = new AbortController();
    actions.current.onBeginReading(navigation);
    navigation.signal.addEventListener("abort", () => cancelAnimationFrame(frame), { once: true });
    const selector = `[data-conversation-item-id="${CSS.escape(anchor.messageId)}"]`;

    const reveal = () => {
      if (navigation.signal.aborted) return;
      const target = historyScroller.querySelector<HTMLElement>(selector);
      const bounds = target?.getBoundingClientRect();
      const panel = historyScroller.getBoundingClientRect();
      if ((!bounds || bounds.bottom <= panel.top || bounds.top >= panel.bottom) && ++attempts <= 30
          && viewportRef.current?.scrollToMessage(anchor.messageId)) {
        frame = requestAnimationFrame(reveal);
        return;
      }
      navigation.abort();
      if (!target) {
        actions.current.onDeepLinkAnchorMissing?.();
        return;
      }
      actions.current.onRevealConversationItem(anchor.messageId);
      highlighted = target;
      target.dataset.deepLinkHighlight = "true";
      timer = window.setTimeout(clear, 1800);
    };
    reveal();
    return () => {
      navigation.abort();
      window.clearTimeout(timer);
      clear();
    };
  }, [deepLinkAnchor?.chatId, deepLinkAnchor?.messageId, deepLinkAnchor?.sequence,
    scopeKey, historyScroller, viewportRef]);

  return (
    <>
      <div className="relative min-h-0 flex-1">
        <ChatPositionRail
          markers={markers} onBeginReading={onBeginReading} onLoadTurn={onLoadTurn} onPreviewTurn={onPreviewTurn}
          scrollContainerRef={historyScrollRef}
          onAlignTurn={onRevealConversationItem}
          onRevealTurn={id => Boolean(viewportRef.current?.scrollToMessage(id, "start"))}
          scopeKey={scopeKey}
        />
        <div
          ref={setHistoryScrollNode}
          className="app-scrollbar h-full overflow-auto pl-8 pr-4 py-5 md:pr-6 md:py-6 [&_[data-deep-link-highlight]]:rounded-md [&_[data-deep-link-highlight]]:ring-2 [&_[data-deep-link-highlight]]:ring-accent [&_[data-deep-link-highlight]]:ring-offset-2 [&_[data-deep-link-highlight]]:ring-offset-background"
          data-chat-history-scroll
          style={{ overflowAnchor: "none" }}
          tabIndex={0}
          onClickCapture={event => {
            const title = event.target instanceof Element
              && event.target.closest<HTMLElement>("button[data-activity-toggle]:enabled, button[aria-expanded]:enabled, summary");
            if (title && event.currentTarget.contains(title)) onBeginReading(undefined, title);
          }}
          onPointerDown={event => {
            const node = event.currentTarget;
            if (event.target === node && event.clientX >= node.getBoundingClientRect().left + node.clientLeft + node.clientWidth) {
              onBeginReading(undefined, undefined, "drag");
            }
          }}
          onPointerUp={() => onBeginReading(undefined, undefined, "release")}
          onPointerCancel={() => onBeginReading(undefined, undefined, "release")}
          onTouchStart={event => {
            if (belongsToHistory(event.currentTarget, event.target)) onBeginReading();
          }}
          onKeyDown={event => {
            if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey ||
                !belongsToHistory(event.currentTarget, event.target)) return;
            if (event.target instanceof HTMLElement && (event.target.isContentEditable || event.target.closest("input,textarea,select") ||
                (event.key === " " && event.target.closest("button,summary,[role=button]")))) return;
            if (["ArrowUp", "PageUp", "Home"].includes(event.key) || (event.key === " " && event.shiftKey)) onBeginReading();
            else if (["ArrowDown", "PageDown", "End", " "].includes(event.key)) onBeginReading(undefined, undefined, "down");
          }}
          onMouseUp={event => {
            if (event.button === 0) onConversationMouseUp?.();
          }}
          onScroll={(event) => onConversationScroll(event.currentTarget)}
          onWheel={(event) => {
            if (event.defaultPrevented || event.ctrlKey || event.shiftKey) return;
            const node = event.currentTarget;
            if (!belongsToHistory(node, event.target, event.deltaY)) return;
            if (event.deltaY > 0) onBeginReading(undefined, undefined, "down");
            if (event.deltaY < 0) {
              onBeginReading();
              if (node.scrollTop <= 0) onConversationScroll(node, "older");
            }
            if (event.deltaY > 0 && node.scrollHeight - node.clientHeight - node.scrollTop < 1) onConversationScroll(node, "newer");
          }}
        >
          <div className="mx-auto max-w-3xl space-y-6">
            <HistoryFragmentContext.Provider value={revealFragment}>
              {header}
              {historyScroller && <ChatTranscriptViewport key={scopeKey} ref={viewportRef} rows={rows} scroller={historyScroller} />}
              {footer}
            </HistoryFragmentContext.Provider>
            <div ref={conversationEndRef} />
          </div>
        </div>
      </div>

      <div className="flex h-9 shrink-0 items-end justify-end px-5 md:px-7">
        {showScrollToBottom ? (
          <Button
            type="button"
            variant="outline"
            size="icon-sm" className="rounded-full bg-workspace text-muted-foreground"
            aria-label={t("chat.scrollToBottom")}
            data-app-tooltip={t("chat.scrollToBottom")}
            onClick={onScrollToBottom}
            data-chat-scroll-to-bottom
          >
            <ArrowDown className="h-4 w-4" />
          </Button>
        ) : null}
      </div>
    </>
  );
}
