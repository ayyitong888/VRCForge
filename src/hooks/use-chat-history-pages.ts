import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { fetchChatRecord } from "../lib/api";
import { ApiError } from "../lib/api/http";
import { normalizeGoalTriggerItems } from "../lib/chat-relay-presentation";
import { agentReplyPreviewText, latestConversationItemId, isRetryableConversationItem } from "../lib/conversation-utils";
import { responseWithItemTimeline } from "../lib/chat-timeline-presentation";
import { isStoredChat, normalizeAgentItemTimeline } from "../lib/chat-thread";
import type { ChatThread, ConversationItem } from "../lib/chat-types";
import { referencedAttachmentPayloadVault } from "../lib/attachment-payloads";

const PAGE_SIZE = 12;
const MAX_WINDOW_ITEMS = PAGE_SIZE * 3;
export const CHAT_TAIL_TTL_MS = 60_000;

type NavigationTurn = { id: string; preview: string };
type Page = { navigationTurns?: NavigationTurn[]; chat: ChatThread; before: string | null; after: string | null; lastActionable?: { editableUser?: string; retry?: string } };
type Window = { key: string; pages: Page[]; navigationTurns?: NavigationTurn[]; pageCommit?: object };
type WarmTail = { page?: Page; updatedAt?: string; timer?: number; request?: AbortController };
type PageScope = { key: string; enabled: boolean };
type LocalRange = { key: string; first: string; last?: string; reveal?: string; pageCommit?: object };
type PendingPageCommit = { scope: PageScope; local: boolean; token: object; resolve: (committed: boolean) => void };

type VisibleItems = () => Set<string>;

export function isHiddenHistoryItem(item: ConversationItem): boolean {
  return item.type === "subagent"
    || (item.type === "timeline_event" && item.event.kind === "subagent")
    || (item.type === "compact" && Boolean(item.timelineEventId));
}

function visibleItemCount(items: readonly ConversationItem[]): number {
  let count = 0;
  for (const item of items) {
    if (!isHiddenHistoryItem(item)) count += 1;
  }
  return count;
}

function sliceTrailingVisible(items: ConversationItem[], limit: number): ConversationItem[] {
  let visible = 0;
  for (let i = items.length - 1; i >= 0; i -= 1) {
    if (!isHiddenHistoryItem(items[i])) {
      visible += 1;
      if (visible > limit) return items.slice(i + 1);
    }
  }
  return items;
}

function trimWindowPages(pages: Page[], newer: boolean, visibleItems?: VisibleItems) {
  // Keep cursors intact even when the byte budget splits a page after one item.
  let count = pages.reduce((sum, page) => sum + visibleItemCount(page.chat.items), 0);
  if (count <= MAX_WINDOW_ITEMS) return pages;
  const visible = visibleItems?.();
  while (pages.length > 1 && count > MAX_WINDOW_ITEMS) {
    const far = newer ? pages[0] : pages[pages.length - 1];
    // Preserve any visible row without deadlocking paging when legacy out-of-order
    // timestamps or tall items span the window.
    if (far.chat.items.some(item => visible?.has(item.id))) break;
    if (newer) pages.shift();
    else pages.pop();
    count -= visibleItemCount(far.chat.items);
  }
  return pages;
}

async function readPage(endpoint: string, chatId: string, project: string, before: string | undefined, signal: AbortSignal): Promise<Page> {
  const result = await fetchChatRecord(endpoint, chatId, project, { before, full: false, signal });
  const chat = result.chats[0];
  if (!isStoredChat(chat) || chat.id !== chatId) throw new Error("Chat history is unavailable.");
  return { chat: { ...chat, items: chat.items.map(normalizeAgentItemTimeline) },
    navigationTurns: result.navigationTurns, before: result.nextBefore, after: result.nextAfter ?? null, lastActionable: result.lastActionable };
}

function displaySlice(chat: ChatThread, items: ChatThread["items"]): ChatThread {
  // A slice owns only attachments displayed by these rows.
  return { ...chat, items, attachmentPayloads: referencedAttachmentPayloadVault(items, chat.attachmentPayloads ?? {}),
    compactedAttachmentRefs: undefined };
}

