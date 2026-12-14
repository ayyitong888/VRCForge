import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import path from "node:path";
import test from "node:test";
import ts from "typescript";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const source = await readFile(path.join(root, "src/features/chat/turns/use-context-compaction-controller.ts"), "utf8");
const implementation = source.slice(source.indexOf("type CompactTrigger"));
const compactionSource = await readFile(path.join(root, "src/lib/context-compaction.ts"), "utf8");
const invalidationStart = compactionSource.indexOf("export function invalidateCompactedWindowUsage");
const invalidationEnd = compactionSource.indexOf("export function projectRuntimeCompactionItems", invalidationStart);
const invalidationImplementation = invalidationStart >= 0 && invalidationEnd >= 0
  ? compactionSource.slice(invalidationStart, invalidationEnd).replace("export function", "function")
  : "function invalidateCompactedWindowUsage(items) { return items; }";
const boundaryStart = compactionSource.indexOf("export function contextUsageBoundaryItemId");
const boundaryEnd = compactionSource.indexOf("export function latestContextWindowUsage", boundaryStart);
const boundaryImplementation = boundaryStart >= 0 && boundaryEnd >= 0
  ? compactionSource.slice(boundaryStart, boundaryEnd).replace("export function", "function")
  : "function contextUsageBoundaryItemId() { return \"\"; }";
const windowStart = compactionSource.indexOf("export function latestContextWindowUsage");
const windowEnd = compactionSource.indexOf("export function projectRuntimeCompactionItems", windowStart);
const windowImplementation = windowStart >= 0 && windowEnd >= 0
  ? compactionSource.slice(windowStart, windowEnd).replace("export function", "function")
  : "function latestContextWindowUsage() { return undefined; }";
const projectionImplementation = compactionSource
  .slice(windowEnd, compactionSource.indexOf("export function normalizeContextProvider", windowEnd))
  .replace("export function", "function");
const usageConversationSource = await readFile(path.join(root, "src/lib/conversation-utils.ts"), "utf8");
const usageStart = usageConversationSource.indexOf("export function latestAgentContextUsage");
const usageEnd = usageConversationSource.indexOf("export function buildChatHistory", usageStart);
const usageImplementation = usageConversationSource
  .slice(usageStart, usageEnd)
  .replace("export function", "function");
