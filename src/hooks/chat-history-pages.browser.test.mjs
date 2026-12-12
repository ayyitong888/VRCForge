import assert from "node:assert/strict";
import { createServer } from "node:http";
import { readFile } from "node:fs/promises";
import { build } from "esbuild";
import { chromium } from "playwright";

const replay = process.env.VRCFORGE_BATCH2_CHAT_REPLAY
  ? JSON.parse(await readFile(process.env.VRCFORGE_BATCH2_CHAT_REPLAY, "utf8"))
  : undefined;
const session = replay?.run ?? { sessionId: "history-session", clientTurnId: "history-client", turnId: "history-turn", status: "completed" };
const timestamp = "2026-01-01T00:00:00Z";
const events = replay?.events ?? Array.from({ length: 410 }, (_, sequence) => ({
  timestamp, sequence, id: `event-${sequence}`, kind: "tool_result",
  payload: { tool: "fixture_tool", status: "completed", actionId: `action-${sequence}` },
}));
const source = { storeId: "chat.app", scope: "app", exists: true, status: "ok", digest: "a".repeat(64) };
const firstTimelinePage = Promise.withResolvers();
const heldOlderPage = Promise.withResolvers();
const requests = [];
const writes = [];
let holdOlder = false;
let heldSaveAck;
let rejectedOwner;
const records = new Map(["a", "b", "c"].map(id => [id, {
  id, title: `Chat ${id.toUpperCase()}`, projectPath: "", projectType: "general", revision: 0, lastViewedAt: "receipt",
  sessionId: id === "a" ? session.sessionId : `storage-${id}`, createdAt: timestamp, updatedAt: timestamp,
  items: Array.from({ length: 38 }, (_, index) => ({ id: `${id}-${index}`, type: "user", text: `${id} message ${index}`, createdAt: timestamp })),
}]));
records.get("b").attachmentPayloads = {};
records.get("b").compactedAttachmentRefs = [];
records.get("a").items.push({
  id: "receipt", type: "agent", createdAt: timestamp,
  response: { ...session, ...(replay?.terminal ?? { plan: { reply: "Terminal reply", nextStep: "done" }, timeline: events.slice(0, 12) }),
    timelineTruncated: true },
});
records.get("c").items.push({
  id: "other-receipt", type: "agent", createdAt: timestamp,
  response: { ...session, sessionId: records.get("c").sessionId, turnId: "requested-generation",
    plan: { reply: "Other terminal", nextStep: "done" }, timelineTruncated: true, timeline: [] },
});

