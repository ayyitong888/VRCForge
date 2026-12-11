import { materializeLiveTurns } from "../lib/live-chat-turn";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { fetchChatCatalog, fetchChatRecord, saveChatRecord, type ChatCatalogEntry, type ChatSaveReceipt, type ChatRecoveryMarker, type ChatSourceRevision, type StoredChats } from "../lib/api";
import { deleteChatPermanentlyApi, reportChatStorageFailure } from "../lib/api/app";
import { ApiError } from "../lib/api/http";
import type { ProjectRecycleResult } from "../lib/api/project";
import { TEMP_CHATS_COLLAPSE_KEY, type ActiveView } from "../lib/app-view";
import { DEVELOPER_OPTIONS_ENABLED_KEY } from "../lib/app-preferences";
import { normalizeGoalTriggerItems } from "../lib/chat-relay-presentation";
import { normalizeAttachmentPayloadVault, normalizeCompactedAttachmentReferences } from "../lib/attachment-payloads";
import {
  applyRevisionedChatUpdate,
  normalizeChatRevision,
  normalizeRestoredCompaction,
  restoredCompactionRequiresPersistence,
} from "../lib/chat-compaction-state";
import {
  chatDigestsFromPayload,
  chatStorageValuesEqual,
  type ChatStorageBaseline,
  chatMetadataShapesFromPayload,
  preserveConflictingChatCopies,
  reconcileChatStorage,
  shareChatSnapshot,
  snapshotChatValue,
  snapshotChatFingerprints,
  sourceRevisionsFromPayload,
} from "../lib/chat-storage-reconcile";
import { buildChatStorageAcknowledgedBaseline, buildChatStoragePatches, completeChatItemOrder, type ChatStoragePatch } from "../lib/chat-storage-delta";
import { chatStorageOriginId } from "../lib/chat-storage-origin";
import { acknowledgeLocalChatInputs, readLocalChatInputs, removeLocalChatInputs, restoreLocalChatInputs } from "../lib/chat-local-inputs";
import {
  loadChatSidebarCache,
  removeChatFromSidebarCache,
  saveChatSidebarCache,
  type ChatSidebarCacheEntry,
} from "../lib/chat-sidebar-cache";
import { removeChatTranscriptCache } from "../lib/chat-transcript-cache";
import {
  cacheChatContextUsageFast,
  cacheChatTimestampsFast,
  filterPersistableChats,
  formatChatSidebarTime,
  groupSidebarChats,
  isStoredChat,
  normalizeChatContextUsage,
  normalizeAgentItemTimeline,
  withoutColdRecovery,
  sortChatsByPin,
  stripSupersededStreamingItems,
  stripTransientConversationItems,
} from "../lib/chat-thread";
import type { ChatThread, ConversationItem, ProjectType } from "../lib/chat-types";
import { releasedReply } from "../lib/chat-types";
import { normalizeProjectPathKey } from "../lib/project-path";
import { isExternalRuntimeStream } from "../lib/runtime-stream-owner";
import { normalizeSubAgentRoute, resolveAgentMode } from "../lib/agent-mode";
import { chatSidebarActivity, type SidebarChatActivity } from "../lib/sidebar-view";
import { latestChatReplyMarker } from "../lib/chat-unread";
import { useChatHistoryPages } from "./use-chat-history-pages";
import { useChatHistoryTimeline } from "./use-chat-history-timeline";

type InitialChatState = {
  chats: ChatThread[];
  activeChatId: string;
};

type ChatStorageLoadOutcome = {
  status: "ready" | "blocked" | "conflict" | "cancelled";
  chats: ChatThread[];
  shouldPersist: boolean;
};

type ChatStorageError = {
  kind: "save" | "conflict" | "blocked";
  message: string;
  ownerTitle?: string;
};

type ChatSaveFailure = {
  endpoint: string;
  version: number;
  cause: unknown;
  ownerTitle?: string;
};

type PendingChatSave = {
  endpoint: string;
  snapshot: ChatThread[];
  chatId: string;
  acknowledgedBaseline?: ChatThread;
  itemOrder?: string[];
  deleted?: boolean;
  saveVersion: number;
  request: Parameters<typeof saveChatRecord>[1];
  saveId: ReturnType<typeof globalThis.crypto.randomUUID>;
};

export function chatSaveErrorMessage(cause: unknown, fallback: string, translate: (key: string) => string): string {
  if (cause instanceof ApiError && cause.status === 409) {
    const detail = cause.detail;
    let code = "";
    if (detail && typeof detail === "object") {
      const record = detail as { code?: unknown; detail?: unknown };
      code = String(record.code || (record.detail && typeof record.detail === "object" ? (record.detail as { code?: unknown }).code : "") || "");
    } else if (typeof detail === "string") {
      try {
        const parsed = JSON.parse(detail) as { code?: unknown; detail?: { code?: unknown } };
        code = String(parsed.code || parsed.detail?.code || "");
      } catch {
        code = "";
      }
    }
    if (code === "chat_store_recovery_required") {
      return translate("chat.sessionSaveBlocked");
    }
    return translate("chat.sessionSaveConflict");
  }
  return cause instanceof ApiError && cause.status === 413 ? translate("chat.saveTooLarge") : fallback;
}

function projectDurableChatFingerprint(chat: ChatThread): unknown {
  return filterPersistableChats([chat])[0] ?? null;
}

export function projectAcknowledgedColdRecovery(
  current: ChatThread,
  submitted: ChatThread | undefined,
  refs: Array<Record<string, unknown>>,
): ChatThread {
  const ids = new Set(refs.map(ref => ref.itemId));
  let items = current.items;
  let submittedById: Map<string, ConversationItem> | undefined;
  for (const [index, item] of current.items.entries()) {
    if (!ids.has(item.id)) continue;
    const projected = withoutColdRecovery(item);
    if (projected === item) continue;
    if (submitted && current !== submitted) {
      submittedById ??= new Map(submitted.items.map(sent => [sent.id, sent]));
      if (!chatStorageValuesEqual(submittedById.get(item.id), item)) continue;
    }
    if (items === current.items) items = current.items.slice();
    items[index] = projected;
  }
  if (items === current.items && chatStorageValuesEqual(current.compactionRecoveryRefs ?? [], refs)) return current;
  return { ...current, items, compactionRecoveryRefs: refs as ChatThread["compactionRecoveryRefs"] };
}

function isStableChatSaveRejection(cause: unknown): cause is ApiError {
  return cause instanceof ApiError
    && cause.status >= 400 && cause.status < 500
    && ![408, 425, 429].includes(cause.status);
}

type UseChatSessionsParams = {
  activeView: ActiveView;
  chatContentVisible?: boolean;
  endpoint: string;
  runtimeConnected: boolean;
  projectPrefsReady: boolean;
  projectPaths: string[];
  customProjectPaths: string[];
  activeProjectPath: string;
  activeProjectType?: ProjectType;
  setActiveProjectType?: (value: ProjectType) => void;
  setActiveProjectPath: (value: string) => void;
  setActiveView: (value: ActiveView) => void;
  setError: (message: string) => void;
  expandProjectGroup: (projectPath: string) => void;
  initialChatState: InitialChatState;
};

