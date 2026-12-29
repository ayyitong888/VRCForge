import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const sourcePath = path.join(root, "src/lib/attachment-payloads.ts");
const chatSessionsSource = await readFile(path.join(root, "src/features/chat/history/stored-chat.ts"), "utf8");
const chatThreadSource = await readFile(path.join(root, "src/lib/chat-thread.ts"), "utf8");
const compactionControllerSource = await readFile(path.join(root, "src/features/chat/turns/use-context-compaction-controller.ts"), "utf8");
const requestSource = await readFile(path.join(root, "src/features/chat/turns/prepare-turn-request.ts"), "utf8");
const chatRunControllerSource = await readFile(path.join(root, "src/features/chat/turns/turn-receipt.ts"), "utf8");
const attachmentIngestSource = await readFile(path.join(root, "src/lib/attachment-ingest.ts"), "utf8");
const rustCommandsSource = await readFile(path.join(root, "src-tauri/src/commands.rs"), "utf8");
const { outputFiles: [bundle] } = await build({
  stdin: {
    contents: `
      export { hasUnresolvedTurnWork } from "../features/chat/turns/turn-ownership";
      export { isRunningChildOf } from "../features/subagents/use-sub-agent-tasks";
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
const { payloads, chatThreads, hasUnresolvedTurnWork, isRunningChildOf } = await import(`data:text/javascript;base64,${Buffer.from(bundle.contents).toString("base64")}`);

test("desktop vault upload uses bounded chunks and aborts abandoned sessions", () => {
  assert.match(attachmentIngestSource, /file\.slice\(offset, Math\.min\(file\.size, offset \+ chunkSize\)\)/);
  assert.match(attachmentIngestSource, /"begin_chat_attachment_upload"/);
  assert.match(attachmentIngestSource, /"append_chat_attachment_upload"/);
  assert.match(attachmentIngestSource, /"finish_chat_attachment_upload"/);
  assert.match(attachmentIngestSource, /"abort_chat_attachment_upload"/);
  assert.doesNotMatch(attachmentIngestSource, /new Uint8Array\(await file\.arrayBuffer\(\)\)/);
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
  assert.match(
    chatSessionsSource,
    /attachmentPayloads:\s*normalizeAttachmentPayloadVault\(chat\.attachmentPayloads\)/,
  );
  assert.match(
    chatSessionsSource,
    /compactedAttachmentRefs:\s*normalizeCompactedAttachmentReferences\(chat\.compactedAttachmentRefs\)/,
  );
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
  assert.match(chatThreadSource, /referencedAttachmentPayloadVault\(referencedItems, vault, compactedAttachmentRefs\)/);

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

test("runtime replacement captures summarized attachment refs and the next request consumes them", () => {
  assert.match(chatRunControllerSource, /collectCompactedAttachmentReferences\(\s*sourceItems\.filter\(\(item\) => marker\.summarizedItemIds\?\.includes\(item\.id\)\)/);
  assert.match(requestSource, /chat\?\.compactedAttachmentRefs/);
});

test("successful visible-only history replacement starts a fresh runtime session", () => {
  assert.match(
    compactionControllerSource,
    /sessionId:\s*payload\.nativeApplied \? chat\.sessionId : ""/,
  );
});

test("native metrics-only compaction is a completed audit without visible summary replacement", () => {
  assert.match(chatRunControllerSource, /runtimeCompaction\.target === "native_history"/);
  assert.match(chatRunControllerSource, /const nativeApplied = runtimeCompaction\.applied === true && runtimeCompaction\.target === "native_history"/);
  assert.match(chatRunControllerSource, /const status = nativeApplied\s*\n\s*\? "applied"/);
});

test("compaction guard reads the latest callback before and after provider await", () => {
  assert.match(compactionControllerSource, /hasUnresolvedRuntimeStateRef\.current\s*=\s*hasUnresolvedRuntimeState/);
  const beforeAwait = compactionControllerSource.indexOf("await compactAgentHistory(");
  assert.ok(beforeAwait > 0);
  assert.match(compactionControllerSource.slice(0, beforeAwait), /hasUnresolvedRuntimeStateRef\.current\?\.\(request\.chatId, snapshot\.sessionId, allowPendingApproval\)/);
  assert.match(compactionControllerSource.slice(beforeAwait), /hasUnresolvedRuntimeStateRef\.current\?\.\(request\.chatId, latestBeforeCommit\.sessionId, allowPendingApproval\)/);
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