const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
import React, { useRef, useState, useSyncExternalStore } from "react";
import { createRoot } from "react-dom/client";
import { useChatSessions } from "./src/hooks/use-chat-sessions";
import { useConversationScroll } from "./src/hooks/use-conversation-scroll";
import { buildTimelinePresentation } from "./src/lib/chat-timeline-presentation";
const noop = () => {};
const unsubscribed = () => noop;
const initialVersion = () => 0;
const paths = [];
const INITIAL = { chats: [], activeChatId: "a" };
function Fixture() {
  const sessions = useChatSessions({
    endpoint: location.origin, projectPaths: paths, customProjectPaths: paths, activeProjectPath: "",
    setActiveProjectPath: noop, setActiveView: noop, setError: noop, expandProjectGroup: noop,
    runtimeConnected: true, projectPrefsReady: true, activeView: "chat", initialChatState: INITIAL,
    chatContentVisible: false,
  });
  const end = useRef(null);
  const scroll = useConversationScroll({ chatKey: sessions.activeChatId, endRef: end,
    loadOlder: sessions.hasOlderChatMessages ? sessions.loadOlderChatMessages : undefined });
  const items = sessions.displayChat?.items ?? [];
  const terminal = items.find(item => item.type === "agent");
  const timelinePage = terminal && sessions.historyTimelinePageFor(terminal);
  const [opened, setOpened] = useState("");
  const expanded = timelinePage && timelinePage.key === opened;
  useSyncExternalStore(expanded ? timelinePage.subscribe : unsubscribed, expanded ? timelinePage.getVersion : initialVersion);
  const visible = expanded ? timelinePage.project(terminal) : terminal;
  const actionIds = visible ? buildTimelinePresentation(visible.timeline ?? visible.response.timeline ?? []).entries
    .flatMap(entry => entry.type === "batch" ? entry.invocations.map(invocation => invocation.actionId).filter(Boolean) : []) : [];
  window.state = { active: sessions.activeChatId, items: items.map(item => item.id),
    actionIds, truncated: terminal?.response.timelineTruncated, complete: timelinePage?.complete, timelineLoading: timelinePage?.loading === true,
    loaded: sessions.chats.map(chat => chat.id), storageError: sessions.chatStorageError };
  window.loadTimeline = () => {
    if (!timelinePage) return;
    setOpened(timelinePage.key);
    timelinePage.loadMore();
  };
  window.navigate = async id => {
    const target = await sessions.findPersistedChat(id);
    if (target) sessions.openChat(target);
    return Boolean(target);
  };
  window.append = async (id, suffix = "appended") => {
    const owner = await sessions.loadChatOwner(id);
    if (!owner) throw new Error("No complete owner");
    sessions.appendToChat(id, { id: id + "-" + suffix, type: "user", text: "A new message" });
    await sessions.persistChatsNow(id);
  };
  window.reportStorageFailure = message => sessions.reportChatSaveError(new TypeError(message));
  window.hydrate = id => sessions.loadChatOwner(id);
  return <div id="history" data-chat-history-scroll style={{ height: 250, overflow: "auto" }}
    onScroll={event => scroll.onScroll(event.currentTarget)}>
    {items.map(item => <p key={item.id} style={{ height: 48 }} data-conversation-item-id={item.id}>{item.text || "terminal"}</p>)}
    <div ref={end} />
  </div>;
}
createRoot(document.getElementById("root")).render(<Fixture />);
` },
  bundle: true, format: "esm", jsx: "automatic", write: false,
  define: { "process.env.NODE_ENV": '"test"' },
});

function json(response, payload) {
  response.setHeader("Content-Type", "application/json");
  response.end(JSON.stringify(payload));
}

const server = createServer(async (request, response) => {
  const url = new URL(request.url, "http://127.0.0.1");
  const query = Object.fromEntries(url.searchParams);
  if (url.pathname === "/fixture.js") {
    response.setHeader("Content-Type", "text/javascript");
    response.end(bundle.outputFiles[0].text);
  } else if (url.pathname === "/api/app/chats" && query.catalog) {
    const entries = [...records.values()].map(({ items: _items, ...chat }) => ({
      ...chat, sourceStoreId: source.storeId, sourceProjectPath: "",
    }));
    json(response, { ok: true, entries, sources: [source], recoveries: [], writeBlocked: false, pendingChatIds: [] });
  } else if (url.pathname === "/api/app/chats" && query.chatId) {
    requests.push(query);
    const chat = records.get(query.chatId);
    const end = query.before ? Number(query.before) : chat.items.length;
    const startIndex = query.full ? 0 : Math.max(0, end - 12);
    if (holdOlder && query.before && query.chatId === "a") await heldOlderPage.promise;
    const snapshot = { ok: true, chats: [{ ...chat, items: chat.items.slice(startIndex, end) }], sourceRevision: source,
      hasOlder: startIndex > 0, nextBefore: startIndex ? String(startIndex) : null };
    if (query.owner) snapshot.itemOrder = chat.items.map(item => item.id);
    if (query.full || query.owner) {
      snapshot.chatDigests = { [chat.id]: "b".repeat(64) };
      snapshot.chatMetadataShapes = { [chat.id]: Object.fromEntries(Object.keys(chat).filter(key => key !== "items").map(key => [key, true])) };
    }
    json(response, snapshot);
  } else if (url.pathname === "/api/app/agent/runs/timeline") {
    requests.push(query);
    if (query.sessionId === session.sessionId) {
      await firstTimelinePage.promise;
      const offset = Number(query.afterSequence);
      const page = events.filter(event => event.sequence >= offset).slice(0, 200);
      const nextSequence = page.at(-1).sequence + 1;
      json(response, { ok: true, run: session, events: page, nextSequence,
        hasMore: nextSequence <= events.at(-1).sequence });
    } else {
      json(response, { ok: true, run: { ...session, sessionId: query.sessionId, turnId: "different-generation" },
        events: [events[0]], nextSequence: 1, hasMore: false });
    }
  } else if (url.pathname === "/api/app/chats/single" && request.method === "POST") {
    const parts = [];
    for await (const part of request) parts.push(part);
    const body = JSON.parse(Buffer.concat(parts));
    writes.push(body);
    const id = body.chatId;
    if (id === rejectedOwner) {
      response.statusCode = 422;
      json(response, { detail: { code: "chat_record_invalid" } });
      return;
    }
    if (heldSaveAck) await heldSaveAck.promise;
    const chatMetadataShape = Object.fromEntries(Object.keys(records.get(id)).filter(key => key !== "items").map(key => [key, true]));
    json(response, { ok: true, count: 1, sourceRevisions: [source],
      chatDigests: { [id]: "c".repeat(64) }, chatMetadataShapes: { [id]: chatMetadataShape } });
  } else {
    response.setHeader("Content-Type", "text/html");
    response.end('<div id="root"></div><script type="module" src="/fixture.js"></script>');
  }
});

await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
let browser;
try {
  browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  const page = await browser.newPage();
  await page.addInitScript(() => {
    localStorage.setItem("vrcforge_developer_options_enabled", "true");
    window.queuedSaves = 0;
    window.storageErrors = [];
    const error = console.error;
    console.error = (label, cause) => {
      if (label === "Frontend chat storage failed." && cause instanceof Error) {
        window.storageErrors.push({ name: cause.name, message: cause.message, stack: cause.stack });
      }
      error(label, cause);
    };
    const debug = console.debug;
    console.debug = (label, details) => {
      if (label === "[vrcforge:chat-storage]" && details.kind === "save" && details.stage === "enqueued") window.queuedSaves++;
      debug(label, details);
    };
  });
  await page.goto(`http://127.0.0.1:${server.address().port}/`);
  await page.waitForFunction(() => window.state?.items.length === 12);
  const preview = await page.evaluate(() => window.state);
  assert.deepEqual(preview.loaded, [], "first paint has a read-only latest page");
  assert.equal(preview.items.at(-1), "receipt");
  assert.equal(preview.truncated, true, "the stored terminal remains visible before loading detail");
  assert.equal(requests.filter(query => query.afterSequence !== undefined).length, 0);

  await page.evaluate(() => window.loadTimeline());
  await page.waitForFunction(() => window.state?.timelineLoading);
  firstTimelinePage.resolve();
  await page.waitForFunction(() => !window.state?.timelineLoading);
  assert.equal(requests.filter(query => query.afterSequence !== undefined).length, 1);
  for (let requestedPage = 1; requestedPage < Math.ceil(events.length / 200); requestedPage += 1) {
    const nextResponse = page.waitForResponse(response => response.url().includes("/api/app/agent/runs/timeline"));
    await page.evaluate(() => window.loadTimeline());
    await nextResponse;
    await page.waitForFunction(() => !window.state?.timelineLoading);
  }
  await page.waitForFunction(() => window.state?.complete === true, undefined, { timeout: 4000 });
  const recovered = await page.evaluate(() => window.state);
  assert.ok(recovered.actionIds.includes(preview.actionIds[0]), "the first invocation remains readable after backfill");
  if (!replay) assert.deepEqual(recovered.actionIds, events.map(event => event.payload.actionId));
  const timelineReads = requests.filter(query => query.afterSequence !== undefined);
  assert.ok(timelineReads.every(query => query.sessionId === session.sessionId && query.clientTurnId === session.clientTurnId));
  assert.equal(timelineReads.length, Math.ceil(events.length / 200));
  console.log(`Cold terminal first paint and exact readback: ${preview.actionIds.length} -> ${recovered.actionIds.length} displayed tool actions in ${timelineReads.length} pages`);

  await page.locator("#history").evaluate(node => node.scrollTop = 0);
  await page.waitForFunction(() => window.state?.items.length === 24);
  assert.equal(requests.filter(query => query.chatId === "a" && query.before).length, 1);
  assert.equal(requests.find(query => query.chatId === "a" && query.before).before, "27");

  holdOlder = true;
  await page.locator("#history").evaluate(node => node.scrollTop = 0);
  await page.waitForFunction(() => document.querySelector("#history").scrollTop === 0);
  const beganOlder = Date.now();
  while (!requests.some(query => query.chatId === "a" && query.before === "15")) {
    if (Date.now() - beganOlder > 3000) throw new Error("The second, older A request did not start.");
    await new Promise(resolve => setTimeout(resolve, 20));
  }
  assert.equal(await page.evaluate(() => window.navigate("b")), true);
  await page.waitForFunction(() => window.state?.active === "b" && window.state.items.length === 12);
  heldOlderPage.resolve();
  assert.ok((await page.evaluate(() => window.state.items)).every(id => id.startsWith("b-")), "a late A page cannot enter B");
  assert.ok(!requests.some(query => query.full), "ordinary opens and scrolling do not ask for a full record");
  console.log("History cursor and switching: 12 initial rows, 24 after scrolling, late prior page isolated");

  assert.equal(await page.evaluate(() => window.navigate("c")), true);
  await page.waitForFunction(() => window.state?.active === "c" && window.state.items.length === 12);
  await page.evaluate(() => window.loadTimeline());
  const wrongGeneration = Date.now();
  while (!requests.some(query => query.sessionId === records.get("c").sessionId)) {
    if (Date.now() - wrongGeneration > 3000) throw new Error("The wrong-generation receipt test did not request an exact CID.");
    await new Promise(resolve => setTimeout(resolve, 20));
  }
  await page.waitForTimeout(80);
  assert.equal(await page.evaluate(() => window.state.truncated), true);
  assert.deepEqual(await page.evaluate(() => window.state.actionIds), []);
  assert.equal(writes.length, 0, "history paging and tool readback are read-only");

  assert.equal(await page.evaluate(() => window.navigate("b")), true);
  await page.waitForFunction(() => window.state?.active === "b" && window.state.items.length === 12);
  await page.evaluate(() => window.hydrate("b"));
  await page.waitForTimeout(900);
  assert.equal(writes.length, 0, "demand-loading an unchanged authority does not post");
  assert.equal(await page.evaluate(() => window.queuedSaves), 0, "equivalent empty legacy containers do not queue a save");
  await page.evaluate(() => window.append("b"));
  assert.equal(requests.filter(query => query.full).length, 0);
  assert.equal(requests.filter(query => query.owner).length, 1);
  assert.equal(writes.length, 1);
  assert.equal(writes[0].chatPatch.itemOrder.length, 39, "the save owns the complete order");
  assert.equal(writes[0].chatPatch.itemOrder[0], "b-0");
  assert.equal(writes[0].chatPatch.itemOrder.at(-1), "b-appended");
  console.log("Mutation CAS: one on-demand tail read and one patch preserving all 38 original items");

  await page.evaluate(() => window.reportStorageFailure("The archive could not be read"));
  await page.waitForFunction(() => window.state.storageError?.kind === "save");
  await page.evaluate(() => window.append("b", "after-error"));
  await page.waitForFunction(() => window.state.storageError === null);
  const captured = await page.evaluate(() => window.storageErrors.find(error => error.message === "The archive could not be read"));
  assert.equal(captured?.name, "TypeError");
  assert.match(captured?.stack, /TypeError: The archive could not be read\n\s+at /);

  heldSaveAck = Promise.withResolvers();
  const started = page.waitForRequest(request => request.url().endsWith("/api/app/chats/single"));
  await page.evaluate(() => { window.inflightSave = window.append("b", "inflight"); });
  await started;
  await page.evaluate(() => window.reportStorageFailure("A newer archive read failed"));
  await page.waitForFunction(() => window.state.storageError?.kind === "save");
  heldSaveAck.resolve();
  heldSaveAck = undefined;
  await page.evaluate(() => window.inflightSave);
  assert.equal(await page.evaluate(() => window.state.storageError?.kind), "save", "an older ACK cannot clear a newer error");

  rejectedOwner = "a";
  await assert.rejects(page.evaluate(() => window.append("a", "rejected")), /HTTP 422/);
  await page.evaluate(() => window.append("b", "after-other-owner-failed"));
  await page.waitForFunction(() => window.state.storageError?.ownerTitle === "Chat A");
  console.log("Chat storage diagnostics: exception and native stack submitted; successful ACK clears its warning and retains newer/other-chat errors");
} finally {
  heldSaveAck?.resolve();
  firstTimelinePage.resolve();
  heldOlderPage.resolve();
  await browser?.close();
  await new Promise(resolve => server.close(resolve));
}
