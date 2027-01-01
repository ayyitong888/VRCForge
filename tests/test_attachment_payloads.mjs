import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";
import { chromium } from "playwright";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const sourcePath = path.join(root, "src/lib/attachment-payloads.ts");
const rustCommandsSource = await readFile(path.join(root, "src-tauri/src/commands.rs"), "utf8");
const { outputFiles: [bundle] } = await build({
  stdin: {
    contents: `
      export { hasUnresolvedTurnWork } from "../features/chat/turns/turn-ownership";
      export { isRunningChildOf } from "../features/subagents/use-sub-agent-tasks";
      export { ingestChatAttachment } from "./attachment-ingest";
      export { normalizeStoredChatSnapshot } from "../features/chat/history/stored-chat";
      export { applyRuntimeResponseToChat, classifySteerReceipt } from "../features/chat/turns/turn-receipt";
      export { prepareTurnRequest } from "../features/chat/turns/prepare-turn-request";
      export * as payloads from "./attachment-payloads";
      export * as chatThreads from "./chat-thread";
    `,
    resolveDir: path.dirname(sourcePath),
  },
  bundle: true,
  write: false,
  format: "esm",
  platform: "node",
});
const { payloads, chatThreads, hasUnresolvedTurnWork, isRunningChildOf, ingestChatAttachment,
  normalizeStoredChatSnapshot, applyRuntimeResponseToChat, classifySteerReceipt, prepareTurnRequest } = await import(`data:text/javascript;base64,${Buffer.from(bundle.contents).toString("base64")}`);

test("desktop vault upload sends bounded byte ranges and aborts an abandoned session", async () => {
  const original = globalThis.window;
  const size = 65536;
  const bytes = Uint8Array.from({ length: size * 2 + 17 }, (_, index) => index % 251);
  try {
    for (const fail of [false, true]) {
      const file = new File([bytes], "example.zip", { type: "application/zip" });
      let wholeReads = 0;
      file.arrayBuffer = () => { wholeReads++; throw Error("unexpected whole-file read"); };
      const calls = [];
      globalThis.window = { __TAURI_INTERNALS__: {
        invoke: async (command, input, options) => {
          calls.push({ command, input, options });
          if (command === "begin_chat_attachment_upload") return { ok: true, uploadId: "upload-A", chunkSize: size };
          if (fail && command === "append_chat_attachment_upload" && calls.length === 3) throw Error("transport failed");
          if (command === "finish_chat_attachment_upload") return { ok: true, attachment: { payloadHash: "a".repeat(64) } };
          return { ok: true };
        },
      } };
      const result = await ingestChatAttachment(file, { endpoint: "", chatId: "owner" }, key => key);
      assert.equal(wholeReads, 0);
      assert.equal(calls[0].command, "begin_chat_attachment_upload");
      assert.deepEqual(calls[0].input.request.body, { name: file.name, chatId: "owner", declaredType: file.type, size: file.size });
      const chunks = calls.slice(1, -1);
      assert.equal(chunks.length, fail ? 2 : 3);
      for (const [index, { command, input, options }] of chunks.entries()) {
        assert.equal(command, "append_chat_attachment_upload");
        assert.deepEqual(input, bytes.slice(index * size, (index + 1) * size));
        assert.equal(options.headers["x-vrcforge-upload-id"], "upload-A");
        assert.equal(options.headers["x-vrcforge-upload-offset"], String(index * size));
      }
      assert.equal(calls.at(-1).command, fail ? "abort_chat_attachment_upload" : "finish_chat_attachment_upload");
      assert.deepEqual(calls.at(-1).input.request.body, { uploadId: "upload-A" });
      assert.equal(result.payloadHash, fail ? undefined : "a".repeat(64));
      if (fail) assert.equal(result.error, "attachments.vaultUploadFailed");
      else assert.equal(result.payloadKind, "vault_file");
    }
  } finally {
    globalThis.window = original;
  }
});

test("native vault commands expose asynchronous IPC signatures", () => {
  for (const command of ["begin_chat_attachment_upload", "append_chat_attachment_upload", "finish_chat_attachment_upload", "abort_chat_attachment_upload"]) {
    assert.match(rustCommandsSource, new RegExp(`pub async fn ${command}`));
  }
});