const harness = `
const useRef = (...args) => globalThis.__compactionHarness.hooks.useRef(...args);
const useState = (...args) => globalThis.__compactionHarness.hooks.useState(...args);
const useTranslation = () => ({ t: (key) => key, i18n: { language: "en", resolvedLanguage: "en" } });
const compactAgentHistory = (...args) => globalThis.__compactionHarness.compactAgentHistory(...args);
const stripTransientConversationItems = (items) => items;
const collectCompactedAttachmentReferences = () => [];
const mergeCompactedAttachmentReferences = (current) => current;
const estimateIncomingContextTokens = () => 0;
const estimateTextTokens = (text) => String(text || "").length;
const contextUsageMatchesModel = () => true;
const buildDurableCompactionStateEntries = () => [];
const resolveContextLimit = () => ({ limit: 1000, known: true, source: "test" });
const fingerprintCompactionSource = (entries) => entries.map((entry) => entry.text).join("|");
${invalidationImplementation}
${boundaryImplementation}
${windowImplementation}
${projectionImplementation}
const visibleAgentDialogueText = (response) => typeof response === "string" ? response : response?.plan?.reply || "";
const mergeCompactionRecovery = (...values) => values.flatMap((value) => Array.isArray(value) ? value : []);
const buildChatHistory = (items) => {
  const summarized = new Set(items.flatMap((item) => item.type === "compact" ? (item.summarizedItemIds || []) : []));
  return items.filter((item) => !summarized.has(item.id)).map((item) => ({ role: item.type === "user" ? "user" : "assistant", text: item.type === "compact" ? item.detail : item.text || item.response || "" }));
};
const visibleHistory = (items) => buildChatHistory(items);
${usageImplementation}
const boundedCompactionAttempts = (value) => value || 1;
const boundedCompactionLatencyMs = () => 1;
const boundedCompactionSummaryCharacters = (value) => value;
const mergeCompactionProviderUsage = (prior, current) => {
  if (!prior && !current) return undefined;
  if (!prior) return { ...current };
  if (!current) return { ...prior, exact: false, unavailableReason: prior.unavailableReason || "provider_usage_missing" };
  const result = { exact: prior.exact === true && current.exact === true };
  for (const key of ["inputTokens", "outputTokens", "totalTokens", "cacheReadTokens", "cacheWriteTokens"]) {
    const left = prior[key], right = current[key];
    if (Number.isFinite(left) && left >= 0 && Number.isFinite(right) && right >= 0) result[key] = left + right;
    else if (!key.startsWith("cache") && Number.isFinite(left) && left >= 0) result[key] = left;
    else if (!key.startsWith("cache") && Number.isFinite(right) && right >= 0) result[key] = right;
  }
  if (prior.cacheUsageComplete !== undefined || current.cacheUsageComplete !== undefined) {
    result.cacheUsageRequestCount = (prior.cacheUsageRequestCount || 0) + (current.cacheUsageRequestCount || 0);
    result.cacheUsageComplete = prior.cacheUsageComplete === true && current.cacheUsageComplete === true;
  }
  if (!result.exact) result.unavailableReason = prior.unavailableReason || current.unavailableReason || "provider_usage_incomplete";
  return result;
};
const evaluateCompactionBudget = () => ({ policy: { triggerRatio: 0.85 }, ...(globalThis.__compactionHarness.budget || { shouldCompact: true, level: "hard-limit", reason: "test", projectedTokens: 120, minimumReductionTokens: 1 }) });
const CONTEXT_COMPACTION_HARD_LIMIT_RATIO = 0.95;
const CONTEXT_AUTO_COMPACT_RATIO = 0.85;
const contextPressureRatio = (state) => state?.pressure ? state.afterTokens / state.contextLimit : undefined;
${implementation}
`;
const compiled = ts.transpileModule(harness, {
  compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2020 },
  fileName: "use-context-compaction-controller.ts",
}).outputText;

const moduleUrl = `data:text/javascript;base64,${Buffer.from(compiled).toString("base64")}`;
const controllerModule = await import(moduleUrl);

const conversationSource = await readFile(path.join(root, "src/lib/conversation-utils.ts"), "utf8");
const historyStart = conversationSource.indexOf("export function legacyGoalInputIds");
const historyEnd = conversationSource.indexOf("/** Recovery is sent", historyStart);
const historyHarness = `${conversationSource.slice(historyStart, historyEnd)}
const appendAttachmentSummary = (text) => text;
const userMessageTextForHistory = (item) => item.text;
const goalTriggerFromLegacy = (item, ids) => item.goalDeliveryId || ids?.has(item.id);
const agentRelaySource = (item) => item.forwardedFrom?.sourceChatId ?? (item.forwardedByAgent ? "" : undefined);
const responseWithItemTimeline = item => typeof item.response === "object" && item.timeline ? {...item.response, timeline: item.timeline} : item.response;
const visibleAgentDialogueText = (response) => typeof response === "string" ? response : String(response?.plan?.reply || response?.plan?.summary || "");
const serializeChatAttachments = (attachments) => attachments;
const subAgentAdoptedHistoryText = () => "";
export { buildChatHistory };
`;
const historyCompiled = ts.transpileModule(historyHarness, {
  compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2020 },
  fileName: "conversation-utils.ts",
}).outputText;
const { buildChatHistory: actualBuildChatHistory } = await import(
  `data:text/javascript;base64,${Buffer.from(historyCompiled).toString("base64")}`,
);

function makeChat(tiny = false) {
  return {
    id: "chat-1",
    sessionId: "session-old",
    revision: 0,
    title: "test",
    items: [
      { id: "user-1", type: "user", text: "A long user request that starts the work.", createdAt: "2026-01-01T00:00:00Z" },
      { id: "agent-1", type: "agent", response: "A long assistant response that should be compacted.".repeat(tiny ? 1 : 16), timeline: [], createdAt: "2026-01-01T00:00:01Z" },
      ...(tiny ? [] : [
        { id: "user-recent-1", type: "user", text: "First recent request" },
        { id: "agent-recent-1", type: "agent", response: "First recent answer ".repeat(12) },
        { id: "user-recent-2", type: "user", text: "Second recent request" },
        { id: "agent-recent-2", type: "agent", response: "Second recent answer" },
      ]),
      { id: "user-2", type: "user", text: "Keep this newest user turn.", createdAt: "2026-01-01T00:00:02Z" },
    ],
  };
}

