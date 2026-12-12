import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { createServer } from "node:http";
import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { build } from "esbuild";
import jsonPatch from "fast-json-patch";

const { chromium } = createRequire(import.meta.url)(
  process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright",
);
const bundle = await build({
  stdin: {
    resolveDir: process.cwd(),
    loader: "tsx",
    contents: `
import React from "react";
import { createRoot } from "react-dom/client";
import i18n from "i18next";
import { initReactI18next } from "react-i18next";
import { useChatSessions } from "./src/hooks/use-chat-sessions";
await i18n.use(initReactI18next).init({ lng: "en", resources: { en: { translation: {} } } });
const noop = () => {};
function Harness() {
  const sessions = useChatSessions({
    endpoint: location.origin, activeView: "chat", runtimeConnected: true, projectPrefsReady: true,
    projectPaths: [], customProjectPaths: [], activeProjectPath: "", setActiveProjectPath: noop,
    setActiveView: noop, setError: noop, expandProjectGroup: noop,
    initialChatState: { chats: [], activeChatId: "chat-fixture" },
  });
  window.sessions = sessions;
  return <div id="mounted" />;
}
window.__storageTrace = [];
const originalDebug = console.debug;
console.debug = (...args) => {
  if (args[0] === "[vrcforge:chat-storage]") window.__storageTrace.push(args[1]);
  else originalDebug(...args);
};
createRoot(document.getElementById("root")).render(<Harness />);
`,
  },
  bundle: true,
  write: false,
  format: "esm",
  jsx: "automatic",
  define: { "process.env.NODE_ENV": '"test"' },
  plugins: [{
    name: "chat-autosave-baseline-control",
    setup(builder) {
      builder.onLoad({ filter: /use-chat-storage\.ts$/ }, async (args) => {
        let contents = await readFile(args.path, "utf8");
        if (process.env.VRCFORGE_TEST_LEGACY_AUTOSAVE === "1") {
          contents = contents.replace(
            "      enqueueDebouncedChatSave();",
            '      void enqueueChatSave(true).catch((cause) => setChatSaveError(cause, t("chat.sessionSaveBlocked")));',
          );
        }
        if (process.env.VRCFORGE_TEST_LEGACY_AUTOSAVE_INTERVAL === "1") {
          // Restore just the pre-fix timer to isolate continuous-edit starvation.
          contents = contents
            .replace("const timer = window.setInterval(() => {", "const timer = window.setTimeout(() => {")
            .replace("return () => window.clearInterval(timer);", "return () => window.clearTimeout(timer);")
            .replace("}, [runtimeConnected, endpoint]);", "}, [chats, runtimeConnected, endpoint]);");
        }
        return { contents, loader: "tsx" };
      });
    },
  }],
});

let chat = {
  id: "chat-fixture", sessionId: "session-fixture", title: "start", projectPath: "", projectType: "general",
  revision: 0, createdAt: "2026-01-01T00:00:00Z", updatedAt: "2026-01-01T00:00:00Z",
  items: Array.from({length: 40}, (_, i) => ({id: `row-${i}`, type: "user", text: `message ${i}`})),
};
let rejectNext = false;
let fullReads = 0;
let rejectFullRead = false;
let postCount = 0;
const persistedTitles = [];
let hangNextSaveAttempts = 0;
const lateSaveReplies = [];
const completedSaveIds = new Map();
const saveBodies = [];
let releaseFirstPost;
let firstPostHeld;
const firstPostStarted = new Promise((resolve) => { firstPostHeld = resolve; });
const digest = () => createHash("sha256").update(JSON.stringify(chat)).digest("hex");
const source = () => ({ storeId: "chat.app", scope: "app", exists: true, digest: digest(), status: "ok" });
const shapeOf = (value) => value && typeof value === "object" && !Array.isArray(value)
  ? Object.fromEntries(Object.entries(value).filter(([key]) => key !== "items").map(([key, child]) => [key, shapeOf(child)]))
  : true;