export function useChatSessions({
  activeView,
  chatContentVisible = true,
  endpoint,
  runtimeConnected,
  projectPrefsReady,
  projectPaths,
  customProjectPaths,
  activeProjectPath,
  activeProjectType = "general",
  setActiveProjectType,
  setActiveProjectPath,
  setActiveView,
  setError,
  expandProjectGroup,
  initialChatState,
}: UseChatSessionsParams) {
  const { i18n, t } = useTranslation();
  // React alternates retain the previous state. Bodies have one current owner;
  // state changes notify readers using a numeric revision.
  const chatsRef = useRef<ChatThread[]>(initialChatState.chats);
  const [ownerVersion, setOwnerVersion] = useState(0);
  const setChats = useCallback((next: ChatThread[] | ((previous: ChatThread[]) => ChatThread[])) => {
    chatsRef.current = typeof next === "function" ? next(chatsRef.current) : next;
    setOwnerVersion(value => value + 1);
  }, []);
  const chats = chatsRef.current;
  const [sidebarCacheEntries, setSidebarCacheEntries] = useState<ChatSidebarCacheEntry[]>(() => loadChatSidebarCache());
  const [catalog, setCatalog] = useState<ChatCatalogEntry[] | null>(null);
  const [chatStorageLoadSucceeded, setChatStorageLoadSucceeded] = useState(false);
  const [chatStorageReady, setChatStorageReady] = useState(false);
  const [activeChatId, setActiveChatId] = useState(() => initialChatState.activeChatId);
  const selectedConversationRef = useRef({ activeChatId, activeProjectPath });
  selectedConversationRef.current = { activeChatId, activeProjectPath };
  const [chatMenu, setChatMenu] = useState<{ chatId: string; x: number; y: number } | null>(null);
  const [renamingChatId, setRenamingChatId] = useState("");
  const [renameDraft, setRenameDraft] = useState("");
  const [deleteTargetId, setDeleteTargetId] = useState("");
  const [chatRecoveries, setChatRecoveries] = useState<ChatRecoveryMarker[]>([]);
  const [chatPersistenceBlocked, setChatPersistenceBlocked] = useState(false);
  const [resolvingChatStorageConflict, setResolvingChatStorageConflict] = useState(false);
  const [chatStorageError, setChatStorageError] = useState<ChatStorageError | null>(null);
  const [retryingChatStorage, setRetryingChatStorage] = useState(false);
  const [chatStorageRetryUnavailable, setChatStorageRetryUnavailable] = useState(false);

  const chatsLoadedRef = useRef(false);
  const restoredChatRequestKeyRef = useRef("");
  const dirtyOwnersRef = useRef(new Map<string, number>());
  const chatsSaveVersionRef = useRef(0);
  const chatSaveFailuresRef = useRef(new Map<string, ChatSaveFailure>());
  const unattributedChatSaveErrorRef = useRef<(ChatStorageError & { endpoint: string }) | null>(null);
  const chatStorageRetryRef = useRef<Promise<boolean> | null>(null);
  const chatTimestampCacheTimerRef = useRef<number | null>(null);
  const catalogRef = useRef<ChatCatalogEntry[]>([]);
  const pendingChatIdsRef = useRef<string[]>([]);
  const loadingChatsRef = useRef(new Map<string, Promise<ChatThread | undefined>>());
  const endpointRef = useRef(endpoint);
  endpointRef.current = endpoint;
  const chatsSaveQueueRef = useRef<Promise<void>>(Promise.resolve());
  const chatsAutosavePendingRef = useRef<Promise<void> | null>(null);
  const chatsAutosaveRerunRequestedRef = useRef(false);
  const chatsStorageOperationSequenceRef = useRef(0);
  const chatsStorageQueueDepthRef = useRef(0);
  const chatRestoreIntentKeyRef = useRef("");
  const chatRestoreInFlightKeysRef = useRef(new Set<string>());
  const chatRestoreMountedRef = useRef(true);
  const chatSourceRevisionsRef = useRef<ChatSourceRevision[]>([]);
  const loadedChatSourcesRef = useRef<Record<string, ChatSourceRevision>>({});
  const pendingChatSaveRef = useRef<PendingChatSave | null>(null);
  // The initial browser cache is an unsynchronized local candidate, not a
  // server baseline. An empty baseline preserves it as a local addition during
  // the first three-way merge instead of interpreting a missing server row as
  // a confirmed deletion.
  const chatBaselineFingerprintsRef = useRef<ChatStorageBaseline>({});
  const chatOrdersRef = useRef<Record<string, string[]>>({});
  const branchWrites = useRef(new Map<string, { branchEditId: string; restoreBranch: boolean; prefix: Set<string> }>());
  const pageOriginals = useRef(new WeakMap<ConversationItem, ConversationItem>());
  const visibleId = activeView === "chat" && chatContentVisible ? activeChatId : "";
  const visibleIdRef = useRef(visibleId);
  visibleIdRef.current = visibleId;
  const chatServerDigestsRef = useRef<Record<string, string> | undefined>(undefined);
  const chatServerMetadataShapesRef = useRef<Record<string, Record<string, unknown>> | undefined>(undefined);
  const chatPersistenceBlockedRef = useRef(false);
  // A concurrent-edit marker owns the visible error until the user resolves
  // the conflict. A queued debounce can still reject after the marker is set;
  // that generic rejection must not hide the reason the save was blocked.
  const chatStorageConflictRef = useRef(false);
  const chatStorageRecoveryBlockedRef = useRef(false);
  const chatDeletedIdsRef = useRef<Set<string>>(new Set());


  const [historyAnchor, setHistoryAnchor] = useState<{ chatId: string; itemId: string }>();
  const activeChat = chats.find((chat) => chat.id === activeChatId) || null;
  const selectedEntry = catalog?.find((entry) => entry.id === activeChatId);
  const cachedSource = catalog === null && !activeChat
    ? sidebarCacheEntries.find((entry) => entry.id === activeChatId)?.sourceProjectPath
    : undefined;
  const usingCachedSource = cachedSource !== undefined;
  const activeOrder = useActiveOwnerOrder(activeChat, chatBaselineFingerprintsRef.current[activeChatId], chatOrdersRef.current[activeChatId]);
  const history = useChatHistoryPages(
    endpoint, activeView === "chat" ? activeChatId : "", selectedEntry?.sourceProjectPath ?? cachedSource, activeView === "chat" ? activeChat : null,
    selectedEntry?.updatedAt,
    runtimeConnected && projectPrefsReady, !usingCachedSource, () => setError(t("chat.sessionRestoreFailed")),
    historyAnchor?.chatId === activeChatId ? historyAnchor.itemId : undefined,
    activeOrder,
  );
  const historyRef = useRef(history);
  historyRef.current = history;
  const { chat: historyWithTimeline, timelinePageFor: historyTimelinePageFor } = useChatHistoryTimeline(
    endpoint, runtimeConnected && !usingCachedSource, history.chat,
  );
  const displayChat = usingCachedSource ? null : historyWithTimeline;
  const previewChat = usingCachedSource ? history.chat : null;
  const activeChatPending = usingCachedSource || (history.pending && (!chatStorageLoadSucceeded || Boolean(selectedEntry)));

  const trimCurrentOwner = useRef(trimOwner);
  trimCurrentOwner.current = trimOwner;
  useReleaseInactiveOwner(endpoint, visibleId, trimCurrentOwner);

  function trimOwner(id: string, keepTail: boolean) {
    const chat = getChatById(id);
    const baseline = chatBaselineFingerprintsRef.current[id];
    const order = chatOrdersRef.current[id];
    if (!chat || !baseline || !order) return;
    const keep = new Set(keepTail ? order.slice(-12) : []);
    const submitted = new Map(baseline.items.map(item => [item.id, item]));
    const pending = pendingChatSaveRef.current;
    if (pending?.chatId === id) {
      for (const item of pending.snapshot[0]?.items ?? []) {
        if (!chatStorageValuesEqual(item, submitted.get(item.id))) keep.add(item.id);
      }
    }
    const projected = filterPersistableChats([chat])[0];
    if (!projected) return;
    const liveTurnIds = new Set(chat.items.flatMap(item => item.type === "streaming" ? [item.clientTurnId] : []));
    for (const item of projected.items) {
      if (!chatStorageValuesEqual(item, submitted.get(item.id)) || ownsRuntimeWork(item)
        || item.type === "user" && item.clientTurnId && liveTurnIds.has(item.clientTurnId)) keep.add(item.id);
      submitted.delete(item.id);
    }
    // An updater removed these rows. Their original values stay with the
    // pending edit until its save has been acknowledged.
    for (const item of submitted.values()) keep.add(item.id);
    const items = chat.items.filter(item => keep.has(item.id) || item.type === "streaming");
    if (items.length === chat.items.length) return;
    const marker = latestChatReplyMarker(chat);
    const trimmed = filterOwnerAttachments({ ...chat, items, [releasedReply]: {
      marker, completed: chatSidebarActivity(chat) === "completed" ? marker : undefined,
    } });
    const baseItems = baseline.items.filter(item => keep.has(item.id));
    chatBaselineFingerprintsRef.current[id] = filterOwnerAttachments({ ...baseline, items: baseItems });
    if (pending?.chatId === id && pending.acknowledgedBaseline) {
      const retained = (row: ChatThread) => filterOwnerAttachments({ ...row, items: row.items.filter(item => keep.has(item.id)) });
      pending.acknowledgedBaseline = retained(pending.acknowledgedBaseline);
      pending.snapshot = pending.snapshot.map(retained);
    }
    chatsRef.current = chatsRef.current.map(row => row === chat ? trimmed : row);
    setChats(chatsRef.current);
  }

  const { sidebarChats, chatSidebar } = useSessionSidebar(
    chatsRef, ownerVersion, catalog, sidebarCacheEntries, chatDeletedIdsRef, activeChatId, activeView, i18n.language,
  );
  const sidebarRef = useRef(sidebarChats);
  sidebarRef.current = sidebarChats;
  const viewedChatId = activeChat?.id;
  useEffect(() => {
    if (activeView !== "chat" || !chatContentVisible || !viewedChatId) return;
    const markViewed = () => {
      if (document.visibilityState !== "visible" || !document.hasFocus()) return;
      const chat = chatsRef.current.find((candidate) => candidate.id === viewedChatId);
      const marker = chat && latestChatReplyMarker(chat);
      if (chat && marker && chat.lastViewedAt !== marker) {
        updateChat(chat.id, (current) => ({ ...current, lastViewedAt: marker }));
      }
    };
    markViewed();
    window.addEventListener("focus", markViewed);
    document.addEventListener("visibilitychange", markViewed);
    return () => {
      window.removeEventListener("focus", markViewed);
      document.removeEventListener("visibilitychange", markViewed);
    };
  }, [activeView, viewedChatId, activeChat, chatContentVisible]);

  useEffect(() => {
    chatRestoreMountedRef.current = true;
    return () => {
      chatRestoreMountedRef.current = false;
      if (chatTimestampCacheTimerRef.current) {
        window.clearTimeout(chatTimestampCacheTimerRef.current);
      }
    };
  }, []);

  function collectChatStorageProjectPaths(snapshot = chatsRef.current): string[] {
    const paths = [
      ...projectPaths,
      ...customProjectPaths,
      activeProjectPath,
      ...snapshot.map((chat) => chat.projectPath),
      ...catalogRef.current.map((chat) => chat.sourceProjectPath),
    ];
    const selected = new Map<string, string>();
    for (const value of paths) {
      const path = String(value || "").trim();
      if (!path) {
        continue;
      }
      selected.set(normalizeProjectPathKey(path) || path.toLowerCase(), path);
    }
    return [...selected.values()];
  }

  async function fetchLoadedChatSnapshot(
    projectPaths: string[],
    isCurrent: () => boolean = () => true,
  ): Promise<LoadedChatStorageSnapshot> {
    const response = await fetchChatCatalog(endpoint, projectPaths);
    if (!isCurrent()) return { ...response, path: "", exists: false, count: 0, chats: [], loadedSources: {} };
    const entries = new Map(response.entries.map((entry) => [entry.id, entry]));
    catalogRef.current = response.entries;
    pendingChatIdsRef.current = response.pendingChatIds;
    setCatalog(response.entries);
    const localInputs = await readLocalChatInputs(endpoint).catch(() => []);
    const ids = new Set([
      ...localInputs.map((input) => input.owner.id),
      ...Object.keys(chatBaselineFingerprintsRef.current),
      ...chatsRef.current.filter((chat) => entries.has(chat.id)).map((chat) => chat.id),
    ]);
    const sources = new Map(response.sources.map(source => [source.storeId, source]));
    const records = await Promise.all([...ids].map(async (id) => {
      const entry = entries.get(id);
      if (!entry) return null;
      const baseline = chatBaselineFingerprintsRef.current[id];
      const source = sources.get(entry.sourceStoreId);
      const loadedSource = loadedChatSourcesRef.current[id];
      const digest = chatServerDigestsRef.current?.[id];
      const shape = chatServerMetadataShapesRef.current?.[id];
      if (baseline && source?.exists && source.status === "ok" && source.digest && loadedSource?.storeId === source.storeId
        && loadedSource.digest === source.digest && digest && shape) {
        return { id, chats: [baseline], sourceRevision: source, chatDigests: { [id]: digest }, chatMetadataShapes: { [id]: shape } };
      }
      const ownerItems = [...new Set([...(baseline?.items ?? []).map(item => item.id),
        ...localInputs.filter(input => input.owner.id === id).map(input => input.item.id)])];
      const record = await fetchChatRecord(endpoint, id, entry.sourceProjectPath, { owner: true, ownerItems });
      return { ...record, id };
    }));
    const bodies = records.flatMap((record) => record?.chats ?? []);
    const digests = Object.assign({}, ...records.map((record) => record?.chatDigests));
    const shapes = Object.assign({}, ...records.map((record) => record?.chatMetadataShapes));
    const loadedSources = Object.fromEntries(records.flatMap(record => record?.sourceRevision
      ? [[record.id, record.sourceRevision]] : []));
    return {
      ...response,
      path: "",
      exists: true,
      chats: bodies,
      count: bodies.length,
      chatDigests: digests,
      chatMetadataShapes: shapes,
      loadedSources,
      itemOrders: Object.fromEntries(records.flatMap(record => record && "itemOrder" in record && record.itemOrder
        ? [[record.id, record.itemOrder]] : [])),
    };
  }

  function mergeSourceRevisions(revisions: ChatSourceRevision[]) {
    const merged = new Map(chatSourceRevisionsRef.current.map((revision) => [revision.storeId, revision]));
    for (const revision of revisions) merged.set(revision.storeId, revision);
    chatSourceRevisionsRef.current = [...merged.values()];
  }

  async function loadChatOwner(chatId: string): Promise<ChatThread | undefined> {
    const existing = getChatById(chatId);
    if (existing) return existing;
    const entry = catalogRef.current.find((row) => row.id === chatId);
    if (!entry) return undefined;
    const key = JSON.stringify([endpoint, chatId, entry.sourceStoreId, entry.sourceProjectPath]);
    const pending = loadingChatsRef.current.get(key);
    if (pending) return pending;
    const loading = fetchChatRecord(endpoint, chatId, entry.sourceProjectPath, { owner: true }).then((result) => {
      const loaded = getChatById(chatId);
      if (loaded) return loaded;
      const normalized = normalizeStoredChatSnapshot(result.chats, [], true);
      const chat = normalized.chats.find((record) => record.id === chatId);
      if (!chat || !chatRestoreMountedRef.current || endpointRef.current !== endpoint || chatDeletedIdsRef.current.has(chatId)) return undefined;
      if (!catalogRef.current.some((row) => row.id === chatId && row.sourceStoreId === entry.sourceStoreId
        && row.sourceProjectPath === entry.sourceProjectPath)) return undefined;
      if (!result.itemOrder) throw new Error("Chat storage omitted the acknowledged item order.");
      chatOrdersRef.current[chatId] = result.itemOrder;
      const digests = chatDigestsFromPayload(result.chatDigests, [chat]);
      const shapes = chatMetadataShapesFromPayload(result.chatMetadataShapes, [chat]);
      if (result.sourceRevision) {
        mergeSourceRevisions([result.sourceRevision]);
        loadedChatSourcesRef.current[chatId] = result.sourceRevision;
      }
      Object.assign(chatBaselineFingerprintsRef.current, snapshotChatFingerprints([chat], projectDurableChatFingerprint));
      preserveInterruptedCompactionBaselines(chatBaselineFingerprintsRef.current, normalized.interruptedCompactions);
      Object.assign(chatServerDigestsRef.current ??= {}, digests);
      Object.assign(chatServerMetadataShapesRef.current ??= {}, shapes);
      chatsRef.current = [...chatsRef.current, chat];
      setChats(chatsRef.current);
      if (visibleIdRef.current !== chatId) trimOwner(chatId, false);
      if (normalized.shouldPersist) trackChatForSave(chatId);
      return chat;
    }).finally(() => loadingChatsRef.current.delete(key));
    loadingChatsRef.current.set(key, loading);
    return loading;
  }

  // Compact, branch edits and model history consume every public message.
  // The operation owns this snapshot. It never enters chatsRef or the save baseline.
  async function readContextChat(chatId: string, signal?: AbortSignal): Promise<ChatThread | undefined> {
    const initial = await loadChatOwner(chatId);
    const entry = catalogRef.current.find(row => row.id === chatId);
    if (!initial || !entry || !chatOrdersRef.current[chatId]) return initial;
    const result = await fetchChatRecord(endpoint, chatId, entry.sourceProjectPath, { full: true, context: true, signal });
    const owner = getChatById(chatId);
    if (!owner || endpointRef.current !== endpoint || !chatRestoreMountedRef.current) return undefined;
    const full = normalizeStoredChatSnapshot(result.chats, [owner]).chats[0];
    if (!full || full.id !== chatId) return undefined;
    const base = chatBaselineFingerprintsRef.current[chatId];
    if (!base) return owner;
    const local = new Map(owner.items.map(item => [item.id, item]));
    const stored = new Map(full.items.map(item => [item.id, item]));
    const before = new Map(base.items.map(item => [item.id, item]));
    const order = completeChatItemOrder(full.items.map(item => item.id), base.items, owner.items);
    const items = order.flatMap(id => {
      const changed = local.get(id);
      const serverItem = stored.get(id);
      const original = before.get(id);
      if (!changed || chatStorageValuesEqual(changed, original)) return serverItem ? [serverItem] : [];
      // A local approval/status edit must not replace the operation's full
      // timeline and public messages with the clipped card shown to its updater.
      if (changed.type === "agent" && original?.type === "agent" && serverItem?.type === "agent") {
        const response = { ...changed.response };
        if (chatStorageValuesEqual(response.steps, original.response.steps)) response.steps = serverItem.response.steps;
        if (chatStorageValuesEqual(response.attachments, original.response.attachments)) response.attachments = serverItem.response.attachments;
        if (response.plan && chatStorageValuesEqual(response.plan.publicMessages, original.response.plan?.publicMessages)) {
          response.plan = { ...response.plan, publicMessages: serverItem.response.plan?.publicMessages };
        }
        const timeline = chatStorageValuesEqual(changed.timeline, original.timeline) ? serverItem.timeline
          : mergeContextTimeline(serverItem.timeline ?? [], original.timeline ?? [], changed.timeline ?? []);
        return [{ ...changed, response, timeline }];
      }
      return [changed];
    });
    const view = { ...full, ...owner, items, attachmentPayloads: { ...full.attachmentPayloads, ...owner.attachmentPayloads } };
    return view;
  }

  function traceChatStorage(stage: "enqueued" | "started" | "resolved" | "failed", details: {
    operationId: number;
    kind: string;
    queueDepth: number;
    queueWaitMs?: number;
    durationMs?: number;
    errorType?: string;
  }) {
    try {
      if (window.localStorage.getItem(DEVELOPER_OPTIONS_ENABLED_KEY) !== "true") return;
      console.debug("[vrcforge:chat-storage]", {
        stage,
        timestamp: new Date().toISOString(),
        ...details,
      });
    } catch {
      // Storage diagnostics must never affect serialized chat persistence.
    }
  }

  function enqueueChatStorageOperation<T>(operation: () => Promise<T>, kind = "storage"): Promise<T> {
    const operationId = ++chatsStorageOperationSequenceRef.current;
    const enqueuedAt = performance.now();
    chatsStorageQueueDepthRef.current += 1;
    traceChatStorage("enqueued", { operationId, kind, queueDepth: chatsStorageQueueDepthRef.current });
    const pending = chatsSaveQueueRef.current.catch(() => undefined).then(async () => {
      chatsStorageQueueDepthRef.current = Math.max(0, chatsStorageQueueDepthRef.current - 1);
      const startedAt = performance.now();
      traceChatStorage("started", {
        operationId,
        kind,
        queueDepth: chatsStorageQueueDepthRef.current,
        queueWaitMs: startedAt - enqueuedAt,
      });
      try {
        const result = await operation();
        traceChatStorage("resolved", {
          operationId,
          kind,
          queueDepth: chatsStorageQueueDepthRef.current,
          durationMs: performance.now() - startedAt,
        });
        return result;
      } catch (cause) {
        traceChatStorage("failed", {
          operationId,
          kind,
          queueDepth: chatsStorageQueueDepthRef.current,
          durationMs: performance.now() - startedAt,
          errorType: cause instanceof Error ? cause.name : typeof cause,
        });
        throw cause;
      }
    });
    chatsSaveQueueRef.current = pending.then(() => undefined, () => undefined);
    return pending;
  }

  function markChatStorageConflict(conflictIds: string[]) {
    const conflictMarker: ChatRecoveryMarker = {
      storeId: "chat.concurrent-conflict",
      scope: "app",
      status: "conflict",
      reason: "concurrent_update",
      requiresApproval: false,
      invalidCount: conflictIds.length,
    };
    chatPersistenceBlockedRef.current = true;
    chatStorageConflictRef.current = true;
    setChatPersistenceBlocked(true);
    setChatRecoveries([conflictMarker]);
    setChatStorageError({ kind: "conflict", message: t("chat.sessionConcurrentConflict", { count: conflictIds.length }) });
  }

  function setChatSaveError(cause: unknown, fallback: string) {
    if (![...chatSaveFailuresRef.current.values()].some((failure) => failure.endpoint === endpoint && failure.cause === cause)) {
      unattributedChatSaveErrorRef.current = { endpoint, kind: "save", message: chatSaveErrorMessage(cause, fallback, t) };
      void reportChatStorageFailure(cause).catch(() => undefined);
    }
    refreshChatStorageError();
  }

  function refreshChatStorageError() {
    if (chatStorageConflictRef.current || chatPersistenceBlockedRef.current) return;
    const failures = [...chatSaveFailuresRef.current.values()].filter((failure) => failure.endpoint === endpoint);
    const failure = failures.length === 1 ? failures[0] : undefined;
    const unattributed = unattributedChatSaveErrorRef.current?.endpoint === endpoint
      ? unattributedChatSaveErrorRef.current
      : null;
    const next: ChatStorageError | null = failures.length
      ? {
          kind: "save",
          message: chatSaveErrorMessage(failure?.cause, t("chat.saveUnavailable"), t),
          ownerTitle: unattributed ? undefined : failure?.ownerTitle,
        }
      : unattributed;
    setChatStorageError((current) => current?.kind === next?.kind
      && current?.message === next?.message && current?.ownerTitle === next?.ownerTitle ? current : next);
  }

  function recordChatSaveFailure(chatId: string, version: number, cause: unknown, submitted?: PendingChatSave) {
    const ownerTitle = submitted
      ? submitted.snapshot[0]?.title?.trim() || catalogRef.current.find((entry) => entry.id === chatId)?.title?.trim() || t("sidebar.newChat")
      : undefined;
    chatSaveFailuresRef.current.set(chatId, { endpoint, version, cause, ownerTitle });
    void reportChatStorageFailure(cause).catch(() => undefined);
    trackChatForSave(chatId, version);
    refreshChatStorageError();
  }

  function completeChatSave(
    chatId: string,
    version: number,
    clearDirty: boolean,
    previousUnattributedError?: typeof unattributedChatSaveErrorRef.current,
  ) {
    const failure = chatSaveFailuresRef.current.get(chatId);
    const resolvedFailure = failure?.endpoint === endpoint && failure.version <= version
      && chatSaveFailuresRef.current.delete(chatId);
    const resolvedUnattributedError = previousUnattributedError?.endpoint === endpoint
      && unattributedChatSaveErrorRef.current === previousUnattributedError;
    if (resolvedUnattributedError) unattributedChatSaveErrorRef.current = null;
    if (resolvedFailure || resolvedUnattributedError) {
      refreshChatStorageError();
    }
    if (clearDirty && dirtyOwnersRef.current.get(chatId) === version) {
      dirtyOwnersRef.current.delete(chatId);
    }
  }

  function unchangedChatSaveFailure(chatId: string) {
    const failure = chatSaveFailuresRef.current.get(chatId);
    return failure?.endpoint === endpoint && failure.version === dirtyOwnersRef.current.get(chatId)
      && isStableChatSaveRejection(failure.cause) ? failure : undefined;
  }

  async function reconcileFetchedChatStorage(
    payload: LoadedChatStorageSnapshot,
    shouldCommit: () => boolean = () => true,
  ): Promise<ChatStorageLoadOutcome> {
    const localInputs = await readLocalChatInputs(endpoint).catch(() => []);
    if (!shouldCommit()) {
      return { status: "cancelled", chats: chatsRef.current, shouldPersist: false };
    }
    const sourceRevisions = sourceRevisionsFromPayload(payload.sources);
    // Missing and unmounted projects appear in sources for discovery only.
    // The backend's recoveries determine whether chat storage is writable.
    const recoveries = payload.recoveries || [];
    const blockingRecoveries = recoveries.filter((recovery) => recovery.status !== "recovered");
    const blocked = payload.writeBlocked === true || blockingRecoveries.length > 0;
    const recoveringFromDamagedSource = chatStorageRecoveryBlockedRef.current
      || recoveries.some((recovery) => recovery.status === "recovered");
    const { chats: unfilteredRemoteChats, interruptedCompactions } = normalizeStoredChatSnapshot(
      payload.chats,
      chatsLoadedRef.current ? chatsRef.current : [],
      true,
    );
    const unfilteredRemoteFingerprints = recoveringFromDamagedSource
      ? snapshotChatFingerprints(unfilteredRemoteChats, projectDurableChatFingerprint) : {};
    const remoteChats = recoveringFromDamagedSource
      ? unfilteredRemoteChats.filter((chat) => {
          if (!chatDeletedIdsRef.current.has(chat.id)) {
            return true;
          }
          const baselineFingerprint = chatBaselineFingerprintsRef.current[chat.id];
          return baselineFingerprint !== undefined && !chatStorageValuesEqual(unfilteredRemoteFingerprints[chat.id], baselineFingerprint);
        })
      : unfilteredRemoteChats;
    if (!shouldCommit()) {
      return { status: "cancelled", chats: chatsRef.current, shouldPersist: false };
    }
    const remoteDigests = chatDigestsFromPayload(payload.chatDigests, remoteChats);
    const remoteShapes = chatMetadataShapesFromPayload(payload.chatMetadataShapes, remoteChats);
    if (chatServerDigestsRef.current !== undefined && remoteDigests === undefined) {
      throw new Error("Chat storage response omitted chat version metadata after it was established.");
    }
    if ((chatServerDigestsRef.current !== undefined || remoteDigests !== undefined) && remoteShapes === undefined) {
      throw new Error("Chat storage response omitted chat metadata shape after it was established.");
    }
    chatSourceRevisionsRef.current = sourceRevisions;
    if (localInputs.length && !blocked) void acknowledgeLocalChatInputs(endpoint, remoteChats).catch(() => undefined);
    if (blocked) {
      const current = chatsRef.current;
      const currentIds = new Set(current.map((chat) => chat.id));
      const additions = remoteChats.filter(
        (chat) => !currentIds.has(chat.id) && chatBaselineFingerprintsRef.current[chat.id] === undefined,
      );
      const safeChats = restoreLocalChatInputs(additions.length ? [...current, ...additions] : current, localInputs, chatDeletedIdsRef.current);
      chatsRef.current = safeChats;
      setChats(safeChats);
      chatPersistenceBlockedRef.current = true;
      chatStorageRecoveryBlockedRef.current = true;
      setChatPersistenceBlocked(true);
      setChatRecoveries(recoveries);
      setChatStorageError({ kind: "blocked", message: t("chat.sessionRecoveryBlocked", { count: blockingRecoveries.length }) });
      return { status: "blocked", chats: safeChats, shouldPersist: false };
    }
    const reconciliationBaseline = recoveringFromDamagedSource
      ? {}
      : chatBaselineFingerprintsRef.current;
    let localChats = chatsRef.current;
    if (recoveringFromDamagedSource && localInputs.length) {
      // A blocked read may have shown the journal over a healthy transcript.
      // Undo that exact display overlay for reconciliation and restore it below.
      const projected = new Map(restoreLocalChatInputs(remoteChats, localInputs, chatDeletedIdsRef.current)
        .map((chat) => [chat.id, chat]));
      const remoteById = new Map(remoteChats.map((chat) => [chat.id, chat]));
      localChats = localChats.map((chat) => {
        const remote = remoteById.get(chat.id);
        const recovered = projected.get(chat.id);
        return remote && recovered !== remote && chatStorageValuesEqual(chat, recovered) ? remote : chat;
      });
    }
    const reconciled = reconcileChatStorage(
      reconciliationBaseline,
      localChats,
      remoteChats,
      projectDurableChatFingerprint,
      !recoveringFromDamagedSource && remoteDigests && chatServerDigestsRef.current
        ? { baseline: chatServerDigestsRef.current, remote: remoteDigests }
        : undefined,
    );
    if (reconciled.status === "conflict") {
      if (recoveringFromDamagedSource) {
        chatBaselineFingerprintsRef.current = {};
        chatServerDigestsRef.current = undefined;
        chatServerMetadataShapesRef.current = undefined;
      }
      chatStorageRecoveryBlockedRef.current = false;
      markChatStorageConflict(reconciled.conflictIds);
      return { status: "conflict", chats: chatsRef.current, shouldPersist: false };
    }
    const remoteFingerprints = reconciled.baselineFingerprints;
    Object.assign(chatOrdersRef.current, payload.itemOrders);
    const localById = new Map(localChats.map((chat) => [chat.id, chat]));
    const withLiveStreams = reconciled.chats.map((chat) => restoreLiveChatStreams(chat, localById.get(chat.id)));
    const restoredChats = restoreLocalChatInputs(withLiveStreams, localInputs, chatDeletedIdsRef.current);
    preserveInterruptedCompactionBaselines(remoteFingerprints, interruptedCompactions);
    const needsSave = restoredChats.filter((chat) => !chatStorageValuesEqual(projectDurableChatFingerprint(chat), remoteFingerprints[chat.id]));
    chatBaselineFingerprintsRef.current = remoteFingerprints;
    loadedChatSourcesRef.current = payload.loadedSources;
    chatServerDigestsRef.current = remoteDigests;
    chatServerMetadataShapesRef.current = remoteShapes;
    chatsRef.current = restoredChats;
    setChats(restoredChats);
    for (const chat of restoredChats) trimOwner(chat.id, visibleIdRef.current === chat.id);
    chatPersistenceBlockedRef.current = false;
    chatStorageRecoveryBlockedRef.current = false;
    chatStorageConflictRef.current = false;
    setChatPersistenceBlocked(false);
    setChatRecoveries(recoveries);
    // A merge can rediscover a dirty owner without making a new local edit.
    for (const chat of needsSave) trackChatForSave(chat.id);
    if (recoveringFromDamagedSource && !dirtyOwnersRef.current.size) refreshChatStorageError();
    return {
      status: "ready",
      chats: restoredChats,
      shouldPersist: needsSave.length > 0,
    };
  }

  // Prepare one immutable request at a time. Only the request and its prunable
  // ACK owner survive the network wait; the comparison inputs belong to this call.
  async function prepareChatSave(chatId: string, saveVersion: number): Promise<void> {
    const ownerChat = getChatById(chatId);
    const chat = ownerChat && filterPersistableChats([ownerChat])[0];
    if (!chat) return;
    const baseline = chatBaselineFingerprintsRef.current;
    const digests = chatServerDigestsRef.current ??= {};
    const shapes = chatServerMetadataShapesRef.current ??= {};
    const previous = baseline[chat.id];
    if (chatStorageValuesEqual(chat, previous)) return;
    const owner = catalogRef.current.find((entry) => entry.id === chat.id);
    const projectPath = owner?.sourceProjectPath ?? previous?.projectPath ?? chat.projectPath;
    const branch = branchWrites.current.get(chat.id);
    const acknowledgedOrder = chatOrdersRef.current[chat.id];
    let effectiveBaseline = previous;
    if (previous && acknowledgedOrder && !branch?.restoreBranch) {
      // A late delivery may update a row evicted after its previous ACK.
      // Compare only those known IDs against the same acknowledged revision.
      const localIds = new Set(previous.items.map(item => item.id));
      const missing = new Set(chat.items.filter(item => !localIds.has(item.id)).map(item => item.id));
      const ownerItems = acknowledgedOrder.filter(id => missing.has(id));
      if (ownerItems.length) {
        const response = await fetchChatRecord(endpoint, chat.id, projectPath, { owner: true, ownerItems });
        if (endpointRef.current !== endpoint || !chatRestoreMountedRef.current) return;
        if (response.chatDigests?.[chat.id] !== digests[chat.id])
          throw new ApiError("Chat changed while reloading a released row.", 409, { code: "chat_patch_base_changed" });
        const record = normalizeStoredChatSnapshot(response.chats, [], true).chats[0];
        const originals = record && filterPersistableChats([record])[0];
        const byId = new Map([...previous.items, ...(originals?.items.filter(item => missing.has(item.id)) ?? [])].map(item => [item.id, item]));
        effectiveBaseline = shareChatSnapshot(previous, { ...previous, items: acknowledgedOrder.flatMap(id => byId.get(id) ?? []) }) as ChatThread;
      }
    }
    const patch = buildChatStoragePatches([chat], { [chat.id]: effectiveBaseline }, digests, shapes, chatOrdersRef.current)?.[chat.id];
    if (branch && patch) {
      const known = new Set(chatOrdersRef.current[chat.id]);
      if (!branch.restoreBranch) patch.itemOrder = patch.itemOrder.filter(id => branch.prefix.has(id) || !known.has(id));
      else for (const id of Object.keys(patch.newItems)) {
        if (known.has(id)) delete patch.newItems[id]; // Pre-dispatch save failed; the old row is still on disk.
      }
    }
    const submitted = patch && effectiveBaseline
      ? buildChatStorageAcknowledgedBaseline(effectiveBaseline, chat, patch)
      : shareChatSnapshot(undefined, chat) as ChatThread;
    const request = { chatId: chat.id, projectPath, sourceRevisions: chatSourceRevisionsRef.current,
      ...(branch ? { branchEditId: branch.branchEditId, restoreBranch: branch.restoreBranch } : {}),
      ...(patch ? { chatPatch: patch, displayPatch: true } : { chat: submitted }) };
    pendingChatSaveRef.current = { endpoint, snapshot: [submitted], chatId: chat.id, acknowledgedBaseline: submitted, saveVersion,
      itemOrder: patch?.itemOrder ?? chat.items.map(item => item.id),
      request, saveId: globalThis.crypto.randomUUID() };
  }

  async function prepareChatOwnerSave(chatId: string, saveVersion: number): Promise<void> {
    if (!chatDeletedIdsRef.current.has(chatId)) {
      await prepareChatSave(chatId, saveVersion);
      return;
    }
    const owner = catalogRef.current.find((entry) => entry.id === chatId);
    const projectPath = owner?.sourceProjectPath ?? chatBaselineFingerprintsRef.current[chatId]?.projectPath;
    if (projectPath === undefined) {
      return;
    }
    const request = { chatId, projectPath, sourceRevisions: chatSourceRevisionsRef.current, delete: true as const };
    pendingChatSaveRef.current = { endpoint, snapshot: [], chatId, deleted: true, saveVersion,
      request, saveId: globalThis.crypto.randomUUID() };
  }

  async function settlePendingChatSave(clearDirty = true): Promise<void> {
    const pending = pendingChatSaveRef.current;
    if (!pending || pending.endpoint !== endpoint) return;
    const previousUnattributedError = unattributedChatSaveErrorRef.current;
    let result: ChatSaveReceipt;
    try {
      result = await saveChatRecord(pending.endpoint, pending.request, pending.saveId);
      if (result.ok !== true) throw new ApiError("Chat storage did not acknowledge the save.", 0);
    } catch (cause) {
      if (pendingChatSaveRef.current === pending && pending.endpoint === endpointRef.current) {
        if (!(cause instanceof ApiError) || cause.status !== 0) pendingChatSaveRef.current = null;
        if (!(cause instanceof ApiError) || cause.status !== 409) {
          recordChatSaveFailure(pending.chatId, pending.saveVersion, cause, pending);
        }
      }
      throw cause;
    }
    if (pendingChatSaveRef.current !== pending || endpointRef.current !== pending.endpoint || !chatRestoreMountedRef.current) return;
    pendingChatSaveRef.current = null;
    const { snapshot, chatId, deleted, request } = pending;
    const branch = branchWrites.current.get(chatId);
    if (branch && request.branchEditId === branch.branchEditId && request.restoreBranch === branch.restoreBranch) {
      branchWrites.current.delete(chatId);
    }
    delete loadedChatSourcesRef.current[chatId];
    const digests = chatServerDigestsRef.current ??= {};
    const shapes = chatServerMetadataShapesRef.current ??= {};
    const baseline = chatBaselineFingerprintsRef.current;
    if (result.sourceRevisions) mergeSourceRevisions(result.sourceRevisions);
    if (deleted) {
      delete baseline[chatId];
      delete chatOrdersRef.current[chatId];
      branchWrites.current.delete(chatId);
      delete digests[chatId];
      delete shapes[chatId];
      chatDeletedIdsRef.current.delete(chatId);
      catalogRef.current = catalogRef.current.filter((entry) => entry.id !== chatId);
      setCatalog(catalogRef.current);
      completeChatSave(chatId, pending.saveVersion, clearDirty, previousUnattributedError);
      return;
    }
    const savedDigests = chatDigestsFromPayload(result.chatDigests, snapshot);
    const savedShapes = chatMetadataShapesFromPayload(result.chatMetadataShapes, snapshot);
    if (savedDigests === undefined) {
      throw new Error("Chat storage acknowledgement omitted chat version metadata after it was established.");
    }
    if (savedShapes === undefined) {
      throw new Error("Chat storage acknowledgement omitted chat metadata shape after it was established.");
    }
    Object.assign(digests, savedDigests);
    Object.assign(shapes, savedShapes);
    if (pending.itemOrder) chatOrdersRef.current[chatId] = pending.itemOrder;
    const chat = snapshot[0];
    const acknowledged = pending.acknowledgedBaseline
      ?? snapshotChatFingerprints(snapshot, projectDurableChatFingerprint)[chatId] as ChatThread | undefined;
    const refs = result.chatRecoveryRefs?.[chatId];
    if (acknowledged) baseline[chatId] = refs
      ? shareChatSnapshot(acknowledged, projectAcknowledgedColdRecovery(acknowledged, undefined, refs)) as ChatThread
      : acknowledged;
    if (chat && refs) {
      const live = chatsRef.current.find(candidate => candidate.id === chatId);
      if (live) {
        const projected = projectAcknowledgedColdRecovery(live, chat, refs);
        if (live !== projected) {
          const next = chatsRef.current.map(candidate => candidate === live ? projected : candidate);
          chatsRef.current = next;
          setChats(next);
        }
      }
    }
    if (result.chatDisplayItems?.length && baseline[chatId]) {
      const replacements = new Map(result.chatDisplayItems.map(item => [item.id, normalizeAgentItemTimeline(item)]));
      const before = new Map(chat.items.map(item => [item.id, item]));
      const install = (target: ChatThread, guarded: boolean) => ({ ...target, items: target.items.map(item => {
        const replacement = replacements.get(item.id);
        if (!replacement) return item;
        const sent = before.get(item.id);
        return !guarded || sent && (chatStorageValuesEqual(sent, item)
          || chatStorageValuesEqual(withoutColdRecovery(sent), item)) ? replacement : item;
      }) });
      const prior = baseline[chatId]!;
      baseline[chatId] = shareChatSnapshot(prior, install(prior, false)) as ChatThread;
      chatsRef.current = chatsRef.current.map(row => row.id === chatId ? install(row, true) : row);
      setChats(chatsRef.current);
    }
    const owner = catalogRef.current.find((entry) => entry.id === chatId);
    const source = result.sourceRevisions?.find(row => row.scope === "project" && row.projectPath === chat.projectPath)
      ?? result.sourceRevisions?.find(row => row.scope === "app");
    if (source || owner) {
      const { id, sessionId, title, projectPath, projectType, pinned, archived, isTestChat, createdAt, updatedAt, lastViewedAt } = chat;
      const entry = { id, sessionId, title, projectPath, projectType, pinned, archived, isTestChat, createdAt, updatedAt, lastViewedAt,
        sourceProjectPath: source?.projectPath ?? (source ? "" : owner!.sourceProjectPath),
        sourceStoreId: source?.storeId ?? owner!.sourceStoreId };
      catalogRef.current = owner ? catalogRef.current.map(row => row === owner ? entry : row) : [...catalogRef.current, entry];
      setCatalog(catalogRef.current);
    }
    trimOwner(chatId, visibleIdRef.current === chatId);
    completeChatSave(chatId, pending.saveVersion, clearDirty, previousUnattributedError);
    void acknowledgeLocalChatInputs(endpoint, snapshot).catch(() => undefined);
  }

  async function settlePendingChatSaveBeforeRead(): Promise<void> {
    try {
      await settlePendingChatSave();
    } catch (cause) {
      // A definite conflict is handled by the authoritative read and merge.
      if (!(cause instanceof ApiError) || cause.status !== 409) throw cause;
    }
  }

  async function saveWithOneReconcileRetryWithinStorageOperation(
    chatIds: string[],
    clearDirty: boolean,
    retryRejected = false,
  ): Promise<void> {
    if (chatPersistenceBlockedRef.current) throw new Error(t("chat.sessionSaveBlocked"));
    let failure: unknown;
    const targetIds = new Set(chatIds);
    const pendingOwner = pendingChatSaveRef.current?.endpoint === endpoint ? pendingChatSaveRef.current.chatId : undefined;
    const owners = new Set(pendingOwner ? [pendingOwner, ...targetIds] : targetIds);
    for (const chatId of owners) {
      const rejection = unchangedChatSaveFailure(chatId);
      if (rejection && !retryRejected) {
        if (targetIds.has(chatId)) failure ??= rejection.cause;
        continue;
      }
      try {
        await saveChatOwnerWithReconcileRetry(chatId, clearDirty);
      } catch (cause) {
        if (targetIds.has(chatId)) failure ??= cause;
        // An uncertain write retains its exact request and still owns the queue.
        if (pendingChatSaveRef.current?.endpoint === endpoint || chatPersistenceBlockedRef.current) {
          throw failure ?? cause;
        }
      }
    }
    if (failure !== undefined) throw failure;
    refreshChatStorageError();
  }

  async function saveChatOwnerWithReconcileRetry(chatId: string, clearDirty: boolean): Promise<void> {
    for (let attempt = 0; attempt < 2; attempt += 1) {
      const version = dirtyOwnersRef.current.get(chatId) ?? chatsSaveVersionRef.current;
      let submitted = pendingChatSaveRef.current?.endpoint === endpoint ? pendingChatSaveRef.current : undefined;
      try {
        if (submitted) await settlePendingChatSave(clearDirty);
        await prepareChatOwnerSave(chatId, version);
        submitted = pendingChatSaveRef.current?.endpoint === endpoint ? pendingChatSaveRef.current : undefined;
        if (submitted) {
          await settlePendingChatSave(clearDirty);
        } else {
          const owner = getChatById(chatId);
          const baseline = chatBaselineFingerprintsRef.current[chatId];
          if (chatDeletedIdsRef.current.delete(chatId) || !chatSaveFailuresRef.current.has(chatId) || (owner && baseline
            && chatStorageValuesEqual(projectDurableChatFingerprint(owner), baseline))) {
            completeChatSave(chatId, version, clearDirty);
          } else {
            throw chatSaveFailuresRef.current.get(chatId)!.cause;
          }
        }
        return;
      } catch (cause) {
        const conflict = cause instanceof ApiError && cause.status === 409;
        if (attempt === 0 && conflict) {
          const payload = await fetchLoadedChatSnapshot(collectChatStorageProjectPaths());
          const outcome = await reconcileFetchedChatStorage(payload);
          if (outcome.status === "ready") continue;
        }
        if (chatSaveFailuresRef.current.get(chatId)?.cause !== cause) {
          recordChatSaveFailure(chatId, submitted?.saveVersion ?? version, cause, submitted);
        }
        throw cause;
      }
    }
  }

  useEffect(() => {
    if (!runtimeConnected || !projectPrefsReady) {
      return;
    }
    const restoreProjectPaths = collectChatStorageProjectPaths();
    const restorePathKey = restoreProjectPaths.map((path) => normalizeProjectPathKey(path)).sort().join("\n");
    const restoreRequestKey = `${endpoint}\n${restorePathKey}`;
    if (chatsLoadedRef.current && restoredChatRequestKeyRef.current === restoreRequestKey) {
      return;
    }
    if (chatRestoreInFlightKeysRef.current.has(restoreRequestKey)) {
      chatRestoreIntentKeyRef.current = restoreRequestKey;
      restoredChatRequestKeyRef.current = restoreRequestKey;
      return;
    }
    chatRestoreIntentKeyRef.current = restoreRequestKey;
    chatRestoreInFlightKeysRef.current.add(restoreRequestKey);
    chatsLoadedRef.current = false;
    setChatStorageLoadSucceeded(false);
    setChatStorageReady(false);
    restoredChatRequestKeyRef.current = restoreRequestKey;
    const isCurrentRestore = () => (
      chatRestoreMountedRef.current && chatRestoreIntentKeyRef.current === restoreRequestKey
    );
    void (async () => {
      try {
        const outcome = await enqueueChatStorageOperation(async () => {
          if (!isCurrentRestore()) {
            return { status: "cancelled", chats: chatsRef.current, shouldPersist: false } satisfies ChatStorageLoadOutcome;
          }
          await settlePendingChatSaveBeforeRead();
          const payload = await fetchLoadedChatSnapshot(restoreProjectPaths, isCurrentRestore);
          return reconcileFetchedChatStorage(
            payload,
            () => isCurrentRestore(),
          );
        }, "restore");
        if (!isCurrentRestore() || outcome.status === "cancelled") {
          return;
        }
        chatsLoadedRef.current = true;
        setChatStorageLoadSucceeded(true);
        void Promise.allSettled(pendingChatIdsRef.current.map(loadChatOwner)).then(() => {
          if (isCurrentRestore()) setChatStorageReady(true);
        });
        if (outcome.chats.length > 0) {
          const initialSaveVersion = chatsSaveVersionRef.current;
          if (outcome.shouldPersist && !chatPersistenceBlockedRef.current) {
            if (chatTimestampCacheTimerRef.current) {
              window.clearTimeout(chatTimestampCacheTimerRef.current);
            }
            chatTimestampCacheTimerRef.current = window.setTimeout(() => {
              chatTimestampCacheTimerRef.current = null;
              if (chatsSaveVersionRef.current !== initialSaveVersion) {
                return;
              }
              void enqueueChatSave(false)
                .catch((cause) => setChatSaveError(cause, t("chat.saveUnavailable")));
            }, 3000);
          }
        }
      } catch {
        if (!isCurrentRestore()) {
          return;
        }
        chatsLoadedRef.current = false;
        restoredChatRequestKeyRef.current = "";
        setError(t("chat.sessionRestoreFailed"));
        // Durable follow-up recovery is independent from transcript fetch and
        // must still run when the chat snapshot endpoint is unavailable.
        setChatStorageReady(true);
      } finally {
        chatRestoreInFlightKeysRef.current.delete(restoreRequestKey);
      }
    })();
  }, [runtimeConnected, endpoint, projectPaths, customProjectPaths, projectPrefsReady, activeProjectPath, setError, t]);

  const reloadChatStorageState = useCallback(async (retryRejected = false): Promise<boolean> => {
    if (!runtimeConnected || !projectPrefsReady) {
      return false;
    }
    try {
      const reloaded = await enqueueChatStorageOperation(async () => {
        await settlePendingChatSaveBeforeRead();
        const payload = await fetchLoadedChatSnapshot(collectChatStorageProjectPaths());
        const outcome = await reconcileFetchedChatStorage(payload);
        if (outcome.status !== "ready") {
          return false;
        }
        if (dirtyOwnersRef.current.size) await saveWithOneReconcileRetryWithinStorageOperation(
          [...dirtyOwnersRef.current.keys()], true, retryRejected,
        );
        return true;
      }, "reload");
      if (reloaded) {
        if (retryRejected) unattributedChatSaveErrorRef.current = null;
        refreshChatStorageError();
      }
      return reloaded;
    } catch (cause) {
      setChatSaveError(cause, t("chat.saveUnavailable"));
      throw cause;
    }
  }, [activeProjectPath, customProjectPaths, endpoint, projectPaths, projectPrefsReady, runtimeConnected, t]);

  function retryChatStorage(): Promise<boolean> {
    if (chatStorageRetryRef.current) return chatStorageRetryRef.current;
    if (!runtimeConnected || !projectPrefsReady) {
      setChatStorageRetryUnavailable(true);
      return Promise.resolve(false);
    }
    setChatStorageRetryUnavailable(false);
    setRetryingChatStorage(true);
    const retry = reloadChatStorageState(true).finally(() => {
      chatStorageRetryRef.current = null;
      setRetryingChatStorage(false);
    });
    chatStorageRetryRef.current = retry;
    return retry;
  }

  const externalReloadRef = useRef(reloadChatStorageState);
  externalReloadRef.current = reloadChatStorageState;
  const externalReloadTimerRef = useRef<number | null>(null);
  const externalReloadActiveRef = useRef(false);
  const externalReloadInFlightRef = useRef(false);
  const externalReloadPendingRef = useRef(false);
  useEffect(() => {
    externalReloadActiveRef.current = runtimeConnected && projectPrefsReady;
    return () => {
      externalReloadActiveRef.current = false;
      if (externalReloadTimerRef.current !== null) {
        window.clearTimeout(externalReloadTimerRef.current);
        externalReloadTimerRef.current = null;
      }
      externalReloadPendingRef.current = false;
    };
  }, [endpoint, runtimeConnected, projectPrefsReady]);

  const notifyChatStorageChanged = useCallback((originId?: string) => {
    if (originId && originId === chatStorageOriginId()) return;
    if (!externalReloadActiveRef.current) return;
    if (externalReloadTimerRef.current !== null) window.clearTimeout(externalReloadTimerRef.current);
    const reload = () => {
      if (!externalReloadActiveRef.current) return;
      if (externalReloadInFlightRef.current) {
        externalReloadPendingRef.current = true;
        return;
      }
      externalReloadPendingRef.current = false;
      externalReloadInFlightRef.current = true;
      void externalReloadRef.current().catch(() => undefined).finally(() => {
        externalReloadInFlightRef.current = false;
        if (!externalReloadActiveRef.current || !externalReloadPendingRef.current || externalReloadTimerRef.current !== null) {
          return;
        }
        externalReloadPendingRef.current = false;
        externalReloadTimerRef.current = window.setTimeout(() => {
          externalReloadTimerRef.current = null;
          reload();
        }, 150);
      });
    };
    externalReloadTimerRef.current = window.setTimeout(() => {
      externalReloadTimerRef.current = null;
      reload();
    }, 150);
  }, []);

  const resolveChatStorageConflict = useCallback(async (): Promise<boolean> => {
    if (!runtimeConnected || !projectPrefsReady) {
      return false;
    }
    setResolvingChatStorageConflict(true);
    try {
      return await enqueueChatStorageOperation(async () => {
        const payload = await fetchLoadedChatSnapshot(collectChatStorageProjectPaths());
        if (payload.writeBlocked === true || (payload.recoveries || []).length > 0) {
          await reconcileFetchedChatStorage(payload);
          return false;
        }
        const sourceRevisions = sourceRevisionsFromPayload(payload.sources);
        const { chats: remoteChats } = normalizeStoredChatSnapshot(payload.chats);
        const remoteDigests = chatDigestsFromPayload(payload.chatDigests, remoteChats);
        const remoteShapes = chatMetadataShapesFromPayload(payload.chatMetadataShapes, remoteChats);
        if (chatServerDigestsRef.current !== undefined && remoteDigests === undefined) {
          throw new Error("Chat storage response omitted chat version metadata after it was established.");
        }
        if ((chatServerDigestsRef.current !== undefined || remoteDigests !== undefined) && remoteShapes === undefined) {
          throw new Error("Chat storage response omitted chat metadata shape after it was established.");
        }
        const localCopyIds = new Map<string, string>();
        const resolved = preserveConflictingChatCopies(
          chatBaselineFingerprintsRef.current,
          chatsRef.current,
          remoteChats,
          (chat, index) => {
            const suffix = globalThis.crypto?.randomUUID?.() || `${Date.now()}-${index}`;
            const id = `chat-recovered-${suffix}`;
            localCopyIds.set(chat.id, id);
            const now = new Date().toISOString();
            const copyLabel = t("chat.concurrentConflictLocalCopy");
            return {
              ...chat,
              id,
              sessionId: "",
              title: chat.title ? `${chat.title} — ${copyLabel}` : copyLabel,
              pinned: false,
              archived: false,
              revision: 0,
              createdAt: now,
              updatedAt: now,
            };
          },
          projectDurableChatFingerprint,
          chatServerDigestsRef.current && remoteDigests
            ? { baseline: chatServerDigestsRef.current, remote: remoteDigests }
            : undefined,
        );
        // The copy is a new durable chat, so materialize omitted history for
        // this explicit recovery operation only. An ordinary patch continues
        // to address just the sparse owner.
        for (const [sourceId, copyId] of localCopyIds) {
          const copyIndex = resolved.chats.findIndex(row => row.id === copyId);
          const full = await readContextChat(sourceId);
          if (full && copyIndex >= 0) resolved.chats[copyIndex] = { ...full, ...resolved.chats[copyIndex],
            items: full.items, attachmentPayloads: full.attachmentPayloads };
        }
        chatSourceRevisionsRef.current = sourceRevisions;
        Object.assign(chatOrdersRef.current, payload.itemOrders);
        chatBaselineFingerprintsRef.current = snapshotChatFingerprints(remoteChats, projectDurableChatFingerprint);
        loadedChatSourcesRef.current = payload.loadedSources;
        chatServerDigestsRef.current = remoteDigests;
        chatServerMetadataShapesRef.current = remoteShapes;
        chatsRef.current = resolved.chats;
        setChats(resolved.chats);
        setActiveChatId((current) => localCopyIds.get(current) || current);
        // Keep the visible recovery marker until the conflict-preserving CAS
        // write succeeds. Internally unblock only this serialized write.
        chatPersistenceBlockedRef.current = false;
        for (const chat of resolved.chats) trackChatForSave(chat.id);
        try {
          await saveWithOneReconcileRetryWithinStorageOperation(resolved.chats.map(chat => chat.id), true, true);
        } catch (cause) {
          chatPersistenceBlockedRef.current = true;
          setChatPersistenceBlocked(true);
          throw cause;
        }
        chatStorageRecoveryBlockedRef.current = false;
        setChatPersistenceBlocked(false);
        setChatRecoveries([]);
        chatStorageConflictRef.current = false;
        refreshChatStorageError();
        return true;
      }, "conflict-resolution");
    } finally {
      setResolvingChatStorageConflict(false);
    }
  }, [activeProjectPath, customProjectPaths, endpoint, projectPaths, projectPrefsReady, runtimeConnected, t]);

  useEffect(() => {
    if (!runtimeConnected) return;
    // A stream of renders must not postpone saving until the chat becomes idle.
    const timer = window.setInterval(() => {
      if (!chatsLoadedRef.current || chatPersistenceBlockedRef.current
        || ![...dirtyOwnersRef.current.keys()].some(chatId => !unchangedChatSaveFailure(chatId))) return;
      enqueueDebouncedChatSave();
    }, 800);
    return () => window.clearInterval(timer);
  }, [runtimeConnected, endpoint]);

  function trackChatForSave(chatId: string, version = chatsSaveVersionRef.current) {
    if (!dirtyOwnersRef.current.has(chatId)) dirtyOwnersRef.current.set(chatId, version);
  }

  function markChatsDirty(chatId: string) {
    dirtyOwnersRef.current.set(chatId, ++chatsSaveVersionRef.current);
  }

  /**
   * Whole-chat persistence is serialized so an older request can never finish
   * after (and overwrite) a newer snapshot. Callers that need a durable owner
   * or handoff boundary can await persistChatsNow instead of relying on the
   * normal debounce.
   */
  function enqueueChatSave(clearDirty: boolean, chatId?: string): Promise<void> {
    // A queued snapshot must never be paired with source revisions refreshed by
    // an earlier operation. Re-sample both the chat state and its generation
    // only when this operation reaches the head of the storage queue.
    return enqueueChatStorageOperation(() => saveWithOneReconcileRetryWithinStorageOperation(
      chatId ? [chatId] : [...dirtyOwnersRef.current.keys()], clearDirty,
    ), "save");
  }

  function persistChatsNow(chatId?: string): Promise<void> {
    return enqueueChatSave(true, chatId);
  }

  function reportChatSaveError(cause: unknown) {
    setChatSaveError(cause, t("chat.saveUnavailable"));
  }

  function enqueueDebouncedChatSave(): void {
    if (chatsAutosavePendingRef.current) {
      chatsAutosaveRerunRequestedRef.current = true;
      return;
    }
    chatsAutosaveRerunRequestedRef.current = false;
    const pending = enqueueChatSave(true);
    chatsAutosavePendingRef.current = pending;
    void pending.then(() => {
      finishAutosave(pending, true);
    }, (cause) => {
      setChatSaveError(cause, t("chat.saveUnavailable"));
      finishAutosave(pending, false);
    });
  }

  function finishAutosave(pending: Promise<void>, succeeded: boolean): void {
    if (chatsAutosavePendingRef.current !== pending) return;
    chatsAutosavePendingRef.current = null;
    const rerun = chatsAutosaveRerunRequestedRef.current;
    chatsAutosaveRerunRequestedRef.current = false;
    if (!succeeded || !rerun || !dirtyOwnersRef.current.size || !runtimeConnected || chatPersistenceBlockedRef.current) return;
    // Changes received during a slow save need one latest snapshot. Debounced
    // autosaves never accumulate one stale FIFO operation per render.
    queueMicrotask(() => enqueueDebouncedChatSave());
  }

  function touchChat(chat: ChatThread, timestamp = new Date().toISOString()): ChatThread {
    return { ...chat, createdAt: chat.createdAt || timestamp, updatedAt: timestamp };
  }

  function updateChat(chatId: string, updater: (chat: ChatThread) => ChatThread): boolean {
    return updateChatIfRevision(chatId, undefined, updater);
  }

  /**
   * Apply one chat mutation only when the caller still owns the observed
   * revision. Long-running work (context compaction, delivery materialization,
   * approvals) must use this instead of committing an old snapshot over a
   * newer chat.
   */
  function updateChatIfRevision(
    chatId: string,
    expectedRevision: number | undefined,
    updater: (chat: ChatThread) => ChatThread,
  ): boolean {
    let changed = false;
    const next = chatsRef.current.map((chat) => {
      if (chat.id !== chatId) {
        return chat;
      }
      const baseline = chatBaselineFingerprintsRef.current[chatId];
      const order = chatOrdersRef.current[chatId];
      const pageChat = historyRef.current.chat;
      const visible = pageChat?.id === chatId ? pageChat : undefined;
      const held = new Set([...chat.items, ...(baseline?.items ?? [])].map(item => item.id));
      const onPage = order && baseline && visible
        ? new Map(visible.items.filter(item => !held.has(item.id)).map(item => [item.id, item])) : undefined;
      const revisioned = applyRevisionedChatUpdate(chat, expectedRevision, (previous) => {
        const live = materializeLiveTurns(previous);
        if (!order || !baseline || !onPage?.size) {
          const next = updater(live);
          return next === live ? previous : next;
        }
        const lookup = new Map([...onPage, ...live.items.map(item => [item.id, item] as const)]);
        for (const item of onPage.values()) {
          if (!pageOriginals.current.has(item)) pageOriginals.current.set(item, snapshotChatValue(item) as ConversationItem);
        }
        const working = { ...live, items: completeChatItemOrder(order, baseline.items, live.items)
          .flatMap(id => lookup.get(id) ?? []) };
        const updated = updater(working);
        // Attach baselines only for displayed rows actually changed/removed.
        const after = new Map(updated.items.map(item => [item.id, item]));
        const changed = [...onPage.values()].map(item => pageOriginals.current.get(item)!)
          .filter(item => !chatStorageValuesEqual(after.get(item.id), item));
        if (updated === working && !changed.length) return previous;
        const changedIds = new Set(changed.map(item => item.id));
        if (changed.length) {
          const original = new Map([...baseline.items, ...changed].map(item => [item.id, item]));
          chatBaselineFingerprintsRef.current[chatId] = shareChatSnapshot(baseline, { ...baseline,
            items: order.flatMap(id => original.get(id) ?? []) }) as ChatThread;
        }
        return { ...updated, items: updated.items.filter(item => !onPage.has(item.id) || changedIds.has(item.id)) };
      });
      if (!revisioned.applied) {
        return chat;
      }
      const updated = revisioned.chat;
      const items = stripSupersededStreamingItems(updated.items);
      changed = true;
      const cached = cacheChatContextUsageFast({
        ...(items === updated.items ? updated : { ...updated, items }),
      });
      return order && !cached.contextUsageCache && updated.contextUsageCache
        ? { ...cached, contextUsageCache: updated.contextUsageCache } : cached;
    });
    if (!changed) {
      return false;
    }
    markChatsDirty(chatId);
    chatsRef.current = next;
    setChats(next);
    return true;
  }

  function appendToChat(chatId: string, item: ConversationItem) {
    updateChat(chatId, (chat) => touchChat({ ...chat, items: [...chat.items, item] }));
  }

  function makeDraftChat(id: string, projectPath: string, projectType: ProjectType) {
    const now = new Date().toISOString();
    const created: ChatThread = { id, sessionId: "", title: "", projectPath, projectType, createdAt: now, updatedAt: now, revision: 0, items: [] };
    chatsRef.current = [created, ...chatsRef.current];
    setChats(chatsRef.current);
    return created;
  }

  function createLinkedDraft(projectPath: string, projectType: ProjectType) {
    const draft = makeDraftChat(`chat-${crypto.randomUUID()}`, projectPath, projectType);
    openChat(draft);
    return draft.id;
  }

  function ensureActiveChat(): string {
    const existing = getChatById(activeChatId);
    if (existing) return existing.id;
    const draft = makeDraftChat(`chat-${Date.now()}`, activeProjectPath, activeProjectType || (activeProjectPath ? "unity" : "general"));
    markChatsDirty(draft.id);
    setActiveChatId(draft.id);
    return draft.id;
  }

  function getChatById(chatId: string) {
    return chatsRef.current.find((chat) => chat.id === chatId);
  }

  async function readReleasedChatItems(chatId: string, itemIds: string[]): Promise<ConversationItem[]> {
    const chat = getChatById(chatId);
    const order = chatOrdersRef.current[chatId];
    if (!chat || !order) return [];
    const owned = new Set(chat.items.map(item => item.id));
    const acknowledged = new Set(order);
    const released = itemIds.filter(id => acknowledged.has(id) && !owned.has(id));
    if (!released.length) return [];
    const owner = catalogRef.current.find(entry => entry.id === chatId);
    const record = await fetchChatRecord(endpoint, chatId, owner?.sourceProjectPath ?? chat.projectPath, { owner: true, ownerItems: released });
    if (endpointRef.current !== endpoint) return [];
    return normalizeStoredChatSnapshot(record.chats, [], true).chats[0]?.items ?? [];
  }

  function newConversation(projectPath?: string, projectType: ProjectType = projectPath ? "unity" : activeProjectType) {
    setActiveView("chat");
    if (projectPath !== undefined) {
      setActiveProjectPath(projectPath);
    }
    setActiveProjectType?.(projectType);
    setActiveChatId("");
    setError("");
  }

  function togglePinChat(chatId: string) {
    void loadChatOwner(chatId).then(() => updateChat(chatId, (chat) => ({ ...chat, pinned: !chat.pinned }))).catch(reportChatSaveError);
  }

  function toggleTestChat(chatId: string) {
    void loadChatOwner(chatId).then(() => updateChat(chatId, (chat) => ({ ...chat, isTestChat: !chat.isTestChat }))).catch(reportChatSaveError);
  }

  function startRenameChat(chat: ChatThread) {
    setRenamingChatId(chat.id);
    setRenameDraft(chat.title || "");
  }

  function commitRenameChat(cancel = false) {
    if (!cancel && renamingChatId) {
      const title = renameDraft.trim();
      if (title) {
        void loadChatOwner(renamingChatId).then(() => updateChat(renamingChatId, (chat) => ({ ...chat, title, titleSource: "manual" }))).catch(reportChatSaveError);
      }
    }
    setRenamingChatId("");
    setRenameDraft("");
  }

  async function deleteChatPermanently(chatId: string) {
    const removedSnapshot = getChatById(chatId);
    const removedEntry = catalogRef.current.find((entry) => entry.id === chatId);
    const removed = removedSnapshot ?? removedEntry;
    if (!removed || chatDeletedIdsRef.current.has(chatId)) return;
    const removedIndex = chatsRef.current.findIndex((chat) => chat.id === chatId);
    chatDeletedIdsRef.current.add(chatId);
    markChatsDirty(chatId);
    const next = chatsRef.current.filter((chat) => chat.id !== chatId);
    chatsRef.current = next;
    setChats(next);
    if (activeChatId === chatId) {
      setActiveChatId("");
    }
    setDeleteTargetId("");
    setChatMenu(null);
    // The backend's runtime sessions are keyed by the session id echoed from
    // the agent run (chat.sessionId), not by the client chat id. A chat that
    // never ran has no runtime session and no native history to discard.
    const runtimeSessionId = (removed.sessionId || "").trim();
    const deleteSaveVersion = chatsSaveVersionRef.current;
    let durableDeletionCommitted = false;
    try {
      // The user explicitly deleted this conversation. Discard its pending
      // local inputs first so a crash after server deletion cannot recreate it.
      await removeLocalChatInputs(endpoint, chatId).catch(() => undefined);
      try {
        await persistChatsNow(chatId);
      } catch (cause) {
        if (chatDeletedIdsRef.current.has(chatId)) throw cause;
        reportChatSaveError(cause);
      }
      durableDeletionCommitted = true;
      historyRef.current.forget(chatId);
      removeChatFromSidebarCache(chatId);
      await removeChatTranscriptCache(endpoint, chatId, removed.projectPath);
      if (runtimeSessionId && ![...chatsRef.current, ...catalogRef.current].some((chat) => chat.sessionId.trim() === runtimeSessionId)) {
        const result = await deleteChatPermanentlyApi(endpoint, runtimeSessionId);
        if (result.ok !== true) throw new ApiError("Runtime cleanup did not return success.", 0);
      }
    } catch (cause: unknown) {
      const rollbackUnchangedSave = chatsSaveVersionRef.current === deleteSaveVersion;
      if (!durableDeletionCommitted) {
        chatDeletedIdsRef.current.delete(chatId);
        const restored = [...chatsRef.current];
        if (removedSnapshot && removedIndex >= 0 && !restored.some((chat) => chat.id === chatId)) {
          restored.splice(Math.min(removedIndex, restored.length), 0, removedSnapshot);
        }
        chatsRef.current = restored;
        setChats(restored);
        markChatsDirty(chatId);
        const failure = chatSaveFailuresRef.current.get(chatId);
        if (rollbackUnchangedSave && failure?.version === deleteSaveVersion) failure.version = chatsSaveVersionRef.current;
      }
      if (durableDeletionCommitted) {
        setError(t("chat.deletePermanentlyPartialSuccess"));
      } else {
        setChatSaveError(cause, t("chat.deletePermanentlyFailed"));
      }
    }
  }

  function bindProject(projectPath: string, projectType: ProjectType = "unity") {
    setActiveProjectPath(projectPath);
    setActiveProjectType?.(projectType);
    if (activeChatId) {
      void loadChatOwner(activeChatId).then(() => updateChat(activeChatId, (chat) => ({ ...chat, projectPath, projectType }))).catch(reportChatSaveError);
    }
  }

  function newTemporaryChat() {
    setActiveView("chat");
    setActiveProjectPath("");
    setActiveProjectType?.("general");
    setError("");
    expandProjectGroup(TEMP_CHATS_COLLAPSE_KEY);
    setActiveChatId("");
  }

  async function archiveProjectChats(path: string, archived: boolean) {
    const key = normalizeProjectPathKey(path);
    if (!key) {
      return;
    }
    try {
      const affected = sidebarRef.current.filter((chat) => normalizeProjectPathKey(chat.projectPath) === key);
      await Promise.all(affected.map((chat) => loadChatOwner(chat.id)));
    } catch (cause) {
      reportChatSaveError(cause);
      return;
    }
    const next = chatsRef.current.map((chat) => {
      if (normalizeProjectPathKey(chat.projectPath) !== key || chat.archived === archived) return chat;
      markChatsDirty(chat.id);
      return { ...chat, archived };
    });
    chatsRef.current = next;
    setChats(next);
    if (archived && activeProjectPath && normalizeProjectPathKey(activeProjectPath) === key) {
      setActiveChatId("");
    }
  }

  async function recycleProjectWithChats(path: string, recycle: () => Promise<ProjectRecycleResult>, unregisterOnly = false) {
    return enqueueChatStorageOperation(async () => {
      // The queue drains in-flight writes. For unregister, leave remaining
      // edits pending until the missing project's chats have been cleared.
      if (!unregisterOnly && dirtyOwnersRef.current.size) {
        await saveWithOneReconcileRetryWithinStorageOperation([...dirtyOwnersRef.current.keys()], true);
      } else if (!unregisterOnly) {
        await settlePendingChatSave();
      }
      const result = await recycle();
      const keys = new Set([path, result.path].map(normalizeProjectPathKey));
      const removed = (entry: { projectPath?: string; sourceProjectPath?: string }) =>
        keys.has(normalizeProjectPathKey(entry.projectPath))
        || keys.has(normalizeProjectPathKey(entry.sourceProjectPath));
      const ids = new Set([
        ...chatsRef.current.filter(removed).map((chat) => chat.id),
        ...catalogRef.current.filter(removed).map((chat) => chat.id),
        ...sidebarCacheEntries.filter(removed).map((chat) => chat.id),
      ]);
      for (const [id, baseline] of Object.entries(chatBaselineFingerprintsRef.current)) {
        if (baseline && removed(baseline)) ids.add(id);
      }
      for (const id of ids) {
        delete chatBaselineFingerprintsRef.current[id];
        delete chatOrdersRef.current[id];
        branchWrites.current.delete(id);
        historyRef.current.forget(id);
        if (chatServerDigestsRef.current) delete chatServerDigestsRef.current[id];
        if (chatServerMetadataShapesRef.current) delete chatServerMetadataShapesRef.current[id];
        chatDeletedIdsRef.current.delete(id);
        completeChatSave(id, dirtyOwnersRef.current.get(id) ?? chatsSaveVersionRef.current, true);
      }
      const keep = (entry: { id: string }) => !ids.has(entry.id);
      chatsRef.current = chatsRef.current.filter(keep);
      catalogRef.current = catalogRef.current.filter(keep);
      pendingChatIdsRef.current = pendingChatIdsRef.current.filter((id) => !ids.has(id));
      chatSourceRevisionsRef.current = chatSourceRevisionsRef.current.filter(
        (source) => !keys.has(normalizeProjectPathKey(source.projectPath)),
      );
      if (result.sourceRevisions) mergeSourceRevisions(result.sourceRevisions);
      const pending = pendingChatSaveRef.current;
      if (pending && (ids.has(pending.chatId) || pending.snapshot.some(removed))) {
        pendingChatSaveRef.current = null;
      }
      setChats(chatsRef.current);
      setCatalog((current) => current?.filter(keep) ?? null);
      setSidebarCacheEntries((current) => current.filter(keep));
      const selected = selectedConversationRef.current;
      if (keys.has(normalizeProjectPathKey(selected.activeProjectPath)) || ids.has(selected.activeChatId)) {
        newConversation("", "general");
      }
      await Promise.allSettled([...ids].flatMap((id) => [
        removeLocalChatInputs(endpoint, id),
        removeChatTranscriptCache(endpoint, id, path),
      ]));
      return result;
    }, "recycle-project");
  }

  function openChat(chat: ChatThread) {
    setHistoryAnchor(undefined);
    setActiveView("chat");
    setActiveChatId(chat.id);
    setActiveProjectPath(chat.projectPath);
    setActiveProjectType?.(chat.projectType || (chat.projectPath ? "unity" : "general"));
    setChatMenu(null);
  }

  async function openPersistedChat(chatId: string, anchorItemId?: string) {
    let entry = catalogRef.current.find((candidate) => candidate.id === chatId);
    if (!entry) {
      await reloadChatStorageState();
      entry = catalogRef.current.find((candidate) => candidate.id === chatId);
    }
    if (!entry) return false;
    openChat(getChatById(chatId) ?? { ...entry, items: [] });
    if (anchorItemId) setHistoryAnchor({ chatId, itemId: anchorItemId });
    return true;
  }

  function selectProject(projectPath: string, projectType: ProjectType = "unity") {
    setActiveView("chat");
    setActiveProjectPath(projectPath);
    setActiveProjectType?.(projectType);
    const latest = sortChatsByPin(sidebarRef.current.filter((chat) => (
      normalizeProjectPathKey(chat.projectPath) === normalizeProjectPathKey(projectPath) && !chat.archived
    )))[0];
    setActiveChatId(latest ? latest.id : "");
  }

  return {
    chats,
    chatStorageReady,
    setChats,
    activeChat,
    displayChat,
    historyTimelinePageFor,
    activeChatPending,
    previewChat,
    activeChatId,
    setActiveChatId,
    chatMenu,
    setChatMenu,
    renamingChatId,
    renameDraft,
    setRenameDraft,
    deleteTargetId,
    setDeleteTargetId,
    chatSidebar,
    sidebarChats,
    loadChat: loadChatOwner,
    readContextChat,
    isStoredOwner: (chatId: string) => Boolean(chatOrdersRef.current[chatId]),
    markBranchWrite: (chatId: string, id: string, restore: boolean, prefix: Set<string>) =>
      branchWrites.current.set(chatId, { branchEditId: id, restoreBranch: restore, prefix }),
    loadOlderChatMessages: history.loadOlder,
    loadNewerChatMessages: history.loadNewer,
    chatHistoryPageCommit: history.pageCommit,
    hasNewerChatMessages: history.hasNewer,
    visibleActionIds: history.visibleActionIds,
    loadLatestChatMessages: history.loadLatest,
    rememberChatReadingAnchor: history.rememberAnchor,
    loadChatNavigationTurn: history.loadAround, previewChatNavigationTurn: history.previewAround, chatNavigationTurns: history.navigationTurns,
    hasOlderChatMessages: history.hasOlder,
    chatRecoveries,
    chatPersistenceBlocked,
    chatStorageError,
    resolvingChatStorageConflict,
    resolveChatStorageConflict,
    reloadChatStorageState,
    retryChatStorage,
    retryingChatStorage,
    chatStorageRetryUnavailable,
    notifyChatStorageChanged,
    markChatsDirty,
    touchChat,
    updateChat,
    updateChatIfRevision,
    appendToChat,
    ensureActiveChat,
    persistChatsNow,
    reportChatSaveError,
    getChatById,
    readReleasedChatItems,
    newConversation,
    togglePinChat,
    toggleTestChat,
    startRenameChat,
    commitRenameChat,
    deleteChatPermanently,
    bindProject,
    newTemporaryChat,
    archiveProjectChats,
    recycleProjectWithChats,
    openChat,
    openPersistedChat,
    createLinkedDraft,
    selectProject,
  };
}