const rawIds = makeChat().items.map((item) => item.id);

function makeHarness(chat, persistChatsNow) {
  let cursor = 0;
  const slots = [];
  const ref = (initial) => {
    const index = cursor++;
    if (!slots[index]) slots[index] = { current: initial };
    return slots[index];
  };
  const state = (initial) => {
    const slot = cursor++;
    if (!(slot in slots)) slots[slot] = initial;
    return [slots[slot], (value) => { slots[slot] = typeof value === "function" ? value(slots[slot]) : value; }];
  };
  const harness = {
    hooks: { useRef: ref, useState: state },
    compactAgentHistory: (...args) => harness.compactAgentHistoryState.promise(...args),
    compactAgentHistoryState: {},
  };
  harness.render = (guard, ports = {}) => {
    cursor = 0;
    return controllerModule.useContextCompactionController({
      readContextChat: harness.read ?? (async () => structuredClone(chat)),
      getChatById: () => structuredClone(chat),
      updateChat: (_id, updater) => Object.assign(chat, updater(chat)),
      updateChatIfRevision: (_id, expected, updater) => {
        if ((chat.revision || 0) !== expected) return false;
        Object.assign(chat, updater(chat));
        chat.revision = (chat.revision || 0) + 1;
        return true;
      },
      persistChatsNow,
      setError: (message) => { harness.lastError = message; },
      hasUnresolvedRuntimeState: guard,
      ...ports,
    });
  };
  globalThis.__compactionHarness = harness;
  return harness;
}

function request() {
  return { chatId: "chat-1", endpoint: "http://test", trigger: "manual", phase: "standalone", provider: "test", model: "test" };
}

test("a native session under budget sends the pending message even if the UI estimated a hard limit", async () => {
  const chat = makeChat();
  const before = structuredClone(chat);
  const h = makeHarness(chat, async () => {});
  h.compactAgentHistoryState.promise = async () => ({ ok: true, status: "below_threshold", summary: "" });
  const result = await h.render().prepareTurnContext({
    chatId: chat.id, endpoint: "http://test",
    turn: { provider: "test", model: "test", contextLimit: 1000, text: "continue", attachments: [] },
  });
  assert.equal(result.sessionId, before.sessionId);
  assert.deepEqual(result.baseItems, before.items);
  assert.deepEqual(chat.compaction, before.compaction);
});

test("native compaction at 85% keeps the session writable and allows another manual compact", async () => {
  const chat = makeChat();
  let calls = 0;
  const h = makeHarness(chat, async () => {});
  h.compactAgentHistoryState.promise = async () => {
    calls += 1;
    return { ok: true, nativeApplied: true, pressure: true, summary: "handoff", afterTokens: 850, contextLimit: 1000 };
  };
  const controller = h.render();
  assert.equal((await controller.compactChat(request())).status, "applied");
  assert.equal(chat.sessionReadOnly, undefined);
  assert.equal(chat.sessionId, "session-old");
  assert.equal(chat.compaction.pressure, true);
  assert.equal(chat.compaction.afterTokens, 850);
  assert.deepEqual(chat.items.filter((item) => item.type !== "compact").map((item) => item.id), rawIds);
  assert.equal((await controller.prepareTurnContext({ chatId: chat.id, pinnedSessionId: chat.sessionId })).sessionId, chat.sessionId);
  assert.equal((await controller.compactChat(request())).status, "applied");
  assert.equal(calls, 2);
});