const textAttachment = (overrides = {}) => ({
  id: "attachment-1",
  name: "notes.txt",
  size: 15,
  type: "text/plain",
  payloadKind: "text",
  text: "first\nsecond\nthird",
  ...overrides,
});

test("persistence stores one text payload and leaves only a stable message reference", () => {
  const vault = {};
  const stored = payloads.persistAttachmentReference(textAttachment(), vault);
  assert.ok(stored.payloadHash);
  assert.equal(stored.text, undefined);
  assert.equal(vault[stored.payloadHash].text, "first\nsecond\nthird");
  assert.equal(vault[stored.payloadHash].payloadHash, stored.payloadHash);
  assert.equal(stored.payloadHash, "796c06772295d9604559518dc7fd2e3a2bc14970902a6fda43d636b29d6b27fc");
  assert.equal(
    payloads.attachmentPayloadHash("\ud800"),
    "8a8de823d5ed3e12746a62ef169bcf372be0ca44f0a1236abc35df05d96928e1",
  );

  const restoredVault = payloads.normalizeAttachmentPayloadVault(JSON.parse(JSON.stringify(vault)));
  assert.deepEqual(restoredVault, vault);
  const corruptVault = { ...vault, [stored.payloadHash]: { ...vault[stored.payloadHash], text: "tampered" } };
  assert.equal(payloads.normalizeAttachmentPayloadVault(corruptVault), undefined);
});

test("restored chat normalization keeps and validates the attachment payload vault", () => {
  const vault = {};
  const refs = payloads.collectCompactedAttachmentReferences([{ type: "user", attachments: [textAttachment()] }], vault);
  const stored = { id: "owner", items: [], attachmentPayloads: vault, compactedAttachmentRefs: [{ ...refs[0], text: "untrusted" }] };
  const read = value => normalizeStoredChatSnapshot([JSON.parse(JSON.stringify(value))]).chats[0];
  assert.deepEqual(read(stored).attachmentPayloads, vault);
  assert.deepEqual(read(stored).compactedAttachmentRefs, refs);
  const bad = { [refs[0].payloadHash]: { ...vault[refs[0].payloadHash], text: "modified" } };
  assert.equal(read({ ...stored, attachmentPayloads: bad }).attachmentPayloads, undefined);
});

test("a file follow-up restores exactly one referenced attachment body", () => {
  const vault = {};
  const stored = payloads.persistAttachmentReference(textAttachment(), vault);
  const result = payloads.resolveHistoricalAttachmentPayloads(
    [{ id: "user-1", type: "user", text: "please inspect", attachments: [stored] }],
    vault,
    "文件里第三项是什么？",
  );
  assert.equal(result.degraded, undefined);
  assert.equal(result.attachments.length, 1);
  assert.equal(result.attachments[0].text, "first\nsecond\nthird");
  assert.equal(result.attachments[0].payloadHash, stored.payloadHash);
});

test("ambiguous or corrupt historical references never borrow another attachment body", () => {
  const vault = {};
  const first = payloads.persistAttachmentReference(textAttachment({ id: "first", name: "first.txt", text: "first payload" }), vault);
  const second = payloads.persistAttachmentReference(textAttachment({ id: "second", name: "second.txt", text: "second payload" }), vault);
  const ambiguous = payloads.resolveHistoricalAttachmentPayloads(
    [{ id: "user-1", type: "user", text: "two files", attachments: [first, second] }],
    vault,
    "文件里第三项是什么？",
  );
  assert.equal(ambiguous.degraded, "ambiguous");
  assert.equal(ambiguous.attachments.length, 1);
  assert.equal(ambiguous.attachments[0].payloadKind, "metadata");
  assert.match(ambiguous.attachments[0].error, /name the file/i);

  const corrupt = payloads.resolveHistoricalAttachmentPayloads(
    [{ id: "user-2", type: "user", text: "one file", attachments: [{ ...first, payloadHash: "deadbeef".repeat(8) }] }],
    vault,
    "what is in this attachment?",
  );
  assert.equal(corrupt.degraded, "missing_or_corrupt");
  assert.equal(corrupt.attachments.length, 1);
  assert.equal(corrupt.attachments[0].text, undefined);
  assert.match(corrupt.attachments[0].error, /missing or corrupt/i);
});

