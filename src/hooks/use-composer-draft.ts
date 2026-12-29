import { useCallback, useLayoutEffect, useReducer, useRef, useSyncExternalStore, type SetStateAction } from "react";
import type { ChatAttachment } from "../lib/chat-types";
import { normalizeProjectPathKey } from "../lib/project-path";

type DraftMessage = { input: string; attachments: ChatAttachment[]; unityCaptureRequested?: boolean };
type ReturnedDraft = DraftMessage & { draftId: string };
export type ComposerDraft = DraftMessage & { draftId?: string; waiting?: ReturnedDraft[] };
const PREFIX = "vrcforge_composer_draft:";
const chatScope = (chatId: string) => `chat:${chatId}`;

export type ComposerDraftStore = {
  read: (scope: string) => ComposerDraft;
  update: (scope: string, draft: ComposerDraft) => void;
  select: (scope: string, id: string, discard?: boolean) => void;
  subscribe: (scope: string, listener: () => void) => () => void;
};

function createDraftStore(): ComposerDraftStore {
  const drafts = new Map<string, ComposerDraft>();
  const listeners = new Map<string, Set<() => void>>();
  const read = (scope: string): ComposerDraft => {
    const existing = drafts.get(scope);
    if (existing) return existing;
    const draft: ComposerDraft = { input: readDraftText(scope) ?? "", attachments: [] };
    const saved = readDraftText(scope + ":unsent");
    if (saved) {
      try {
        const extra: ComposerDraft = JSON.parse(saved);
        if (Array.isArray(extra.attachments)) draft.attachments = extra.attachments;
        if (Array.isArray(extra.waiting)) draft.waiting = extra.waiting;
        draft.draftId = extra.draftId;
        draft.unityCaptureRequested = extra.unityCaptureRequested;
      } catch {
        // The independently saved composer text still belongs to this chat.
      }
    }
    drafts.set(scope, draft);
    return draft;
  };
  const update = (scope: string, draft: ComposerDraft) => {
    const prev = drafts.get(scope);
    if (prev?.waiting && !draft.waiting) draft = { ...draft, waiting: prev.waiting };
    if (draft.draftId !== prev?.draftId || draft.waiting !== prev?.waiting
      || (draft.draftId && (draft.attachments !== prev?.attachments || draft.unityCaptureRequested !== prev?.unityCaptureRequested))) {
      // Only editable drafts live here. They cannot be picked up by the send queue.
      const { input: _input, ...extra } = draft;
      writeDraftText(scope + ":unsent", draft.draftId || draft.waiting?.length ? JSON.stringify(extra) : "");
    }
    drafts.set(scope, draft);
    listeners.get(scope)?.forEach((listener) => listener());
  };
  return {
    read,
    update,
    select(scope, id, discard) {
      const { waiting = [], ...current } = read(scope);
      const chosen = waiting.find(draft => draft.draftId === id);
      if (!chosen) return;
      const rest = waiting.filter(draft => draft !== chosen);
      if (discard) return update(scope, { ...current, waiting: rest });
      if (current.input || current.attachments.length || current.unityCaptureRequested) {
        rest.unshift({ ...current, draftId: current.draftId || crypto.randomUUID() });
      }
      writeDraftText(scope, chosen.input);
      update(scope, { ...chosen, waiting: rest });
    },
    subscribe(scope: string, listener: () => void) {
      const scoped = listeners.get(scope) || new Set<() => void>();
      scoped.add(listener);
      listeners.set(scope, scoped);
      return () => {
        scoped.delete(listener);
        if (!scoped.size) listeners.delete(scope);
      };
    },
  };
}

function readDraftText(scope: string) {
  try {
    return window.localStorage.getItem(PREFIX + scope);
  } catch {
    return null;
  }
}

function writeDraftText(scope: string, input: string, preserveEmpty = false) {
  try {
    if (input || preserveEmpty) window.localStorage.setItem(PREFIX + scope, input);
    else window.localStorage.removeItem(PREFIX + scope);
    return true;
  } catch {
    // Keep the input usable in this window if local storage is unavailable.
    return false;
  }
}