function restoreLiveChatStreams(chat: ChatThread, local: ChatThread | undefined): ChatThread {
  if (!local || local === chat || local.sessionId !== chat.sessionId) return chat;
  const liveStreams = local.items.filter((item) => item.type === "streaming");
  if (!liveStreams.length) return chat;
  const items = [...chat.items];
  for (const stream of liveStreams) {
    if (items.some((item) => item.id === stream.id)) continue;
    // Keep a live response anchored to its preceding conversation item.
    // A foreground receipt may replace that anchor while an async run remains active.
    const anchor = local.items[local.items.indexOf(stream) - 1];
    const anchorIndex = anchor ? items.findIndex((item) => item.id === anchor.id) : -1;
    if (!anchor || anchorIndex >= 0) items.splice(anchorIndex + 1, 0, stream);
    else if (isExternalRuntimeStream(stream)) items.push(stream);
  }
  return { ...chat, items: stripSupersededStreamingItems(items) };
}

type LoadedChatStorageSnapshot = StoredChats<unknown> & {
  loadedSources: Record<string, ChatSourceRevision>;
  itemOrders?: Record<string, string[]>;
};

function useActiveOwnerOrder(chat: ChatThread | null, baseline: ChatThread | null, order?: string[]) {
  return useMemo(() => chat && baseline && order ? completeChatItemOrder(order, baseline.items, chat.items) : undefined,
    [chat, baseline, order]);
}

