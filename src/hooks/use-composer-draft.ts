import { useLayoutEffect, useReducer, useRef, type SetStateAction } from "react";
import type { ChatAttachment } from "../lib/chat-types";
import { normalizeProjectPathKey } from "../lib/project-path";

type ComposerDraft = { input: string; attachments: ChatAttachment[]; unityCaptureRequested?: boolean };
const PREFIX = "vrcforge_composer_draft:";
const chatScope = (chatId: string) => `chat:${chatId}`;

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

export function useComposerDraft(chatId: string, projectPath: string, chatStarted: boolean, questionId = "", forkDraft?: string) {
  const conversationScope = chatId && chatStarted ? chatScope(chatId) : `new:${normalizeProjectPathKey(projectPath)}`;
  const scope = questionId ? `question:${chatId}:${questionId}` : conversationScope;
  const hasForkSeed = Boolean(forkDraft && chatId && scope === chatScope(chatId));
  const drafts = useRef(new Map<string, ComposerDraft>());
  const attachmentOrder = useRef({ next: 0, byAttachment: new WeakMap<ChatAttachment, number>() });
  const submissions = useRef(new Map<string, symbol>());
  const pendingUnityCaptures = useRef(new Map<string, symbol>());
  const retainedSubmissions = useRef(new WeakSet<ComposerDraft>());
  const lastScope = useRef({ chatId, scope });
  const [, render] = useReducer((revision: number) => revision + 1, 0);

  function read(scopeKey: string): ComposerDraft {
    const existing = drafts.current.get(scopeKey);
    if (existing) return existing;
    const draft = { input: readDraftText(scopeKey) ?? "", attachments: [] };
    drafts.current.set(scopeKey, draft);
    return draft;
  }

  function update(scopeKey: string, draft: ComposerDraft) {
    drafts.current.set(scopeKey, draft);
    render();
  }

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
    drafts.current.set(previous.scope, { input: "", attachments: [] });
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

  function beginSubmission() {
    const submitted = read(scope);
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

  const draft = read(scope);

  function beginRetainedSubmission(ownerChatId: string) {
    if (read(scope) !== draft || retainedSubmissions.current.has(draft)) return;
    retainedSubmissions.current.add(draft);
    const ownerScope = chatScope(ownerChatId);
    const ownerDraft = read(ownerScope);
    const canMove = scope !== ownerScope && !ownerDraft.input && !ownerDraft.attachments.length;
    const submittedScope = canMove ? ownerScope : scope;
    if (canMove) {
      if (writeDraftText(ownerScope, draft.input) && readDraftText(scope) === draft.input) writeDraftText(scope, "");
      drafts.current.set(scope, { input: "", attachments: [] });
      update(ownerScope, draft);
    }
    return (accepted: boolean) => {
      retainedSubmissions.current.delete(draft);
      if (!accepted || read(submittedScope) !== draft) return;
      writeDraftText(submittedScope, "", hasForkSeed && submittedScope === scope);
      update(submittedScope, { input: "", attachments: [] });
    };
  }

  return { ...draft, setInput, setAttachments, seedNewConversationDraft, seedLinkedConversationDraft,
    reserveAttachmentAppend, reserveUnityCapture, removeUnityCapture, beginSubmission, beginRetainedSubmission };
}