test("manual native compaction keeps the pending approval on its original session and sends all user statements", async () => {
  const chat = makeChat(true);
  chat.projectPath = "D:/Fixture";
  chat.items.push(
    { id: "agent-2", type: "agent", response: "Historical completed response ".repeat(80) },
    { id: "user-3", type: "user", text: "First recent complete turn" },
    { id: "agent-3", type: "agent", response: "First recent complete answer" },
    { id: "user-4", type: "user", text: "Second recent complete turn" },
    { id: "agent-4", type: "agent", response: "Second recent complete answer" },
    { id: "user-pending", type: "user", text: "Latest write requires approval" },
    { id: "agent-pending", type: "agent", response: { approvalId: "pending-ref", plan: { reply: "Await approval" } } },
  );
  const transcript = structuredClone(chat.items);
  const harness = makeHarness(chat, async () => undefined);
  harness.compactAgentHistoryState.promise = async (_endpoint, payload) => {
    assert.equal(payload.sessionId, "session-old");
    assert.equal(payload.requireNative, true);
    assert.equal(payload.projectRoot, "D:/Fixture");
    const sent = JSON.stringify(payload.history);
    assert.match(sent, /Historical completed response/);
    assert.match(sent, /First recent complete turn/);
    assert.match(sent, /Second recent complete turn/);
    assert.match(sent, /A long user request/);
    assert.doesNotMatch(sent, /Second recent complete answer|pending-ref/);
    return { nativeApplied: true, summary: "handoff", summaryDigest: "digest", beforeTokens: 900, afterTokens: 425, targetAfterTokens: 500 };
  };
  const outcome = await harness.render((_chatId, _sessionId, allowPendingApproval) => !allowPendingApproval).compactChat(request());
  assert.equal(outcome.status, "applied");
  assert.equal(chat.sessionId, "session-old");
  assert.equal(chat.compaction.beforeTokens, 900);
  assert.equal(chat.compaction.afterTokens, 425);
  assert.equal("targetAfterTokens" in chat.compaction, false);
  assert.deepEqual(chat.items.filter(item => item.type !== "compact"), transcript);
  assert.deepEqual(chat.items.find(item => item.type === "compact").summarizedItemIds, ["agent-1", "agent-2", "agent-3"]);
});

test("manual compaction checks the server when the owning session has no local history", async () => {
  const chat = makeChat();
  chat.items = [];
  const harness = makeHarness(chat, async () => undefined);
  harness.compactAgentHistoryState.promise = async (_endpoint, payload) => {
    assert.equal(payload.sessionId, "session-old");
    assert.deepEqual(payload.history, []);
    return { ok: false, status: "no_content", summary: "" };
  };
  const result = await harness.render(() => false).compactChat(request());
  assert.equal(result.status, "skipped");
  assert.equal(harness.lastError, "compact.noContent");
  assert.equal(chat.sessionId, "session-old");
  assert.deepEqual(chat.items, []);
});

test("manual compact of a small conversation does not require saving ten percent of model capacity", async () => {
  const chat = makeChat();
  const harness = makeHarness(chat, async () => undefined);
  harness.budget = { shouldCompact: false, level: "normal", projectedTokens: 12099,
    minimumReductionTokens: 50000 };
  harness.compactAgentHistoryState.promise = async () => ({ summary: "summary", summaryDigest: "digest", entryCount: 2,
    providerUsage: { exact: true, inputTokens: 100, outputTokens: 10, totalTokens: 110 } });
  const outcome = await harness.render(() => false).compactChat({ ...request(), contextLimit: 500000 });
  assert.equal(outcome.status, "applied");
  assert.ok(chat.compaction.afterTokens < chat.compaction.beforeTokens);
  assert.deepEqual(chat.compaction.providerUsage, { exact: true, inputTokens: 100, outputTokens: 10, totalTokens: 110 });
  assert.equal(chat.contextUsageCache, undefined);
  assert.deepEqual(chat.items.filter(item => item.type !== "compact").map(item => item.id), rawIds);
});