function commitChatSave(body) {
  assert.equal(body.chatId, chat.id);
  if (body.chatPatch?.baseDigest !== digest()) return undefined;
  assert.deepEqual(body.sourceRevisions, [source()]);
  chat = jsonPatch.applyPatch(chat, body.chatPatch.metadataPatch, true, false).newDocument;
  const byId = new Map(chat.items.map(item => [item.id, item]));
  for (const id of Object.keys(body.chatPatch.newItems)) assert.ok(!byId.has(id), "existing row must be patched");
  chat.items = body.chatPatch.itemOrder.map(id => body.chatPatch.newItems[id] ??
    jsonPatch.applyPatch(byId.get(id), body.chatPatch.itemPatches[id] ?? [], true, false).newDocument);
  persistedTitles.push(chat.title);
  return {
    ok: true, sourceRevisions: [source()], chatDigests: { [chat.id]: digest() },
    chatMetadataShapes: { [chat.id]: shapeOf(chat) },
  };
}
const server = createServer(async (request, response) => {
  const url = new URL(request.url, "http://127.0.0.1");
  if (request.url === "/fixture.js") {
    response.setHeader("Content-Type", "text/javascript");
    response.end(bundle.outputFiles[0].text);
    return;
  }
  if (url.pathname === "/api/app/chats" && request.method === "GET") {
    const { items, ...metadata } = chat;
    const catalog = url.searchParams.get("catalog") === "1";
    assert.ok(catalog || url.searchParams.get("chatId") === chat.id);
    const complete = url.searchParams.has("full");
    const requestedIds = new Set(JSON.parse(url.searchParams.get("ownerItems") || "[]"));
    if (complete) fullReads++;
    response.setHeader("Content-Type", "application/json");
    if (complete && rejectFullRead) {
      response.writeHead(409, { "Content-Type": "application/json" }).end('{"detail":{"code":"chat_turn_source_unavailable","itemId":"row-38"}}');
      return;
    }
    response.end(JSON.stringify(catalog ? {
      ok: true, entries: [{ ...metadata, sourceProjectPath: "", sourceStoreId: source().storeId }],
      sources: [source()], recoveries: [], writeBlocked: false, pendingChatIds: [],
    } : {
      ok: true, chats: [{ ...chat, items: complete ? items : items.filter((item, index) =>
        index >= items.length - 12 || requestedIds.has(item.id)) }], sourceRevision: source(),
      hasOlder: true, nextBefore: "older", itemOrder: items.map(item => item.id),
      chatDigests: { [chat.id]: digest() }, chatMetadataShapes: { [chat.id]: shapeOf(chat) },
    }));
    return;
  }
  if (url.pathname === "/fixture/state") {
    response.setHeader("Content-Type", "application/json");
    response.end(JSON.stringify({ postCount, title: chat.title, itemCount: chat.items.length, persistedTitles }));
    return;
  }
  if (url.pathname === "/api/app/chats/single" && request.method === "POST") {
    let raw = "";
    for await (const chunk of request) raw += chunk;
    const body = JSON.parse(raw);
    postCount += 1;
    saveBodies.push({ chatOriginId: body.chatOriginId, chatSaveId: body.chatSaveId, title: body.chat?.title || body.chatPatch?.metadataPatch?.[0]?.value });
    if (completedSaveIds.has(body.chatSaveId)) {
      response.setHeader("Content-Type", "application/json");
      response.end(JSON.stringify(completedSaveIds.get(body.chatSaveId)));
      return;
    }
    if (rejectNext) {
      rejectNext = false;
      response.writeHead(500, {"Content-Type": "application/json"}).end('{"detail":"fixture write failed"}');
      return;
    }
    if (postCount === 1) {
      firstPostHeld();
      await new Promise((resolve) => { releaseFirstPost = resolve; });
    }
    if (hangNextSaveAttempts > 0) {
      hangNextSaveAttempts -= 1;
      const receipt = commitChatSave(body);
      assert.ok(receipt, "the uncertain save commits before its response is lost");
      completedSaveIds.set(body.chatSaveId, receipt);
      await new Promise((resolve) => lateSaveReplies.push({ body, response, receipt, resolve }));
      response.setHeader("Content-Type", "application/json");
      response.end(JSON.stringify(receipt));
      return;
    }
    const receipt = commitChatSave(body);
    if (!receipt) {
      response.writeHead(409, {"Content-Type": "application/json"}).end('{"detail":"stale chat storage revision"}');
      return;
    }
    response.setHeader("Content-Type", "application/json");
    completedSaveIds.set(body.chatSaveId, receipt);
    response.end(JSON.stringify(receipt));
    return;
  }
  response.setHeader("Content-Type", "text/html");
  response.end('<div id="root"></div><script type="module" src="/fixture.js"></script>');
});