// Keep sidebar render snapshots outside the save/retry callbacks' closure.
function useSessionSidebar(
  owners: { current: ChatThread[] }, version: number, catalog: ChatCatalogEntry[] | null, fallback: ChatSidebarCacheEntry[],
  deleted: { current: Set<string> }, activeChatId: string, activeView: ActiveView, language: string,
) {
  const activityCache = useRef(new WeakMap<ChatThread, SidebarChatActivity | null>());
  type SidebarSnapshot = { sidebarChats: ChatThread[]; chatSidebar: ReturnType<typeof groupSidebarChats> & {
    times: Map<string, string>; activityByChat: Map<string, SidebarChatActivity> } };
  // React memo dependencies and effect cleanup frames otherwise own a second
  // body array after navigation. This slot holds only the current projection.
  const current = useRef<(SidebarSnapshot & { version: number; catalog: typeof catalog; fallback: typeof fallback;
    language: string; activeChatId: string; activeView: ActiveView })>();
  const previous = current.current;
  if (!previous || previous.version !== version || previous.catalog !== catalog || previous.fallback !== fallback
    || previous.language !== language || previous.activeChatId !== activeChatId || previous.activeView !== activeView) {
    const chats = owners.current;
    const loaded = new Set(chats.map(chat => chat.id));
    const sidebarChats = [...chats, ...(catalog ?? fallback).filter(row => !loaded.has(row.id) && !deleted.current.has(row.id))
      .map(row => ({ ...row, items: [] }))];
    const now = Date.now();
    const times = new Map<string, string>();
    const activityByChat = new Map<string, SidebarChatActivity>();
    for (const chat of sidebarChats) {
      times.set(chat.id, formatChatSidebarTime(chat, now, language));
      if (!activityCache.current.has(chat)) activityCache.current.set(chat, chatSidebarActivity(chat) || null);
      const activity = activityCache.current.get(chat);
      if (activity && !(activity === "completed" && activeView === "chat" && chat.id === activeChatId)) activityByChat.set(chat.id, activity);
    }
    current.current = { version, catalog, fallback, language, activeChatId, activeView, sidebarChats,
      chatSidebar: { ...groupSidebarChats(sidebarChats, normalizeProjectPathKey), times, activityByChat } };
  }
  useEffect(() => {
    if (catalog) saveChatSidebarCache(current.current!.sidebarChats, catalog);
  }, [version, catalog, fallback]);
  return current.current!;
}