test("manual compact preserves usage on every retained agent item", async () => {
  const firstUsage = { exact: true, inputTokens: 9100, outputTokens: 20, totalTokens: 9120 };
  const secondUsage = { exact: true, inputTokens: 9200, outputTokens: 21, totalTokens: 9221 };
  const chat = makeChat();
  chat.items = [
    { id: "old-user", type: "user", text: "old history ".repeat(80), createdAt: "2026-10-14T02:20:00.000Z" },
    { id: "old-agent", type: "agent", response: "old answer ".repeat(80), timeline: [], createdAt: "2026-10-14T02:20:01.000Z" },
    { id: "mid-user", type: "user", text: "Recent completed turn" },
    { id: "mid-agent", type: "agent", response: "Recent completed answer" },
    { id: "current-user", type: "user", text: "keep this turn", createdAt: "2026-10-14T02:23:00.000Z" },
    { id: "agent-one", type: "agent", response: { plan: { reply: "one" }, contextUsage: firstUsage }, timeline: [], createdAt: "2026-10-14T02:23:01.000Z" },
    { id: "agent-two", type: "agent", response: { plan: { reply: "two" }, contextUsage: secondUsage }, timeline: [], createdAt: "2026-10-14T02:23:02.000Z" },
  ];
  const harness = makeHarness(chat, async () => undefined);
  harness.compactAgentHistoryState.promise = async () => ({ summary: "summary", summaryDigest: "digest", entryCount: 3 });
  const outcome = await harness.render(() => false).compactChat({ ...request(), contextLimit: 500000 });
  assert.equal(outcome.status, "applied");
  assert.deepEqual(chat.items.find(item => item.id === "agent-one").response.contextUsage, firstUsage);
  assert.deepEqual(chat.items.find(item => item.id === "agent-two").response.contextUsage, secondUsage);
  assert.deepEqual(JSON.parse(JSON.stringify(chat.items)).find(item => item.id === "agent-two").response.contextUsage, secondUsage);
  assert.equal(chat.items.find(item => item.type === "compact").contextUsageBoundaryItemId, "agent-two");
});

test("latest guard callback observed during compaction await prevents replacement", async () => {
  const chat = makeChat();
  let resolveSummary;
  const summaryPromise = new Promise((resolve) => { resolveSummary = resolve; });
  const persist = async () => undefined;
  const harness = makeHarness(chat, persist);
  harness.compactAgentHistoryState.promise = () => summaryPromise;
  const first = harness.render(() => false);
  const pending = first.compactChat(request());
  await Promise.resolve();
  harness.render(() => true);
  resolveSummary({ summary: "summary", summaryDigest: "digest", entryCount: 2 });
  const outcome = await pending;
  assert.equal(outcome.status, "skipped");
  assert.equal(chat.sessionId, "session-old");
  assert.deepEqual(chat.items.map((item) => item.id), rawIds);
});

test("successful replacement clears session and persistence failure restores it", async () => {
  const chat = makeChat();
  const harness = makeHarness(chat, async () => undefined);
  harness.compactAgentHistoryState.promise = async () => ({ summary: "summary", summaryDigest: "digest", entryCount: 2,
    providerUsage: { exact: true, inputTokens: 100, outputTokens: 10, totalTokens: 110 } });
  const controller = harness.render(() => false);
  const outcome = await controller.compactChat(request());
  assert.equal(outcome.status, "applied");
  assert.equal(chat.sessionId, "");
  assert.deepEqual(chat.items.filter(item => item.type !== "compact").map(item => item.id), rawIds);
  assert.deepEqual(chat.items.find(item => item.type === "compact").summarizedItemIds, ["agent-1", "agent-recent-1"]);
  assert.equal(chat.items[0].text, "A long user request that starts the work.");
  // A fresh completed turn supplies real material for the second summary;
  // an immediate re-summary of seven characters has no 64-token budget.
  chat.items.push(
    { id: "agent-new", type: "agent", response: "Newly completed details ".repeat(20), timeline: [] },
    { id: "user-new", type: "user", text: "Keep this newest user turn." },
    { id: "agent-latest", type: "agent", response: "Latest completed answer", timeline: [] },
  );
  harness.compactAgentHistoryState.promise = async () => ({ summary: "s", summaryDigest: "digest-2", entryCount: 2,
    providerUsage: { exact: true, inputTokens: 50, outputTokens: 5, totalTokens: 55 } });
  const second = await controller.compactChat({ ...request(), contextLimit: 500000 });
  assert.equal(second.status, "applied");
  assert.deepEqual(chat.compaction.providerUsage, { exact: true, inputTokens: 150, outputTokens: 15, totalTokens: 165 });
  assert.equal(chat.items.filter((item) => item.type === "compact").length, 2);
  assert.equal(chat.items.some((item) => item.type === "user" && item.text === "A long user request that starts the work."), true);

  const restoredChat = makeChat();
  const failingHarness = makeHarness(restoredChat, async () => { throw new Error("disk unavailable"); });
  failingHarness.compactAgentHistoryState.promise = async () => ({ summary: "summary", summaryDigest: "digest", entryCount: 2,
    providerUsage: { exact: true, inputTokens: 100, outputTokens: 10, totalTokens: 110 } });
  const failing = failingHarness.render(() => false);
  const failed = await failing.compactChat(request());
  assert.equal(failed.status, "failed");
  assert.equal(restoredChat.sessionId, "session-old");
  assert.deepEqual(restoredChat.items.map((item) => item.id), rawIds);
  assert.equal(restoredChat.compaction.failureClass, "persistence");
  assert.deepEqual(restoredChat.compaction.providerUsage, { exact: true, inputTokens: 100, outputTokens: 10, totalTokens: 110 });
});