export function useChatHistoryPages(
  endpoint: string,
  chatId: string,
  sourceProjectPath: string | undefined,
  owner: ChatThread | null,
  updatedAt: string | undefined,
  enabled: boolean,
  sourceConfirmed: boolean,
  reportError: (cause: unknown) => void,
  revealItemId?: string,
  partialOwnerOrder?: readonly string[],
) {
  const key = JSON.stringify([endpoint, chatId, sourceProjectPath]);
  const pageScope = useRef<PageScope>({ key, enabled });
  if (pageScope.current.key !== key || pageScope.current.enabled !== enabled) pageScope.current = { key, enabled };
  const scope = pageScope.current;
  const pendingCommit = useRef<PendingPageCommit>();

  function settleCommit(pending: PendingPageCommit | undefined, committed: boolean) {
    if (!pending || pendingCommit.current !== pending) return;
    pendingCommit.current = undefined;
    pending.resolve(committed);
  }

  // React keeps the previous hook state on its alternate Fiber. The display
  // owns one mutable slot; renders subscribe to its revision, never its pages.
  const windowSlot = useRef<Window | null>(null);
  const [, setWindowRevision] = useState(0);
  function setWindow(change: Window | null | ((previous: Window | null) => Window | null)) {
    const next = typeof change === "function" ? change(windowSlot.current) : change;
    if (next === windowSlot.current) return false;
    const pending = pendingCommit.current;
    if (pending && !pending.local && pending.token !== next?.pageCommit) settleCommit(pending, false);
    windowSlot.current = next;
    setWindowRevision(value => value + 1);
    return true;
  }
  const windowState = windowSlot.current;
  const [failedKey, setFailedKey] = useState("");
  const [speculativeFailureKey, setSpeculativeFailureKey] = useState("");
  const page = windowState?.key === key ? windowState : null;
  const pages = page?.pages;
  const local = owner !== null && !partialOwnerOrder;
  const current = useRef({ page, updatedAt, sourceConfirmed, reportError });
  current.current = { page, updatedAt, sourceConfirmed, reportError };
  const tails = useMemo(() => new Map<string, WarmTail>(), [endpoint]);
  const anchors = useMemo(() => new Map<string, string>(), [endpoint]);
  const request = useRef<{ scope: PageScope; controller: AbortController; newer?: boolean }>();
  const retryConfirmed = sourceConfirmed && speculativeFailureKey === key;
  const revision = useRef({ key, updatedAt, sourceConfirmed });
  const frozenTail = useRef<{key: string; lastId: string}>();
  const selectedAnchor = useRef<string>();
  const [resolvedAnchor, setResolvedAnchor] = useState("");

  function cancelRead(owner?: PageScope) {
    const active = request.current;
    if (!active || (owner && active.scope !== owner)) return;
    request.current = undefined;
    active.controller.abort();
  }

  function ownsRead(controller: AbortController) {
    return !controller.signal.aborted && pageScope.current === scope && request.current?.controller === controller;
  }

  function startRead(newer?: boolean) {
    cancelRead();
    const controller = new AbortController();
    request.current = { scope, controller, newer };
    return controller;
  }

  function publishPage(token: object | undefined, publish: () => boolean) {
    if (!token) return publish();
    settleCommit(pendingCommit.current, false);
    return new Promise<boolean>(resolve => {
      const pending = { scope, local, token, resolve };
      pendingCommit.current = pending;
      if (!publish()) settleCommit(pending, false);
    });
  }

  useEffect(() => () => {
    for (const tail of tails.values()) {
      window.clearTimeout(tail.timer);
      tail.request?.abort();
    }
    tails.clear();
    anchors.clear();
  }, [tails, anchors]);

  // Only the tail survives leaving the display. Traffic and acknowledgments
  // do not participate in this clock.
  useEffect(() => {
    if (!enabled) return;
    const warm = tails.get(key);
    if (warm) {
      window.clearTimeout(warm.timer);
      warm.request?.abort();
      delete warm.request;
    }
    return () => {
      cancelRead(scope);
      const tail = tails.get(key);
      if (!tail) return;
      tail.timer = window.setTimeout(() => {
        if (tails.get(key) !== tail) return;
        tail.request?.abort();
        tails.delete(key);
      }, CHAT_TAIL_TTL_MS);
      if (!tail.page && sourceProjectPath !== undefined) {
        // A direct link can open in the middle without ever reading the tail.
        const pending = new AbortController();
        tail.request = pending;
        void readPage(endpoint, chatId, sourceProjectPath, undefined, pending.signal).then(loaded => {
          if (!pending.signal.aborted && tails.get(key) === tail) tail.page = loaded;
        }).catch(() => { /* Cold reopen retries a tail which could not be warmed. */ });
      }
    };
  }, [key, enabled, tails]);

  async function read(cursor: string | undefined, controller: AbortController): Promise<Page | undefined> {
    if (sourceProjectPath === undefined) return;
    const loaded = await readPage(endpoint, chatId, sourceProjectPath, cursor, controller.signal);
    if (!ownsRead(controller)) return;
    if (!loaded.after && !cursor) tails.set(key, { page: loaded, updatedAt: current.current.updatedAt });
    else if (!tails.has(key)) tails.set(key, { updatedAt: current.current.updatedAt });
    return loaded;
  }

  async function replace(cursor?: string, pageCommit?: object, signal?: AbortSignal) {
    if (!enabled || pageScope.current !== scope) return false;
    const controller = startRead();
    const abort = () => {
      if (request.current?.controller === controller) cancelRead(scope);
    };
    signal?.addEventListener("abort", abort);
    try {
      const first = await read(cursor, controller);
      if (!first || !ownsRead(controller)) return false;
      setFailedKey("");
      return publishPage(pageCommit, () => setWindow({ key, pages: [first], navigationTurns: first.navigationTurns, pageCommit }));
    } catch (cause) {
      if (!ownsRead(controller)) return false;
      if (cursor && cause instanceof ApiError && cause.status === 409) {
        // An edited or removed reading anchor no longer exists in this revision.
        anchors.delete(key);
        return replace(undefined, pageCommit, signal);
      }
      if (!current.current.sourceConfirmed) setSpeculativeFailureKey(key);
      else {
        setFailedKey(key);
        current.current.reportError(cause);
      }
      return false;
    } finally {
      signal?.removeEventListener("abort", abort);
      if (request.current?.controller === controller) request.current = undefined;
    }
  }

  useEffect(() => {
    setWindow(previous => previous?.key === key ? previous : null);
    if (!enabled || !chatId || sourceProjectPath === undefined || local) {
      setWindow(prev => prev?.key === key && enabled && local ? prev : null);
      return;
    }
    const changed = revision.current.key === key && revision.current.sourceConfirmed && revision.current.updatedAt !== updatedAt;
    revision.current = { key, updatedAt, sourceConfirmed };
    const cleared = selectedAnchor.current && !revealItemId;
    const anchor = revealItemId !== selectedAnchor.current || !current.current.page
      ? revealItemId ?? anchors.get(key) : anchors.get(key);
    selectedAnchor.current = revealItemId;
    if (cleared && current.current.page && !changed) return;
    const warm = tails.get(key);
    if (anchor && !changed && current.current.page?.pages.some(p => p.chat.items.some(item => item.id === anchor))) return;
    if (warm?.page && (!anchor || warm.page.chat.items.some(item => item.id === anchor))
      && !changed && (!sourceConfirmed || !warm.updatedAt || warm.updatedAt === updatedAt)) {
      setWindow({ key, pages: [warm.page], navigationTurns: warm.page.navigationTurns });
      return;
    }
    const selection = new AbortController();
    void replace(anchor ? JSON.stringify([chatId, anchor, "around"]) : undefined, undefined, selection.signal).then(() => {
      if (!selection.signal.aborted && pageScope.current === scope && anchor === selectedAnchor.current) {
        setResolvedAnchor(JSON.stringify([key, anchor]));
      }
    });
    return () => selection.abort();
  }, [key, enabled, local, retryConfirmed, revealItemId, updatedAt]);

  const [localRange, setLocalRange] = useState<LocalRange>();
  const pageCommit = local
    ? (localRange?.key === key && (!revealItemId || localRange.reveal === revealItemId) ? localRange.pageCommit : undefined)
    : (enabled ? page?.pageCommit : undefined);
  function updateLocalRange(next: LocalRange | undefined) {
    const pending = pendingCommit.current;
    if (pending?.local && pending.token !== next?.pageCommit) settleCommit(pending, false);
    setLocalRange(next);
    return true;
  }

  // A request can finish without changing visible items. The rendered window
  // token acknowledges the actual React commit regardless of DOM node reuse.
  useLayoutEffect(() => {
    const pending = pendingCommit.current;
    if (!pending) return;
    if (pending.scope !== scope || local !== pending.local ||
        (local && localRange?.pageCommit === pending.token && pageCommit !== pending.token)) settleCommit(pending, false);
    else if (pageCommit === pending.token) settleCommit(pending, true);
  });
  useLayoutEffect(() => () => settleCommit(pendingCommit.current, false), []);
  const localBounds = useMemo(() => {
    if (!owner || !local) return { start: 0, end: 0 };
    const range = localRange?.key === key ? localRange : undefined;
    const target = revealItemId && range?.reveal !== revealItemId
      ? owner.items.findIndex(item => item.id === revealItemId) : -1;
    const lastId = range?.last ?? (frozenTail.current?.key === key ? frozenTail.current.lastId : undefined);
    const last = lastId ? owner.items.findIndex(item => item.id === lastId) : -1;
    const end = target >= 0 ? Math.min(owner.items.length, target + PAGE_SIZE)
      : last >= 0 ? last + 1 : owner.items.length;
    const first = target >= 0 ? Math.max(0,target - PAGE_SIZE) : range
      ? owner.items.findIndex(item => item.id === range.first) : -1;
    return { start: Math.max(0, end - MAX_WINDOW_ITEMS, first < 0 ? end - PAGE_SIZE : first), end };
  }, [owner, local, localRange, key, revealItemId]);

  const chat = useMemo(() => {
    if (local && owner) return displaySlice(owner, owner.items.slice(localBounds.start, localBounds.end));
    if (!enabled) return null;
    if (!pages?.length) return owner ? displaySlice(owner, owner.items.slice(-PAGE_SIZE)) : null;
    const loaded = pages.flatMap(p => p.chat.items);
    const lastPage = pages[pages.length - 1];
    let items = loaded;
    if (owner && partialOwnerOrder) {
      const byId = new Map([...loaded, ...owner.items].map(item => [item.id, item]));
      const start = partialOwnerOrder.indexOf(loaded[0]?.id);
      const lastId = lastPage.after ? loaded.at(-1)?.id : frozenTail.current?.key === key ? frozenTail.current.lastId : undefined;
      const end = lastId ? partialOwnerOrder.indexOf(lastId) + 1 : partialOwnerOrder.length;
      // Restrict edits and additions to this span of the authoritative ID order.
      // A stale catalog order may precede a freshly fetched page.
      if (start >= 0 && end > start) {
        const span = partialOwnerOrder.slice(start, end).flatMap(id => byId.get(id) ?? []);
        items = sliceTrailingVisible(span, MAX_WINDOW_ITEMS);
      } else {
        const order = new Set(partialOwnerOrder);
        items = loaded.filter(item => order.has(item.id)).map(item => byId.get(item.id)!);
        if (!lastPage.after) {
          const included = new Set(items.map(item => item.id));
          items = sliceTrailingVisible([...items, ...owner.items.filter(item => !included.has(item.id))], MAX_WINDOW_ITEMS);
        }
      }
    }
    const vault = Object.assign({}, ...pages.map(p => p.chat.attachmentPayloads), owner?.attachmentPayloads);
    return displaySlice({ ...lastPage.chat, ...owner, attachmentPayloads: vault }, normalizeGoalTriggerItems(items));
  }, [enabled, local, owner, localBounds, pages, partialOwnerOrder]);

  function rememberAnchor(itemId?: string) {
    if (pageScope.current !== scope) return;
    if (itemId) {
      anchors.set(key, itemId);
      const lastId = chat?.items.at(-1)?.id;
      if (!pages?.at(-1)?.after && frozenTail.current?.key !== key && lastId) frozenTail.current = { key, lastId };
    } else {
      anchors.delete(key);
      frozenTail.current = undefined;
    }
  }

  async function adjacent(newer: boolean, pageCommit?: object, visibleItems?: VisibleItems): Promise<boolean> {
    if (!sourceConfirmed || pageScope.current !== scope) return false;
    if (newer) frozenTail.current = undefined;
    if (local && owner) {
      const { start, end } = localBounds;
      if (newer ? end >= owner.items.length : start <= 0) return false;
      const nextEnd = newer ? Math.min(owner.items.length, end + PAGE_SIZE) : Math.min(end, Math.max(0, start - PAGE_SIZE) + MAX_WINDOW_ITEMS);
      const nextStart = newer ? Math.max(start, nextEnd - MAX_WINDOW_ITEMS) : Math.max(0, start - PAGE_SIZE);
      return publishPage(pageCommit, () => updateLocalRange({ key, first: owner.items[nextStart].id,
        last: nextEnd < owner.items.length ? owner.items[nextEnd-1].id : undefined, reveal: revealItemId, pageCommit }));
    }
    if (!enabled) return false;
    const cursor = newer ? pages?.at(-1)?.after : pages?.[0]?.before;
    if (newer && !cursor && pages && owner) {
      // Unsaved newly appended messages are already owned locally.
      return publishPage(pageCommit, () => setWindow(previous => previous?.key === key && previous.pages === pages
        ? { ...previous, pages: [...pages], pageCommit } : previous));
    }
    if (!cursor || !pages) return false;
    const active = request.current;
    if (active?.scope === scope && (active.newer === undefined || active.newer === newer)) return false;
    const controller = startRead(newer);
    try {
      const added = await read(cursor, controller);
      if (!added || !ownsRead(controller) || windowSlot.current?.pages !== pages) return false;
      const previousChat = pages[0].chat;
      if (added.chat.revision !== previousChat.revision || added.chat.updatedAt !== previousChat.updatedAt) {
        // A row can move across an otherwise valid stable cursor after an edit.
        const anchor = anchors.get(key) ?? previousChat.items[0]?.id;
        return replace(anchor ? JSON.stringify([chatId, anchor, "around"]) : undefined, pageCommit);
      }
      const previous = windowSlot.current;
      const nextPages = trimWindowPages(newer ? [...pages, added] : [added, ...pages], newer, visibleItems);
      if (!nextPages) return false;
      return publishPage(pageCommit, () => setWindow({ ...previous, pages: nextPages, pageCommit }));
    } catch (cause) {
      if (ownsRead(controller) && windowSlot.current?.pages === pages) {
        if (cause instanceof ApiError && cause.status === 409) {
          const anchor = anchors.get(key);
          return replace(anchor ? JSON.stringify([chatId, anchor, "around"]) : undefined, pageCommit);
        }
        current.current.reportError(cause);
      }
      return false;
    } finally {
      if (request.current?.controller === controller) request.current = undefined;
    }
  }

  async function loadLatest(pageCommit?: object, signal?: AbortSignal) {
    if (pageScope.current !== scope) return false;
    rememberAnchor();
    if (local) {
      if (!pageCommit || !owner?.items.length) return updateLocalRange(undefined);
      return publishPage(pageCommit, () => updateLocalRange({ key, first: owner.items[Math.max(0, owner.items.length - PAGE_SIZE)].id,
        reveal: revealItemId, pageCommit }));
    }
    return replace(undefined, pageCommit, signal);
  }

  function forget(id: string) {
    for (const scoped of new Set([...tails.keys(), ...anchors.keys()])) {
      if (JSON.parse(scoped)[1] !== id) continue;
      window.clearTimeout(tails.get(scoped)?.timer);
      tails.get(scoped)?.request?.abort();
      tails.delete(scoped);
      anchors.delete(scoped);
    }
  }

  const hasNewer = sourceConfirmed && (local ? localBounds.end < owner!.items.length : Boolean(pages?.at(-1)?.after
    || (partialOwnerOrder?.length && chat?.items.at(-1)?.id !== partialOwnerOrder.at(-1))));
  // A window in the middle cannot infer which message owns the edit/retry actions.
  const visibleActionIds = useMemo(() => {
    const tail = pages?.at(-1)?.lastActionable;
    const choose = (serverId: string | undefined, predicate: Parameters<typeof latestConversationItemId>[1]) => {
      const actionable = (item: ConversationItem) => !(item.type === "user" && item.queueStatus === "cancelled")
        && predicate(item);
      if (!hasNewer) return latestConversationItemId(chat?.items ?? [], actionable);
      const localId = latestConversationItemId(owner?.items ?? [], actionable);
      if (local || !serverId) return localId;
      if (!partialOwnerOrder || !localId) return serverId;
      return partialOwnerOrder.lastIndexOf(localId) > partialOwnerOrder.lastIndexOf(serverId) ? localId : serverId;
    };
    return { editableUser: choose(tail?.editableUser, item => item.type === "user"), retry: choose(tail?.retry, isRetryableConversationItem) };
  }, [chat, hasNewer, pages, owner, partialOwnerOrder, local]);
  const navigationTurns = useCallback(() => {
    if (!owner) return page?.navigationTurns;
    const byId = new Map(page?.navigationTurns?.map(turn => [turn.id, turn]));
    const seen = new Set<string>();
    for (const item of owner.items) {
      if (item.type !== "user" && item.type !== "question_answer") continue;
      byId.delete(item.id);
      const turn = item.type === "user" ? item.clientTurnId || item.id : item.id;
      if (seen.has(turn) || item.text.trim() === "<task-notification-trigger/>" || (item.type === "user" && (
        item.composerQueued || item.queuedFrom && ["queued", "waiting_for_resources", "paused", "cancelled"].includes(item.queueStatus ?? "")
      ))) continue;
      seen.add(turn);
      const excerpt = item.text.slice(0, 97).replace(/\s+/g, " ").trim();
      byId.set(item.id, {id: item.id, preview: item.text.length > 96 ? excerpt.slice(0, 95) + "…" : excerpt});
    }
    return partialOwnerOrder ? partialOwnerOrder.flatMap(id => byId.get(id) ?? []) : [...byId.values()];
  }, [owner, page?.navigationTurns, partialOwnerOrder]);

  const previewAround = useCallback(async (itemId: string, signal: AbortSignal) => {
    if (sourceProjectPath === undefined && !local) return;
    let page = local ? undefined : await readPage(endpoint, chatId, sourceProjectPath!,
      JSON.stringify([chatId, itemId, "around"]), signal);
    let items = page?.chat.items ?? owner?.items ?? [];
    const target = items.find(item => item.id === itemId);
    if (!target || (target.type !== "user" && target.type !== "question_answer") || signal.aborted) return;
    const prompt = target.text.trim();
    if (target.type !== "user" || !target.clientTurnId) return { prompt, answer: "" };
    // A large prompt can consume the whole byte budget of its page. Continue
    // only this turn's read, without committing pages to the visible window.
    while (!signal.aborted) {
      for (let i = items.length - 1; i >= 0; i--) {
        const reply = items[i];
        if (reply.type === "agent" && reply.response.clientTurnId === target.clientTurnId) {
          return { prompt, answer: agentReplyPreviewText(responseWithItemTimeline(reply)).trim() };
        }
      }
      if (!page?.after || items.some(item => item.type === "user" && item.id !== itemId)) return { prompt, answer: "" };
      page = await readPage(endpoint, chatId, sourceProjectPath!, page.after, signal);
      items = page.chat.items;
    }
  }, [local, owner, endpoint, chatId, sourceProjectPath]);

  async function loadAround(itemId: string, signal?: AbortSignal) {
    if (pageScope.current !== scope) return false;
    if (local && owner) {
      const start = owner.items.findIndex(item => item.id === itemId);
      if (start < 0) return false;
      const end = Math.min(owner.items.length, start + PAGE_SIZE);
      return updateLocalRange({key, first: itemId, last: end < owner.items.length ? owner.items[end - 1].id : undefined, reveal: revealItemId});
    }
    return replace(JSON.stringify([chatId, itemId, "around"]), undefined, signal);
  }

  const awaitingAnchor = revealItemId && !local && !pages?.some(p => p.chat.items.some(item => item.id === revealItemId))
    && resolvedAnchor !== JSON.stringify([key, revealItemId]);
  return { chat, pending: Boolean(chatId && (!chat || awaitingAnchor) && failedKey !== key),
    loadOlder: (token?: object, visible?: VisibleItems) => adjacent(false, token, visible),
    loadNewer: (token?: object, visible?: VisibleItems) => adjacent(true, token, visible),
    pageCommit, loadLatest, loadAround, previewAround, navigationTurns, rememberAnchor, forget,
    hasOlder: sourceConfirmed && (local ? localBounds.start > 0 : Boolean(pages?.[0]?.before)),
    hasNewer, visibleActionIds };
}