// The display page owns the one warm tail and its leave timer. The save owner
// releases its duplicate as soon as the user leaves, keeping only pending work.
function useReleaseInactiveOwner(
  endpoint: string, visibleId: string, trim: { current: (id: string, keepTail: boolean) => void },
) {
  useEffect(() => {
    if (visibleId) return () => trim.current(visibleId, false);
  }, [endpoint, visibleId, trim]);
}

function ownsRuntimeWork(item: ConversationItem) {
  return item.type === "user" && (Boolean(item.queueEnvelope && item.queueStatus
    && !["cancelled", "delivered"].includes(item.queueStatus)) || item.queuedFrom === true && !item.queueStatus)
    || item.type === "agent" && (item.response.status === "pending_approval" || item.response.status === "waiting_for_user");
}

function mergeContextTimeline<T extends { id: string }>(server: T[], before: T[], after: T[]) {
  const rows = new Map([...server, ...after].map(event => [event.id, event]));
  return completeChatItemOrder(server.map(event => event.id), before, after).flatMap(id => rows.get(id) ?? []);
}

function filterOwnerAttachments(chat: ChatThread): ChatThread {
  const hashes = new Set(chat.items.flatMap(item => item.type === "user" || item.type === "question_answer"
    ? (item.attachments ?? []).map(attachment => attachment.payloadHash) : []));
  const vault = Object.entries(chat.attachmentPayloads ?? {}).filter(([hash]) => hashes.has(hash));
  return { ...chat, attachmentPayloads: vault.length ? Object.fromEntries(vault) : undefined };
}

