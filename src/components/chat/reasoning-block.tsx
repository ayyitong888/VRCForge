import { createContext, useContext, useLayoutEffect, useRef, useState } from "react";
import { ChevronDown, ChevronRight } from "lucide-react";
import { useTranslation } from "react-i18next";
import { visibleParts, type ReasoningPart } from "../../lib/chat-streaming";
import type { ConversationItem } from "../../lib/chat-types";
import { useRuntimeTurnValue } from "../../lib/live-chat-turn";

export type ReasoningView = { open: boolean; top?: number };
export const ReasoningExpansion = createContext<Map<string, ReasoningView> | undefined>(undefined);

export function ReasoningBlock({ itemId, summary, regime, done, durationMs }: ReasoningPart) {
  const { t } = useTranslation();
  const saved = useContext(ReasoningExpansion);
  const [manual, setManual] = useState(() => saved?.get(itemId)?.open);
  const viewport = useRef<HTMLDivElement>(null);
  const following = useRef(true);
  const open = manual ?? !done;
  function choose(value: boolean) {
    saved?.set(itemId, { open: value });
    setManual(value);
  }
  // The durable timeline mounts a new pane for the same live item.
  useLayoutEffect(() => {
    const top = saved?.get(itemId)?.top;
    const el = viewport.current;
    if (el && top !== undefined) {
      el.scrollTop = top;
      following.current = el.scrollTop + el.clientHeight >= el.scrollHeight - 3;
    }
  }, [itemId, open, saved]);
  useLayoutEffect(() => {
    const el = viewport.current;
    if (el && !done && following.current) el.scrollTop = el.scrollHeight;
  }, [summary, open, done]);
  if (!summary.trim()) return null;
  const Icon = open ? ChevronDown : ChevronRight;
  const title = done && durationMs != null ? t("agent.timeline.thoughtFor", { seconds: Math.round(durationMs / 1000) })
    : t("agent.timeline.reasoning");
  return <div data-chat-reading-id={itemId} data-reasoning={regime} className="min-w-0 px-1 text-chat-detail text-muted-foreground">
    <button type="button" data-activity-toggle aria-expanded={open} className="flex max-w-full items-center gap-1 py-1"
      onClick={() => choose(!open)}><span className="truncate">{title}</span><Icon className="size-3.5 shrink-0" /></button>
    {open && <div ref={viewport} data-agent-process-content
      className="max-h-40 overflow-y-auto overscroll-contain whitespace-pre-wrap break-words"
      onScroll={event => {
        const el = event.currentTarget;
        following.current = el.scrollTop + el.clientHeight >= el.scrollHeight - 3;
        if (!following.current || manual === true) {
          saved?.set(itemId, { open: true, top: el.scrollTop });
          if (manual !== true) setManual(true);
        }
      }}>{summary}</div>}
  </div>;
}

export function LiveReasoningBlock({ item }: { item: Extract<ConversationItem, { type: "streaming" }> }) {
  const parts = useRuntimeTurnValue(item, visibleParts);
  return <>{parts?.map(part => part.regime === "raw" && <ReasoningBlock key={part.itemId} {...part} />)}</>;
}