test("ordinary turns do not restore historical attachment payloads", () => {
  const vault = {};
  const stored = payloads.persistAttachmentReference(textAttachment(), vault);
  const result = payloads.resolveHistoricalAttachmentPayloads(
    [{ id: "user-1", type: "user", text: "notes", attachments: [stored] }],
    vault,
    "continue with the plan",
  );
  assert.deepEqual(result.attachments, []);
});

test("an explicitly resent payloadHash reference is hydrated without transcript guessing", () => {
  const vault = {};
  const stored = payloads.persistAttachmentReference(textAttachment(), vault);
  const restored = payloads.resolveAttachmentPayloadReferences([stored], vault);
  assert.equal(restored.length, 1);
  assert.equal(restored[0].text, "first\nsecond\nthird");

  const missing = payloads.resolveAttachmentPayloadReferences([{ ...stored, payloadHash: "0".repeat(64) }], vault);
  assert.equal(missing[0].payloadKind, "metadata");
  assert.match(missing[0].error, /missing or corrupt/i);
});

test("generic item wording does not silently attach an unrelated historical file", () => {
  const vault = {};
  const stored = payloads.persistAttachmentReference(textAttachment(), vault);
  const result = payloads.resolveHistoricalAttachmentPayloads(
    [{ id: "user-1", type: "user", text: "notes", attachments: [stored] }],
    vault,
    "continue with the third item in the plan",
  );
  assert.deepEqual(result.attachments, []);
});

test("payload garbage collection retains only bodies referenced by durable messages", () => {
  const vault = {};
  const kept = payloads.persistAttachmentReference(textAttachment({ id: "kept" }), vault);
  payloads.persistAttachmentReference(textAttachment({ id: "stale", text: "stale body" }), vault);
  const selected = payloads.referencedAttachmentPayloadVault(
    [{ id: "user-1", type: "user", text: "notes", attachments: [kept] }],
    vault,
  );
  assert.deepEqual(Object.keys(selected), [kept.payloadHash]);
});

test("compacted attachment refs remain body-free, preserve distinct filenames, and share one vault body", () => {
  const vault = {};
  const duplicateBody = textAttachment({ id: "duplicate", name: "duplicate.txt" });
  const refs = payloads.collectCompactedAttachmentReferences([
    { id: "old-user", type: "user", text: "old attachment", attachments: [textAttachment(), duplicateBody] },
  ], vault);
  assert.equal(refs.length, 2);
  assert.deepEqual(refs.map((reference) => reference.name), ["notes.txt", "duplicate.txt"]);
  for (const reference of refs) {
    assert.equal(reference.text, undefined);
    assert.equal(reference.dataUrl, undefined);
    assert.ok(reference.payloadHash);
  }
  assert.equal(JSON.stringify(refs).includes("first\\nsecond\\nthird"), false);

  const selected = payloads.referencedAttachmentPayloadVault([], vault, refs);
  assert.deepEqual(Object.keys(selected), [refs[0].payloadHash]);

  const named = payloads.resolveHistoricalAttachmentPayloads([], vault, "what is in duplicate.txt?", refs);
  assert.equal(named.degraded, undefined);
  assert.equal(named.attachments[0].name, "duplicate.txt");
  assert.equal(named.attachments[0].text, "first\nsecond\nthird");
});

test("whole-chat persistence keeps a vault body referenced only by compacted history", () => {
  const vault = {};
  const refs = payloads.collectCompactedAttachmentReferences([
    { id: "removed-user", type: "user", text: "inspect", attachments: [textAttachment()] },
  ], vault);
  const persisted = chatThreads.filterPersistableChats([{
    id: "compacted-chat",
    title: "Compacted attachment",
    sessionId: "session-1",
    attachmentPayloads: vault,
    compactedAttachmentRefs: [{ ...refs[0], text: "must not persist" }],
    items: [{ id: "compact-1", type: "compact", text: "Context compressed", detail: "body-free summary" }],
  }])[0];

  assert.deepEqual(persisted.compactedAttachmentRefs, refs);
  assert.equal(persisted.attachmentPayloads[refs[0].payloadHash].text, "first\nsecond\nthird");
  assert.equal(JSON.stringify(persisted.compactedAttachmentRefs).includes("first\\nsecond\\nthird"), false);
});