function preserveInterruptedCompactionBaselines(
  baselines: ChatStorageBaseline, migrations: ReadonlyMap<string, NonNullable<ChatThread["compaction"]>>,
) {
  for (const [id, compaction] of migrations) {
    const baseline = baselines[id];
    if (baseline) baselines[id] = { ...baseline, compaction };
  }
}

function normalizeStoredChatSnapshot(values: unknown[], liveChats: ChatThread[] = [], partial = false) {
  const interruptedCompactions = new Map<string, NonNullable<ChatThread["compaction"]>>();
  const liveCompactions = new Map(liveChats.map((chat) => [chat.id, chat.compaction]));
  const chats = values.filter(isStoredChat).map((chat) => {
    // Storage notifications also read snapshots written by this live window.
    // Only cold restoration may classify its own active generation as abandoned;
    // the normal three-way merge still checks remote edits and revisions.
    const liveCompaction = liveCompactions.get(chat.id);
    const preserveActive = Boolean(liveCompaction?.generation
      && liveCompaction.generation === chat.compaction?.generation
      && liveCompaction.status === chat.compaction?.status
      && restoredCompactionRequiresPersistence(liveCompaction));
    const restoredCompactionWasInterrupted = !preserveActive && restoredCompactionRequiresPersistence(chat.compaction);
    const normalized: ChatThread = {
      id: chat.id,
      sessionId: typeof chat.sessionId === "string" ? chat.sessionId : "",
      title: typeof chat.title === "string" ? chat.title : "",
      titleSource: chat.titleSource === "auto" || chat.titleSource === "manual" ? chat.titleSource : undefined,
      isTestChat: chat.isTestChat === true ? true : undefined,
      projectPath: typeof chat.projectPath === "string" ? chat.projectPath : "",
      projectType: chat.projectType === "general" || chat.projectType === "unity"
        ? chat.projectType
        : (typeof chat.projectPath === "string" && chat.projectPath.trim() ? "unity" : "general"),
      createdAt: typeof chat.createdAt === "string" ? chat.createdAt : "",
      updatedAt: typeof chat.updatedAt === "string" ? chat.updatedAt : "",
      agentName: typeof chat.agentName === "string" ? chat.agentName : "",
      agentMode: resolveAgentMode(chat.agentMode, chat.planMode),
      subAgentRoute: normalizeSubAgentRoute(chat.subAgentRoute),
      planMode: chat.planMode === true,
      pinned: chat.pinned === true,
      archived: chat.archived === true,
      forkedFromChatId: typeof chat.forkedFromChatId === "string" ? chat.forkedFromChatId : undefined,
      forkSourceTitle: typeof chat.forkSourceTitle === "string" ? chat.forkSourceTitle : undefined,
      forkPointMessageId: typeof chat.forkPointMessageId === "string" ? chat.forkPointMessageId : undefined,
      forkPointSeq: Number.isInteger(chat.forkPointSeq) ? chat.forkPointSeq : undefined,
      forkInheritedItemCount: Number.isInteger(chat.forkInheritedItemCount) ? chat.forkInheritedItemCount : undefined,
      forkCheckpointId: typeof chat.forkCheckpointId === "string" ? chat.forkCheckpointId : undefined,
      forkDraft: typeof chat.forkDraft === "string" ? chat.forkDraft : undefined,
      revision: normalizeChatRevision(chat.revision),
      lastViewedAt: typeof chat.lastViewedAt === "string" ? chat.lastViewedAt : undefined,
      compaction: normalizeRestoredCompaction(chat.compaction, undefined, preserveActive),
      contextUsageCache: normalizeChatContextUsage(chat.contextUsageCache),
      attachmentPayloads: normalizeAttachmentPayloadVault(chat.attachmentPayloads),
      compactedAttachmentRefs: normalizeCompactedAttachmentReferences(chat.compactedAttachmentRefs),
      compactionRecoveryRefs: Array.isArray(chat.compactionRecoveryRefs)
        ? chat.compactionRecoveryRefs.filter((ref): ref is NonNullable<ChatThread["compactionRecoveryRefs"]>[number] => (
          Boolean(ref) && typeof ref === "object" && typeof ref.digest === "string"
          && typeof ref.chatId === "string" && typeof ref.itemId === "string"
        ))
        : undefined,
      items: normalizeGoalTriggerItems(stripTransientConversationItems(chat.items)).map(normalizeAgentItemTimeline),
    };
    // Missing display defaults, legacy timestamps and equivalent empty
    // attachment containers are presentation details of a read. An
    // interrupted durable compaction does require a recovery transition.
    if (restoredCompactionWasInterrupted && chat.compaction) interruptedCompactions.set(chat.id, chat.compaction);
    const timed = cacheChatTimestampsFast(normalized);
    return partial && timed.contextUsageCache ? timed : cacheChatContextUsageFast(timed);
  });
  return { chats, interruptedCompactions, shouldPersist: interruptedCompactions.size > 0 };
}