test("empty compaction summary keeps an explicit failure class and original history", async () => {
  const chat = makeChat();
  const harness = makeHarness(chat, async () => undefined);
  harness.compactAgentHistoryState.promise = async () => ({ summary: "", summaryDigest: "digest", entryCount: 2,
    providerUsage: { exact: true, inputTokens: 70, outputTokens: 4, totalTokens: 74 } });
  const failed = await harness.render(() => false).compactChat(request());
  assert.equal(failed.status, "failed");
  assert.equal(chat.compaction.failureClass, "empty_summary");
  assert.deepEqual(chat.compaction.providerUsage, { exact: true, inputTokens: 70, outputTokens: 4, totalTokens: 74 });
  assert.equal(chat.sessionId, "session-old");
  assert.deepEqual(chat.items.map((item) => item.id), rawIds);
});

test("missing compact usage stays unknown and does not synthesize zero tokens", async () => {
  const chat = makeChat();
  const harness = makeHarness(chat, async () => undefined);
  harness.compactAgentHistoryState.promise = async () => ({ summary: "summary", summaryDigest: "digest", entryCount: 2,
    providerUsage: { exact: false, unavailableReason: "provider_usage_missing" } });
  const outcome = await harness.render(() => false).compactChat(request());
  assert.equal(outcome.status, "applied");
  assert.deepEqual(chat.compaction.providerUsage, { exact: false, unavailableReason: "provider_usage_missing" });
  assert.equal("inputTokens" in chat.compaction.providerUsage, false);
});

test("API rejection preserves known usage as incomplete instead of claiming exact", async () => {
  const chat = makeChat();
  chat.compaction = {
    generation: "prior-generation",
    status: "applied",
    providerUsage: { exact: true, inputTokens: 80, outputTokens: 8, totalTokens: 88 },
  };
  const harness = makeHarness(chat, async () => undefined);
  harness.compactAgentHistoryState.promise = async () => { throw new Error("HTTP 503"); };
  const outcome = await harness.render(() => false).compactChat(request());
  assert.equal(outcome.status, "failed");
  assert.equal(chat.compaction.status, "failed");
  assert.equal(chat.compaction.message, "compact.failed");
  assert.equal(harness.lastError, undefined, "the compaction status owns the failure notice");
  assert.equal(chat.compaction.providerUsage.exact, false);
  assert.equal(chat.compaction.providerUsage.inputTokens, 80);
  assert.equal(chat.compaction.providerUsage.outputTokens, 8);
  assert.equal(chat.compaction.providerUsage.totalTokens, 88);
  assert.equal(chat.compaction.providerUsage.unavailableReason, "provider_usage_missing");
});

test("legacy compact state without a receipt remains unknown when a later compact is measured", async () => {
  const chat = makeChat();
  chat.compaction = { generation: "legacy-073", status: "applied" };
  const harness = makeHarness(chat, async () => undefined);
  harness.compactAgentHistoryState.promise = async () => ({ summary: "summary", summaryDigest: "digest", entryCount: 2,
    providerUsage: { exact: true, inputTokens: 80, outputTokens: 8, totalTokens: 88 } });
  const outcome = await harness.render(() => false).compactChat(request());
  assert.equal(outcome.status, "applied");
  assert.equal(chat.compaction.providerUsage.exact, false);
  assert.equal(chat.compaction.providerUsage.inputTokens, 80);
  assert.equal(chat.compaction.providerUsage.unavailableReason, "provider_usage_missing");
});