let browser;
try {
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  const page = await browser.newPage();
  const origin = `http://127.0.0.1:${server.address().port}`;
  await page.addInitScript(() => localStorage.setItem("vrcforge_developer_options_enabled", "true"));
  await page.addInitScript(() => {
    const realTimer = window.setTimeout.bind(window);
    window.leaveTimers = new Map();
    window.setTimeout = (fn, duration, ...args) => {
      const handle = realTimer(fn, duration, ...args);
      if (duration === 60000) window.leaveTimers.set(handle, fn);
      return handle;
    };
    const realClear = window.clearTimeout.bind(window);
    window.clearTimeout = handle => { window.leaveTimers.delete(handle); realClear(handle); };
    window.expireLeaves = () => {
      for (const [handle, fn] of [...window.leaveTimers]) { window.clearTimeout(handle); fn(); }
    };
  });
  await page.route("**/*", (route) => route.request().url().startsWith(origin) ? route.continue() : route.abort());
  await page.goto(origin);
  await page.waitForFunction(() => window.sessions?.chatStorageReady);
  await page.evaluate(() => window.sessions.loadChatOwner("chat-fixture"));
  assert.equal(await page.evaluate(() => window.sessions.getChatById("chat-fixture").items.length), 12);
  await page.evaluate(() => {
    const row = window.sessions.getChatById("chat-fixture").items.find(item => item.id === "row-38");
    window.previousTitleOnlyRow = new WeakRef(row);
  });
  const heap = await page.context().newCDPSession(page);
  await page.evaluate(() => window.sessions.updateChat("chat-fixture", (chat) => ({ ...chat, title: "v1" })));
  await firstPostStarted;
  await page.evaluate(() => window.sessions.setActiveChatId(""));
  await page.waitForFunction(() => window.leaveTimers.size > 0);
  await page.evaluate(() => window.sessions.setActiveChatId("chat-fixture"));
  await page.waitForFunction(() => window.leaveTimers.size === 0);
  await page.evaluate(() => window.sessions.setActiveChatId(""));
  await page.waitForFunction(() => window.leaveTimers.size > 0);
  await page.evaluate(() => window.expireLeaves());
  assert.equal(await page.evaluate(() => window.sessions.getChatById("chat-fixture").items.length), 0,
    "an in-flight title save owns no prior message bodies after the leave interval");
  await heap.send("HeapProfiler.collectGarbage");
  assert.equal(await page.evaluate(() => Boolean(window.previousTitleOnlyRow.deref())), false,
    "the old render and title save release the actual message object while the request is still pending");
  await heap.detach();
  for (let index = 2; index <= 5; index += 1) {
    await page.evaluate((title) => window.sessions.updateChat("chat-fixture", (chat) => ({ ...chat, title })), `v${index}`);
    await page.waitForTimeout(900);
  }
  assert.equal(postCount, 1, "stream-like updates during a slow save do not append one autosave per debounce interval");
  const saveStages = await page.evaluate(() => window.__storageTrace
    .filter((event) => event.kind === "save")
    .map((event) => ({ stage: event.stage, queueDepth: event.queueDepth })));
  assert.ok(saveStages.some((event) => event.stage === "enqueued"));
  assert.ok(saveStages.every((event) => event.queueDepth <= 1), `only the active save and one coalesced latest snapshot are retained: ${JSON.stringify(saveStages)}`);
  await page.evaluate(() => {
    window.barrierSettled = false;
    window.sessions.persistChatsNow().then(() => { window.barrierSettled = true; });
  });
  await page.waitForTimeout(100);
  assert.equal(await page.evaluate(() => window.barrierSettled), false, "explicit persistence remains pending behind the active write");
  releaseFirstPost();
  await page.waitForFunction(() => window.barrierSettled === true);
  assert.equal(postCount, 2, "the explicit barrier resolves only after its queued write reaches storage");
  assert.deepEqual(persistedTitles.slice(0, 2), ["v1", "v5"], "the barrier persisted every mutation made before it was requested");
  await page.waitForFunction(() => window.__storageTrace.filter((event) => event.kind === "save" && event.stage === "resolved").length >= 3);
  await page.waitForTimeout(150);
  assert.equal(postCount, 2, "the trailing autosave resolves without sending a patch already persisted by the barrier");
  assert.deepEqual(persistedTitles, ["v1", "v5"], "the coalesced save persists the newest chat revision exactly once");
  assert.equal(chat.title, "v5", "the coalesced write contains the newest chat snapshot");
  await page.waitForTimeout(1000);
  await page.evaluate(() => window.sessions.persistChatsNow());
  await page.waitForTimeout(200);

  // A continuous stream must still produce an interval autosave while edits
  // keep arriving. A trailing debounce would postpone every write until the
  // stream stops, leaving the latest messages vulnerable to a tray kill.
  const streamStartPostCount = postCount;
  let streamObservedPost = false;
  const streamStartedAt = Date.now();
  let streamIndex = 6;
  while (Date.now() - streamStartedAt < 2200) {
    await page.evaluate((title) => window.sessions.updateChat("chat-fixture", (chat) => ({ ...chat, title })), `v${streamIndex}`);
    streamIndex += 1;
    await page.waitForTimeout(80);
    if (postCount > streamStartPostCount) streamObservedPost = true;
  }
  assert.equal(streamObservedPost, true, "continuous edits receive a save before the stream stops");
  await page.waitForTimeout(900);
  assert.ok(postCount > streamStartPostCount, "the stream's latest snapshot reaches storage");
  assert.equal(chat.items.length, 40);
  await page.evaluate(() => window.sessions.setActiveChatId("chat-fixture"));
  await page.waitForFunction(() => window.sessions.displayChat?.items.length === 12);
  rejectNext = true;
  await page.evaluate(async () => {
    window.sessions.updateChat("chat-fixture", owner => ({ ...owner, items: owner.items.map(item =>
      item.id === "row-37" ? {...item, text: "edited while visible"} : item) }));
    try { await window.sessions.persistChatsNow(); throw new Error("missing failure"); }
    catch (cause) { if (cause.message === "missing failure") throw cause; }
    window.sessions.setActiveChatId("");
  });
  await page.waitForFunction(() => window.leaveTimers.size > 0);
  await page.evaluate(() => window.expireLeaves());
  assert.deepEqual(await page.evaluate(() => window.sessions.getChatById("chat-fixture").items.map(item => item.id)), ["row-37"]);
  await page.evaluate(async () => {
    window.sessions.appendToChat("chat-fixture", {id:"background-done", type:"user", text:"cold background receipt"});
    await window.sessions.persistChatsNow();
  });
  assert.equal(await page.evaluate(() => window.sessions.getChatById("chat-fixture").items.length), 0);
  assert.equal(fullReads, 0, "metadata, row editing, TTL, failure and cold completion never load the entire chat");
  assert.equal(chat.items.length, 41);
  assert.equal(chat.items[37].text, "edited while visible");
  assert.equal(chat.items.at(-1).id, "background-done");
  await page.evaluate(async () => {
    window.sessions.appendToChat("chat-fixture", {id:"row-2", type:"user", text:"late update to released row"});
    await window.sessions.persistChatsNow();
  });
  assert.equal(chat.items.length, 41);
  assert.equal(chat.items[2].text, "late update to released row");
  assert.equal(await page.evaluate(() => window.sessions.getChatById("chat-fixture").items.length), 0);
  await page.evaluate(() => window.sessions.setActiveChatId("chat-fixture"));
  await page.waitForFunction(() => window.sessions.displayChat?.items.at(-1)?.id === "background-done");
  assert.equal(await page.evaluate(async () => (await window.sessions.readContextChat("chat-fixture")).items.length), 41);
  assert.equal(fullReads, 1, "only the explicit model-context consumer reads all public messages");

  rejectFullRead = true;
  const contextFailure = await page.evaluate(async () => {
    try { await window.sessions.readContextChat("chat-fixture"); }
    catch (cause) { return { status: cause.status, code: cause.code, itemId: cause.detail?.itemId }; }
  });
  assert.deepEqual(contextFailure, { status: 409, code: "chat_turn_source_unavailable", itemId: "row-38" },
    "the context consumer receives the missing turn identity without losing the HTTP status");
  rejectFullRead = false;

  await page.evaluate(() => {
    const nativeFetch = window.fetch.bind(window);
    const nativeSetTimeout = window.setTimeout.bind(window);
    window.fetch = (input, init = {}) => {
      const url = typeof input === "string" ? input : input.url;
      return url.endsWith("/api/app/chats/single")
        ? nativeFetch(input, { ...init, signal: undefined })
        : nativeFetch(input, init);
    };
    window.setTimeout = (callback, delay, ...args) => nativeSetTimeout(callback, delay >= 29000 ? 80 : delay, ...args);
  });
  const firstUncertainPost = postCount;
  const uncertainSaveIndex = saveBodies.length;
  hangNextSaveAttempts = 1;
  await page.evaluate((title) => window.sessions.updateChat("chat-fixture", (owner) => ({ ...owner, title })), "uncertain-old");
  await page.waitForFunction(() => window.sessions.chatStorageError?.kind === "save", { timeout: 3000 });
  assert.equal(postCount, firstUncertainPost + 1, "the one stalled write times out and releases its queue slot");
  await page.evaluate(() => window.sessions.appendToChat("chat-fixture", {
    id: "after-timeout-message", type: "user", text: "saved after timeout",
  }));
  await page.evaluate(() => window.sessions.persistChatsNow());
  assert.equal(chat.items.filter((item) => item.id === "after-timeout-message").length, 1,
    "the subsequent message reaches storage exactly once");
  assert.equal(postCount, firstUncertainPost + 3, "the retry confirms the uncertain save before persisting the newer message");
  assert.equal(lateSaveReplies.length, 1);
  assert.equal(saveBodies[uncertainSaveIndex].chatSaveId, saveBodies[uncertainSaveIndex + 1].chatSaveId,
    "the retry retains the same chatSaveId");
  assert.equal(saveBodies[uncertainSaveIndex].chatOriginId, saveBodies[uncertainSaveIndex + 1].chatOriginId,
    "the retry retains the same chatOriginId");
  assert.notEqual(saveBodies[uncertainSaveIndex + 1].chatSaveId, saveBodies[uncertainSaveIndex + 2].chatSaveId,
    "the newer revision receives its own save ID");
  await page.waitForFunction(() => window.sessions.chatStorageError === null);
  assert.equal(await page.evaluate(() => window.sessions.chatStorageError), null, "the successful retry and new message clear the save banner");
  lateSaveReplies[0].resolve();
  await page.waitForTimeout(50);
  assert.equal(chat.items.filter((item) => item.id === "after-timeout-message").length, 1,
    "a late response cannot duplicate or overwrite the later stored revision");
  assert.equal(await page.evaluate(() => window.sessions.getChatById("chat-fixture").items
    .filter((item) => item.id === "after-timeout-message").length), 1,
    "a late response cannot duplicate or replace the current in-memory revision");
  console.log("chat autosave slow-write coalescing replay: ok");
} finally {
  releaseFirstPost?.();
  for (const late of lateSaveReplies) late.resolve();
  await browser?.close();
  server.closeAllConnections();
  await new Promise((resolve) => server.close(resolve));
}