test("a compacted attachment reference survives restart-shaped history and explicitly restores on follow-up", () => {
  const vault = {};
  const refs = payloads.collectCompactedAttachmentReferences([
    { id: "removed-user", type: "user", text: "inspect", attachments: [textAttachment()] },
  ], vault);
  const restoredRefs = payloads.normalizeCompactedAttachmentReferences([
    { ...refs[0], text: "must never survive into a compacted ref" },
    { ...refs[0], id: "duplicate-id" },
  ]);
  assert.deepEqual(restoredRefs, refs);
  assert.equal(JSON.stringify(restoredRefs).includes("first\\nsecond\\nthird"), false);

  const result = payloads.resolveHistoricalAttachmentPayloads(
    [{ id: "compact", type: "compact", text: "Context compressed", detail: "body-free summary" }],
    vault,
    "what is in this attachment?",
    restoredRefs,
  );
  assert.equal(result.degraded, undefined);
  assert.equal(result.attachments[0].text, "first\nsecond\nthird");

  const missing = payloads.resolveHistoricalAttachmentPayloads(
    [],
    {},
    "what is in this attachment?",
    restoredRefs,
  );
  assert.equal(missing.degraded, "missing_or_corrupt");
  assert.match(missing.attachments[0].error, /missing or corrupt/i);
});

test("manual compaction preserves attachment bodies and legacy refs on success and rollback", async () => {
  const { useContextCompactionController } = await import("./fixtures/compaction-controller.mjs");
  for (const fail of [false, true]) {
    const vault = {};
    const attachment = payloads.persistAttachmentReference(textAttachment(), vault);
    const refs = payloads.collectCompactedAttachmentReferences([
      { type: "user", attachments: [textAttachment({ id: "archived", text: "older contents" })] },
    ], vault);
    const chat = { id: "owner", revision: 0, sessionId: "old", attachmentPayloads: vault, compactedAttachmentRefs: refs,
      items: [{ id: "input", type: "user", text: "read notes", attachments: [attachment] },
        { id: "old", type: "agent", response: { plan: { publicMessages: [{ phase: "final_answer", text: "first" }] } } },
        { id: "latest", type: "agent", response: { plan: { publicMessages: [{ phase: "final_answer", text: "last" }] } } }] };
    const before = structuredClone(chat);
    const saves = [];
    globalThis.__budgetHarness = { compact: async () => ({ ok: true, summary: "handoff" }) };
    const update = (id, fn) => Object.assign(chat, fn(chat), { revision: chat.revision + 1 });
    const owner = useContextCompactionController({
      readContextChat: async () => structuredClone(chat), getChatById: () => chat, updateChat: update,
      updateChatIfRevision: (id, revision, fn) => revision === chat.revision && update(id, fn),
      persistChatsNow: async () => {
        saves.push(structuredClone(chat));
        if (fail && saves.length === 1) throw new Error("fixture save failed");
      },
    });
    assert.equal((await owner.compactChat({ chatId: chat.id, endpoint: "fixture" })).status, fail ? "failed" : "applied");
    assert.deepEqual(saves.map(row => row.compaction.status), fail ? ["applied", "failed"] : ["applied"]);
    assert.deepEqual(chat.items.filter(item => item.type !== "compact"), before.items);
    assert.equal(chat.items.filter(item => item.type === "compact").length, fail ? 0 : 1);
    assert.equal(chat.sessionId, fail ? "old" : "");
    for (const row of [...saves, chat]) {
      assert.deepEqual(row.attachmentPayloads, before.attachmentPayloads);
      assert.deepEqual(row.compactedAttachmentRefs, before.compactedAttachmentRefs);
    }
  }
});