export function useComposerDraft(chatId: string, projectPath: string, chatStarted: boolean, questionId = "", forkDraft?: string, subscribe = true) {
  const draftStore = useRef<ComposerDraftStore | null>(null);
  if (!draftStore.current) draftStore.current = createDraftStore();
  const conversationScope = chatId && chatStarted ? chatScope(chatId) : `new:${normalizeProjectPathKey(projectPath)}`;
  const scope = questionId ? `question:${chatId}:${questionId}` : conversationScope;
  const hasForkSeed = Boolean(forkDraft && chatId && scope === chatScope(chatId));
  const attachmentOrder = useRef({ next: 0, byAttachment: new WeakMap<ChatAttachment, number>() });
  const submissions = useRef(new Map<string, symbol>());
  const pendingUnityCaptures = useRef(new Map<string, symbol>());
  const retainedSubmissions = useRef(new WeakSet<ComposerDraft>());
  const lastScope = useRef({ chatId, scope });
  const read = draftStore.current.read;
  const [, render] = useReducer((revision: number) => revision + 1, 0);
  const update = (scopeKey: string, draft: ComposerDraft) => {
    draftStore.current?.update(scopeKey, draft);
    if (subscribe) render();
  };

  useLayoutEffect(() => {
    const previous = lastScope.current;
    lastScope.current = { chatId, scope };
    if (questionId || !chatId || previous.chatId !== chatId || previous.scope === scope
      || !previous.scope.startsWith("new:") || !chatStarted) return;
    const pending = read(previous.scope);
    const target = read(scope);
    if ((!pending.input && !pending.attachments.length && !pending.unityCaptureRequested)
      || target.input || target.attachments.length || target.unityCaptureRequested) return;
    // Move text entered while this same new chat was being started.
    if (writeDraftText(scope, pending.input) && readDraftText(previous.scope) === pending.input) {
      writeDraftText(previous.scope, "");
    }
    update(previous.scope, { input: "", attachments: [] });
    update(scope, pending);
  }, [chatId, chatStarted, questionId, scope]);

  useLayoutEffect(() => {
    if (!forkDraft || !hasForkSeed || readDraftText(scope) !== null) return;
    const target = read(scope);
    if (target.input) return;
    writeDraftText(scope, forkDraft);
    update(scope, { ...target, input: forkDraft });
  }, [forkDraft, hasForkSeed, scope]);

  function seedNewConversationDraft(projectPath: string, text: string, attachments: ChatAttachment[]) {
    const target = `new:${normalizeProjectPathKey(projectPath)}`;
    const draft = read(target);
    const input = draft.input && text && draft.input !== text ? `${draft.input}

${text}` : draft.input || text;
    writeDraftText(target, input);
    update(target, { ...draft, input, attachments: [...new Set([...draft.attachments, ...attachments])] });
  }

  function seedLinkedConversationDraft(chatId: string, text: string) {
    update(chatScope(chatId), { input: text, attachments: [] });
  }

  function returnQueuedDraft(owner: string, turn: { id: string; text: string; attachments: ChatAttachment[]; unityCaptureRequested?: boolean }, edit = false) {
    const target = chatScope(owner);
    const current = read(target);
    if (current.draftId === turn.id || current.waiting?.some(item => item.draftId === turn.id)) return;
    const next = { draftId: turn.id, input: turn.text, attachments: turn.attachments, unityCaptureRequested: turn.unityCaptureRequested };
    if (!current.input && !current.attachments.length && !current.unityCaptureRequested) {
      submissions.current.delete(target);
      writeDraftText(target, next.input);
      update(target, next);
    } else {
      update(target, { ...current, waiting: [...current.waiting || [], next] });
      if (edit) draftStore.current?.select(target, turn.id);
    }
  }

  function setInput(value: SetStateAction<string>) {
    const draft = read(scope);
    const input = typeof value === "function" ? value(draft.input) : value;
    if (draft.input === input) return;
    submissions.current.delete(scope);
    // An explicitly cleared draft must win over the persisted fork seed after reload.
    writeDraftText(scope, input, hasForkSeed);
    update(scope, { ...draft, input });
  }

  function setAttachments(value: SetStateAction<ChatAttachment[]>) {
    const draft = read(scope);
    const attachments = typeof value === "function" ? value(draft.attachments) : value;
    update(scope, { ...draft, attachments });
  }

  function reserveAttachmentAppend() {
    const { byAttachment } = attachmentOrder.current;
    const order = ++attachmentOrder.current.next;
    return (selectAdditions: (current: ChatAttachment[]) => ChatAttachment[]) => {
      const current = read(scope).attachments;
      const additions = selectAdditions(current);
      if (!additions.length) return;
      for (const attachment of additions) byAttachment.set(attachment, order);
      // Earlier file picks may finish reading after a later file or quote.
      const next = current.findIndex((attachment) => (byAttachment.get(attachment) ?? 0) > order);
      const index = next < 0 ? current.length : next;
      setAttachments([...current.slice(0, index), ...additions, ...current.slice(index)]);
    };
  }

  function reserveUnityCapture() {
    const capture = Symbol();
    pendingUnityCaptures.current.set(scope, capture);
    return (accepted: boolean) => {
      if (pendingUnityCaptures.current.get(scope) !== capture) return;
      pendingUnityCaptures.current.delete(scope);
      if (accepted) update(scope, { ...read(scope), unityCaptureRequested: true });
    };
  }

  function removeUnityCapture() {
    pendingUnityCaptures.current.delete(scope);
    update(scope, { ...read(scope), unityCaptureRequested: undefined });
  }

  function beginSubmission(submitted = read(scope)) {
    if (read(scope) !== submitted) return (_accepted: boolean, _chatId?: string) => {};
    pendingUnityCaptures.current.delete(scope);
    const submission = Symbol();
    submissions.current.set(scope, submission);
    update(scope, { input: "", attachments: [] });

    // The input stays on disk until the runtime accepts it. The in-memory
    // placeholder leaves the composer ready for the next message.
    return (accepted: boolean, recoveredChatId?: string) => {
      if (submissions.current.get(scope) !== submission) return;
      submissions.current.delete(scope);
      if (accepted) {
        if (readDraftText(scope) === submitted.input) writeDraftText(scope, "", hasForkSeed);
        return;
      }
      const recoveryScope = recoveredChatId ? chatScope(recoveredChatId) : scope;
      const recovery = read(recoveryScope);
      if (recovery.input) return;
      if (recoveryScope !== scope) {
        if (writeDraftText(recoveryScope, submitted.input) && readDraftText(scope) === submitted.input) {
          writeDraftText(scope, "");
        }
      }
      update(recoveryScope, { ...submitted, attachments: recovery.attachments.length ? recovery.attachments : submitted.attachments });
    };
  }

  function beginRetainedSubmission(ownerChatId: string, draft = read(scope)) {
    if (read(scope) !== draft || retainedSubmissions.current.has(draft)) return;
    retainedSubmissions.current.add(draft);
    const ownerScope = chatScope(ownerChatId);
    const ownerDraft = read(ownerScope);
    const canMove = scope !== ownerScope && !ownerDraft.input && !ownerDraft.attachments.length;
    const submittedScope = canMove ? ownerScope : scope;
    if (canMove) {
      if (writeDraftText(ownerScope, draft.input) && readDraftText(scope) === draft.input) writeDraftText(scope, "");
      update(scope, { input: "", attachments: [] });
      update(ownerScope, draft);
    }
    return (accepted: boolean) => {
      retainedSubmissions.current.delete(draft);
      if (!accepted || read(submittedScope) !== draft) return;
      writeDraftText(submittedScope, "", hasForkSeed && submittedScope === scope);
      update(submittedScope, { input: "", attachments: [] });
    };
  }

  const draft = read(scope);
  return { ...draft, scope, store: draftStore.current, read: () => read(scope), readChatDraft: (id: string) => read(chatScope(id)), setInput, setAttachments, seedNewConversationDraft, seedLinkedConversationDraft,
    returnQueuedDraft, reserveAttachmentAppend, reserveUnityCapture, removeUnityCapture, beginSubmission, beginRetainedSubmission };
}

export function useComposerDraftSubscription(store: ComposerDraftStore | undefined, scope: string, fallback: ComposerDraft): ComposerDraft {
  const fallbackSnapshot = useRef(fallback);
  fallbackSnapshot.current = fallback;
  return useSyncExternalStore(
    useCallback((listener: () => void) => store ? store.subscribe(scope, listener) : () => undefined, [store, scope]),
    () => store ? store.read(scope) : fallbackSnapshot.current,
    () => fallbackSnapshot.current,
  );
}