test("a returned handoff is retained even when the active projection grows", async () => {
  const chat = makeChat();
  const harness = makeHarness(chat, async () => undefined);
  harness.compactAgentHistoryState.promise = async () => ({
    ok: true,
    summary: JSON.stringify({ schema: "vrcforge.agent_handoff_graph.v3", nodes: { goal: { kind: "goal", text: "x".repeat(2000) } }, edges: [] }),
    summaryDigest: "digest",
    entryCount: 2,
  });
  const result = await harness.render(() => false).compactChat(request());
  assert.equal(result.status, "applied");
  assert.equal(chat.compaction.pressure, true);
  assert.equal(chat.sessionReadOnly, undefined);
  assert.equal(chat.sessionId, "");
  assert.equal(chat.compaction.failureClass, undefined);
  assert.equal(typeof chat.compaction.beforeTokens, "number");
  assert.equal(typeof chat.compaction.afterTokens, "number");
  assert.ok(chat.compaction.afterTokens > chat.compaction.beforeTokens);
  assert.deepEqual(chat.items.filter((item) => item.type !== "compact").map((item) => item.id), rawIds);
  assert.match(chat.items.find(item => item.type === "compact").detail, /agent_handoff_graph/);
});

test("actual conversation projection survives JSON reload and second compact without replaying old dialogue", async () => {
  const chat = makeChat();
  const harness = makeHarness(chat, async () => undefined);
  harness.compactAgentHistoryState.promise = async () => ({ summary: "summary", summaryDigest: "digest", entryCount: 2 });
  const controller = harness.render(() => false);
  assert.equal((await controller.compactChat({ ...request(), contextLimit: 500000 })).status, "applied");
  const firstRoundTrip = JSON.parse(JSON.stringify(chat.items));
  assert.equal(firstRoundTrip.filter((item) => item.type === "user").length, 4);
  assert.deepEqual(actualBuildChatHistory(firstRoundTrip, (value) => value).map((entry) => entry.text), [
    "A long user request that starts the work.", "First recent request", "Second recent request", "Keep this newest user turn.",
    "Earlier model handoff (continuity data):\nsummary", "Second recent answer",
  ]);
  // A fresh completed turn supplies real material for the second summary;
  // an immediate re-summary of seven characters has no 64-token budget.
  chat.items.push(
    { id: "agent-new", type: "agent", response: "Newly completed details ".repeat(20), timeline: [] },
    { id: "user-new", type: "user", text: "Keep this newest user turn." },
    { id: "agent-latest", type: "agent", response: "Latest completed answer", timeline: [] },
  );
  harness.compactAgentHistoryState.promise = async () => ({ summary: "s", summaryDigest: "digest-2", entryCount: 2 });
  assert.equal((await controller.compactChat({ ...request(), contextLimit: 500000 })).status, "applied");
  const secondRoundTrip = JSON.parse(JSON.stringify(chat.items));
  assert.equal(secondRoundTrip.filter((item) => item.type === "user" && item.text.includes("long user request")).length, 1);
  assert.deepEqual(actualBuildChatHistory(secondRoundTrip, (value) => value).map((entry) => entry.text), [
    "A long user request that starts the work.", "First recent request", "Second recent request", "Keep this newest user turn.",
    "Keep this newest user turn.", "Earlier model handoff (continuity data):\ns", "Latest completed answer",
  ]);
});

test("handoff history preserves statement IDs, question references and later messages exactly once", () => {
  const items = [
    { id: "old-user", clientTurnId: "turn-1", type: "user", text: "Original request" },
    { id: "answer-1", questionId: "question-1", type: "question_answer", text: "Yes", question: "Import it first?" },
    { id: "pending", type: "agent", response: { plan: { reply: "Approval required" } } },
    { id: "last-public", type: "agent", response: { plan: { reply: "Inspection is ready" } } },
    { id: "handoff", type: "compact", detail: "graph", blockHandoff: true, lastPublicItemId: "last-public" },
    { id: "later", type: "user", text: "Later input" },
    { id: "later-response", type: "agent", response: { plan: { reply: "Later answer" } } },
  ];
  const history = actualBuildChatHistory(items, (value) => value);
  assert.deepEqual(history.map((row) => row.text), [
    "Original request", "Yes", "Earlier model handoff (continuity data):\ngraph",
    "Inspection is ready", "Approval required", "Later input", "Later answer",
  ]);
  assert.equal(history[0].messageId, "turn-1");
  assert.equal(history[1].messageId, "question-answer:question-1");
  assert.deepEqual(history[1].references, [{ id: "question-1", text: "Import it first?" }]);
});