test("runtime projection and restart preserve user attachments and compacted references for the next turn", () => {
  const vault = {};
  const attachment = payloads.persistAttachmentReference(textAttachment(), vault);
  const refs = payloads.collectCompactedAttachmentReferences([
    { type: "user", attachments: [textAttachment({ id: "archived", name: "prior.txt", text: "older contents" })] },
  ], vault);
  const chat = { id: "chat", sessionId: "session", attachmentPayloads: vault, compactedAttachmentRefs: refs,
    items: [{ id: "human", type: "user", text: "notes", attachments: [attachment] },
      { id: "answer", type: "agent", response: { plan: { reply: "Previous answer" } } }] };
  const t = key => key;
  const turn = { id: "turn", chatId: chat.id, text: "continue", attachments: [] };
  const prepare = (current, text) => prepareTurnRequest({ chat: current, chatId: current.id, turn: { ...turn, text },
    startedAt: 0, background: false, prepared: null, t });
  const request = prepare(chat, turn.text);
  const apply = contextCompaction => {
    const response = { ok: true, plan: { reply: "Continued" }, turnId: "new", contextCompaction };
    return applyRuntimeResponseToChat(chat, {
      turn, response, request, responseTurnId: response.turnId, startedAt: 0, elapsedSeconds: 1,
      steer: classifySteerReceipt(response, new Map(), chat.id, chat.sessionId), touchChat: value => value, t,
    });
  };
  const visible = apply({ applied: true, summary: "Visible handoff" });
  assert.ok(visible.midTurnCompactionApplied);
  const persisted = chatThreads.filterPersistableChats([visible.chat]);
  const restored = normalizeStoredChatSnapshot(JSON.parse(JSON.stringify(persisted))).chats[0];
  const marker = restored.items.find(item => item.type === "compact");
  assert.equal(marker.detail, "Visible handoff");
  assert.ok(!marker.summarizedItemIds.includes("human"), "user rows remain available after projection");
  assert.deepEqual(restored.compactedAttachmentRefs, refs);
  assert.deepEqual(prepare(restored, "what is in notes.txt?").requestAttachments.map(item => item.text), [textAttachment().text]);
  assert.deepEqual(prepare(restored, "what is in prior.txt?").requestAttachments.map(item => item.text), ["older contents"]);

  const native = apply({ applied: true, target: "native_history", beforeTokens: 2800, afterTokens: 700 });
  assert.equal(native.midTurnCompactionApplied, false);
  assert.equal(native.chat.compaction.status, "applied");
  assert.equal(native.chat.compaction.afterTokens, 700);
  assert.equal(native.chat.items.some(item => item.type === "compact"), false);
  assert.equal(native.chat.sessionId, chat.sessionId);
  assert.deepEqual(native.chat.attachmentPayloads, vault);
});

test("compaction rechecks current work after the provider returns and before replacing history", async () => {
  const entry = await build({
    stdin: { resolveDir: root, loader: "tsx", contents: `
      import React from "react";
      import { createRoot } from "react-dom/client";
      import { flushSync } from "react-dom";
      import { useContextCompactionController } from "./src/features/chat/turns/use-context-compaction-controller";
      const root = createRoot(document.querySelector("main"));
      const chat = window.chat = { id: "owner", sessionId: "original", revision: 0, items: [
        { type: "user", id: "human", text: "Inspect" },
        { type: "agent", id: "reply", response: { plan: { reply: "Finished" } } },
      ] };
      function update(id, change) {
        Object.assign(chat, change(chat), { revision: chat.revision + 1 });
        return true;
      }
      function Owner({ pending }) {
        const controller = useContextCompactionController({
          readContextChat: async () => structuredClone(chat), getChatById: () => chat, updateChat: update,
          updateChatIfRevision: (id, revision, change) => revision === chat.revision && update(id, change),
          persistChatsNow: async () => { window.saved = true; },
          hasUnresolvedRuntimeState: (id, session) => pending && id === chat.id && session === chat.sessionId,
        });
        window.compact = () => controller.compactChat({ chatId: chat.id, endpoint: location.origin });
        return null;
      }
      window.render = pending => flushSync(() => root.render(<Owner pending={pending}/>));
    ` }, bundle: true, write: false, platform: "browser",
  });
  const browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  const release = Promise.withResolvers();
  try {
    const page = await browser.newPage();
    page.setDefaultTimeout(5000);
    let requests = 0;
    await page.route("**/*", async route => {
      if (route.request().isNavigationRequest()) return route.fulfill({ contentType: "text/html", body: "<main></main>" });
      requests++;
      await release.promise;
      await route.fulfill({ json: { ok: true, summary: "Late summary" } });
    });
    await page.goto("https://compaction.invalid/");
    await page.addScriptTag({ content: entry.outputFiles[0].text });
    const skipped = await page.evaluate(async () => { window.render(true); return (await window.compact()).status; });
    assert.equal(skipped, "skipped");
    assert.equal(requests, 0);
    const request = page.waitForRequest("**/api/app/agent/compact");
    await page.evaluate(() => { window.render(false); window.pending = window.compact(); });
    await request;
    await page.evaluate(() => window.render(true));
    release.resolve();
    const result = await page.evaluate(async () => ({ status: (await window.pending).status, chat: window.chat, saved: !!window.saved }));
    assert.equal(result.status, "skipped");
    assert.equal(result.chat.compaction.failureClass, "runtime_pending");
    assert.equal(result.chat.sessionId, "original");
    assert.deepEqual(result.chat.items.map(item => item.id), ["human", "reply"]);
    assert.equal(result.saved, false);
    assert.equal(requests, 1);
  } finally {
    release.resolve();
    await browser.close();
  }
});

