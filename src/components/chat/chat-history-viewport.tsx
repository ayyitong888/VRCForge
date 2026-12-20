import { useCallback, useEffect, useRef, useState, type ComponentProps, type ReactNode, type Ref, type RefObject } from "react";
import { ArrowDown } from "lucide-react";
import { useTranslation } from "react-i18next";
import { Button } from "../ui/button";
import { ChatPositionRail } from "./chat-position-rail";
import { ChatTranscriptViewport, type TranscriptViewportHandle, type TranscriptViewportRow } from "./chat-transcript-viewport";

type HistoryViewportProps = Pick<ComponentProps<typeof ChatPositionRail>, "markers" | "onLoadTurn" | "onPreviewTurn"> & {
  onBeginReading: (navigation?: AbortSignal, title?: HTMLElement) => void;
  scopeKey: string;
  header: ReactNode;
  footer: ReactNode;
  rows: TranscriptViewportRow[];
  deepLinkAnchor?: { chatId: string; messageId: string; sequence: number };
  onDeepLinkAnchorMissing?: () => void;
  onRevealConversationItem: (id: string, turnAnchor?: HTMLElement) => boolean;
  conversationEndRef: Ref<HTMLDivElement>;
  conversationViewportRef?: RefObject<TranscriptViewportHandle>;
  onConversationMouseUp?: () => void;
  onConversationScroll: (node: HTMLDivElement, edge?: "older" | "newer") => void;
  showScrollToBottom: boolean;
  onScrollToBottom: () => void;
};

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
  const missing = useRef(onDeepLinkAnchorMissing);
  missing.current = onDeepLinkAnchorMissing;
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
    onBeginReading(navigation.signal);
    const cancel = () => navigation.abort();
    historyScroller.addEventListener("wheel", cancel, { once: true, signal: navigation.signal });
    const requested = viewportRef.current?.scrollToMessage(anchor.messageId);
    const reveal = () => {
      if (navigation.signal.aborted) return;
      const target = historyScroller.querySelector<HTMLElement>(`[data-conversation-item-id="${CSS.escape(anchor.messageId)}"]`);
      const bounds = target?.getBoundingClientRect();
      const panel = historyScroller.getBoundingClientRect();
      if (requested && (!bounds || bounds.bottom <= panel.top || bounds.top >= panel.bottom) && ++attempts <= 30) {
        frame = requestAnimationFrame(reveal);
        return;
      }
      navigation.abort();
      if (!target) {
        missing.current?.();
        return;
      }
      onRevealConversationItem(anchor.messageId);
      highlighted = target;
      target.dataset.deepLinkHighlight = "true";
      timer = window.setTimeout(clear, 1800);
    };
    reveal();
    return () => {
      navigation.abort();
      cancelAnimationFrame(frame);
      window.clearTimeout(timer);
      clear();
    };
  }, [deepLinkAnchor?.chatId, deepLinkAnchor?.messageId, deepLinkAnchor?.sequence,
    scopeKey, onBeginReading, onRevealConversationItem, historyScroller, viewportRef]);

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
            const title = event.target instanceof Element && event.target.closest<HTMLElement>("button[data-activity-toggle]:enabled");
            if (title) onBeginReading(undefined, title);
          }}
          onMouseUp={event => {
            if (event.button === 0) onConversationMouseUp?.();
          }}
          onScroll={(event) => onConversationScroll(event.currentTarget)}
          onWheel={(event) => {
            if (event.defaultPrevented || event.ctrlKey || event.shiftKey) return;
            const node = event.currentTarget;
            if (event.deltaY < 0) {
              onBeginReading();
              if (node.scrollTop <= 0) onConversationScroll(node, "older");
            }
            if (event.deltaY > 0 && node.scrollHeight - node.clientHeight - node.scrollTop < 1) onConversationScroll(node, "newer");
          }}
        >
          <div className="mx-auto max-w-3xl space-y-6">
            {header}
            {historyScroller && <ChatTranscriptViewport key={scopeKey} ref={viewportRef} rows={rows} scroller={historyScroller} />}
            {footer}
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
            onClick={() => {
              viewportRef.current?.scrollToLatest();
              onScrollToBottom();
            }}
            data-chat-scroll-to-bottom
          >
            <ArrowDown className="h-4 w-4" />
          </Button>
        ) : null}
      </div>
    </>
  );
}