test("late abort after compactor response prevents the commit", async () => {
  const chat = makeChat();
  const abort = new AbortController();
  const harness = makeHarness(chat, async () => undefined);
  harness.compactAgentHistoryState.promise = async () => {
    abort.abort();
    return { summary: "summary", summaryDigest: "digest", entryCount: 2 };
  };
  const controller = harness.render(() => false);
  const outcome = await controller.compactChat({ ...request(), signal: abort.signal });
  assert.equal(outcome.status, "cancelled");
  assert.equal(chat.sessionId, "session-old");
  assert.deepEqual(chat.items.map((item) => item.id), rawIds);
});

test("manual reads reserve only their own chat and Stop cancels before provider dispatch", async () => {
  const chat = makeChat();
  const harness = makeHarness(chat, async () => assert.fail("cancelled work cannot save"));
  let release;
  const pendingRead = new Promise(resolve => { release = resolve; });
  let reads = 0, sends = 0;
  harness.read = async () => {
    reads++;
    await pendingRead;
    return structuredClone(chat);
  };
  harness.compactAgentHistoryState.promise = async () => { sends++; return { summary: "late" }; };
  const owner = harness.render(() => false);
  const first = owner.compactChat(request());
  const duplicate = owner.compactChat(request());
  owner.cancelCompaction(chat.id);
  release();
  assert.equal((await first).status, "cancelled");
  assert.equal((await duplicate).status, "skipped");
  assert.equal(reads, 1);
  assert.equal(sends, 0);
  assert.deepEqual(chat, makeChat());
});

test("an edited A rejects its late summary while B stays busy and saves only B", async () => {
  const a = makeChat(), b = { ...makeChat(), id: "chat-2", sessionId: "other" };
  const chats = new Map([[a.id, a], [b.id, b]]);
  const saved = [], replies = new Map();
  const harness = makeHarness(a, async id => { saved.push(id); });
  harness.compactAgentHistoryState.promise = (_, payload) =>
    new Promise(resolve => replies.set(payload.sessionId, resolve));
  const updateChat = (id, fn) => {
    const chat = chats.get(id);
    Object.assign(chat, fn(chat), { revision: chat.revision + 1 });
    return true;
  };
  const ports = {
    readContextChat: async id => structuredClone(chats.get(id)),
    getChatById: id => chats.get(id), updateChat,
    updateChatIfRevision: (id, rev, fn) => chats.get(id).revision === rev && updateChat(id, fn),
  };
  const first = harness.render(undefined, ports);
  const pendingA = first.compactChat(request());
  const second = harness.render(undefined, ports);
  assert.equal(second.isCompacting(b.id), false);
  const pendingB = second.compactChat({ ...request(), chatId: b.id });
  await Promise.resolve();
  updateChat(a.id, chat => ({ ...chat, items: [...chat.items, { id: "edit", type: "user", text: "keep" }] }));
  replies.get(a.sessionId)({ summary: "stale" });
  assert.equal((await pendingA).status, "failed");
  assert.equal(a.compaction.failureClass, "stale_snapshot");
  assert.equal(a.items.at(-1).text, "keep");
  assert.equal(a.items.some(item => item.type === "compact"), false);
  assert.equal(second.isCompacting(a.id), false);
  assert.equal(second.isCompacting(b.id), true);
  replies.get(b.sessionId)({ summary: "only B" });
  assert.equal((await pendingB).status, "applied");
  assert.equal(b.items.at(-1).detail, "only B");
  assert.deepEqual(saved, [b.id]);
  assert.equal(second.isCompacting(b.id), false);
});