function unresolved(work, allowPendingApproval = false) {
  return hasUnresolvedTurnWork({
    chatId: "A", sessionId: "session-A", projectRoot: "project-A",
    agentApprovals: [], agentQuestions: [], runtimeRuns: [], activeDesktopActions: [],
    hasRunningChild: () => false, ...work,
  }, allowPendingApproval);
}

test("terminal needs_user_action history stays editable while live turns block replacement", () => {
  const running = (status) => unresolved({ runtimeRuns: [{ sessionId: "session-A", status }] });
  assert.equal(running("needs_user_action"), false);
  assert.equal(unresolved({ runtimeRuns: [{ sessionId: "session-A", status: "running", dispatchStopped: true }] }), false);
  assert.equal(unresolved({ runtimeRuns: [{ sessionId: "session-A", status: "running", completedAt: "2026-01-01" }] }), false);
  for (const status of ["running", "queued", "cancelling", "waiting_for_model", "waiting_for_tool"]) {
    assert.equal(running(status), true, status);
  }
});

test("only pending approvals allow manual native compaction", () => {
  const approval = (status) => ({ agentApprovals: [{ status, taskContext: { sessionId: "session-A" } }] });
  assert.equal(unresolved(approval("pending")), true);
  assert.equal(unresolved(approval("pending"), true), false);
  for (const status of ["approved", "applying"]) assert.equal(unresolved(approval(status), true), true);
  assert.equal(unresolved({ agentApprovals: [{ status: "pending", task_context: { chat_id: "A" } }] }), true);
});

test("pending questions follow the target session and project even after switching chats", () => {
  const question = { status: "pending", sessionId: "session-A", projectRoot: "project-A" };
  const blocked = (changes) => unresolved({ agentQuestions: [{ ...question, ...changes }] }, true);
  assert.equal(blocked({}), true);
  assert.equal(blocked({ status: "answered" }), false);
  assert.equal(blocked({ sessionId: "session-B" }), false);
  assert.equal(blocked({ projectRoot: "project-B" }), false);
});

test("chat and runtime session identifiers cannot claim each other's work", () => {
  assert.equal(unresolved({ activeDesktopActions: [{ sessionId: "A" }] }), false);
  assert.equal(unresolved({ activeDesktopActions: [{ sessionId: "session-A" }] }), true);
  assert.equal(unresolved({ runtimeRuns: [{ status: "running", chatId: "session-A" }] }), false);
  assert.equal(unresolved({ runtimeRuns: [{ status: "running", session_id: "session-A" }] }), true);
  assert.equal(unresolved({ agentApprovals: [{ status: "applying", taskContext: { sessionId: "A" } }] }), false);
});

test("two unassigned sessions do not share a running child", () => {
  const blocked = (task, sessionId = "") => unresolved({
    sessionId, hasRunningChild: (id, session) => isRunningChildOf({ status: "running", ...task }, id, session),
  });
  assert.equal(blocked({ parentChatId: "B", parentSessionId: "" }), false);
  assert.equal(blocked({ parentChatId: "A", parentSessionId: "" }), true);
  assert.equal(blocked({ parentSessionId: "session-A", status: "queued" }, "session-A"), true);
  assert.equal(blocked({ parentChatId: "A", status: "cancelling" }), true);
  assert.equal(blocked({ parentChatId: "A", status: "completed" }), false);
});
