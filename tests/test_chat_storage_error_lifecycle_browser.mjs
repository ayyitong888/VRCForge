import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { build } from "esbuild";
import jsonPatch from "fast-json-patch";

const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const bundle = await build({
  stdin: {
    resolveDir: process.cwd(),
    loader: "tsx",
    contents: `
      import React, {useState} from "react";
      import {createRoot} from "react-dom/client";
      import i18n from "i18next";
      import {initReactI18next} from "react-i18next";
      import {useChatSessions} from "./src/hooks/use-chat-sessions";
      import {WorkspaceHeader} from "./src/components/workspace/workspace-header";
      await i18n.use(initReactI18next).init({lng:"en",resources:{en:{translation:{
        chat:{sessionSaveBlocked:"SAVE_BLOCKED",sessionSaveConflict:"CHAT_SAVE_CONFLICT",sessionConcurrentConflict:"CHAT_CONCURRENT_CONFLICT",sessionRecoveryBlocked:"CHAT_RECOVERY_BLOCKED"},
        header:{newTask:"New task",reconnect:"Reconnect",reconnecting:"Reconnecting"},
        doctor:{retry:"Retry",retrying:"Retrying"},
        common:{dismiss:"Dismiss"},sidebar:{doctor:"Doctor",optimization:"Optimization",skills:"Skills",settings:"Settings"},encryption:{protection:"Protection"}
      }}}});
      const noop=()=>{};
      function Fixture(){
        const [error,setError]=useState("");
        const sessions=useChatSessions({endpoint:location.origin,activeView:"chat",runtimeConnected:true,projectPrefsReady:true,projectPaths:[],customProjectPaths:[],activeProjectPath:"",setActiveProjectPath:noop,setActiveView:noop,setError,expandProjectGroup:noop,initialChatState:{chats:[],activeChatId:""}});
        window.testApi={sessions,setError};
        return <><WorkspaceHeader activeProjectLabel="" activeView="chat" activeChatTitle="Chat" theme="light" showDoctorStartupPrompt={false} hasStartupIssue={false} healthErrors={0} healthWarnings={0} startupIssue="" loadingDoctor={false} loading={false} error={error} chatStorageError={sessions.chatStorageError?.message || ""} chatStorageOwnerTitle={sessions.chatStorageError?.ownerTitle} onToggleTheme={noop} onOpenDoctor={noop} onRetryStartupOrHealth={noop} onDismissDoctorPrompt={noop} onStartRuntime={noop} onRetryChatStorage={()=>{void sessions.retryChatStorage().catch(()=>undefined)}}/><pre id="state">{JSON.stringify({error,chatStorageError:sessions.chatStorageError||null})}</pre></>;
      }
      createRoot(document.getElementById("root")).render(<Fixture/>);
    `,
  },
  bundle: true,
  write: false,
  format: "esm",
  jsx: "automatic",
  define: { "process.env.NODE_ENV": '"test"' },
});

const makeChat = () => ({
  id: "chat",
  sessionId: "session",
  title: "Original title",
  projectPath: "",
  projectType: "general",
  revision: 0,
  createdAt: "2026-01-01T00:00:00Z",
  updatedAt: "2026-01-01T00:00:00Z",
  items: [{ id: "user-1", type: "user", text: "Original title" }],
});
let chats = [makeChat()];
const posts = [];
const postStatuses = [409, 409, 200];
const saveReceipts = new Map();
let delayNextSaveResponse = false;
let releaseDelayedSaveResponse;
const digest = () => Object.fromEntries(chats.map((chat) => [chat.id, createHash("sha256").update(JSON.stringify(chat)).digest("hex")]));
const source = () => ({ storeId: "chat.app", scope: "app", exists: true, digest: digest().chat, status: "ok" });
const shapeOf = (value) => value && typeof value === "object" && !Array.isArray(value)
  ? Object.fromEntries(Object.entries(value).filter(([key]) => key !== "items").map(([key, child]) => [key, shapeOf(child)]))
  : true;

const server = createServer(async (request, response) => {
  if (request.url === "/fixture.js") {
    response.setHeader("Content-Type", "text/javascript");
    response.end(bundle.outputFiles[0].text);
    return;
  }
  if (request.url === "/fixture/state") {
    response.setHeader("Content-Type", "application/json");
    response.end(JSON.stringify({ postCount: posts.length, posts }));
    return;
  }
  if (request.url?.startsWith("/api/app/chats") && request.method === "GET") {
    response.setHeader("Content-Type", "application/json");
    if (new URL(request.url, "http://localhost").searchParams.get("catalog") === "1") {
      const { items, ...metadata } = chats[0];
      response.end(JSON.stringify({ ok: true, entries: [{ ...metadata, sourceProjectPath: "", sourceStoreId: source().storeId }],
        sources: [source()], recoveries: [], writeBlocked: false, pendingChatIds: ["chat"] }));
      return;
    }
    response.end(JSON.stringify({ ok: true, chats, count: chats.length, sourceRevision: source(), hasOlder: false,
      itemOrder: chats[0].items.map((item) => item.id),
      chatDigests: digest(), chatMetadataShapes: Object.fromEntries(chats.map((chat) => [chat.id, shapeOf(chat)])) }));
    return;
  }
  if ((request.url === "/api/app/chats" || request.url === "/api/app/chats/single") && request.method === "POST") {
    let raw = "";
    for await (const chunk of request) raw += chunk;
    const body = JSON.parse(raw);
    const status = postStatuses.shift() ?? 200;
    const targetId = body.chatId || body.chat?.id || body.chats?.[0]?.id;
    posts.push({ status, chatSaveId: body.chatSaveId, chatOriginId: body.chatOriginId,
      requestedIds: body.chats?.map((chat) => chat.id) || [targetId], patchIds: Object.keys(body.chatPatches || {}) });
    if (status === 409) {
      response.statusCode = 409;
      response.setHeader("Content-Type", "application/json");
      response.end(JSON.stringify({ detail: "stale chat storage revision" }));
      return;
    }
    if (saveReceipts.has(body.chatSaveId)) {
      response.setHeader("Content-Type", "application/json");
      response.end(JSON.stringify(saveReceipts.get(body.chatSaveId)));
      return;
    }
    if (Array.isArray(body.chats)) {
      chats = body.chats;
    } else {
      const index = chats.findIndex((chat) => chat.id === targetId);
      const current = chats[index];
      if (body.chat) chats[index] = body.chat;
      else if (body.chatPatch && current) {
        const patch = body.chatPatch;
        let saved = jsonPatch.applyPatch(current, patch.metadataPatch || [], true, false).newDocument;
        const byId = new Map(saved.items.map((item) => [item.id, item]));
        saved.items = patch.itemOrder.map((id) => patch.newItems[id] ??
          jsonPatch.applyPatch(byId.get(id), patch.itemPatches[id] || [], true, false).newDocument);
        chats[index] = saved;
      }
    }
    response.setHeader("Content-Type", "application/json");
    const receipt = { ok: true, sourceRevisions: [source()], chatDigests: digest(),
      chatMetadataShapes: Object.fromEntries(chats.map((chat) => [chat.id, shapeOf(chat)])) };
    if (body.chatSaveId) saveReceipts.set(body.chatSaveId, receipt);
    if (delayNextSaveResponse) {
      delayNextSaveResponse = false;
      await new Promise((resolve) => { releaseDelayedSaveResponse = resolve; });
    }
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
  await page.route("**/*", (route) => route.request().url().startsWith(origin) ? route.continue() : route.abort());
  await page.goto(origin);
  await page.waitForFunction(() => window.testApi?.sessions?.chatStorageReady === true && window.testApi.sessions.chats.length === 1);
  await page.evaluate(() => {
    window.testApi.setError("UNRELATED_ERROR");
    window.testApi.sessions.updateChat("chat", (chat) => ({ ...chat, title: "Local edit" }));
  });
  await page.waitForFunction(() => document.querySelector("#state")?.textContent.includes("CHAT_SAVE_CONFLICT"));
  const afterRejection = await page.evaluate(async () => ({
    ...JSON.parse(document.querySelector("#state").textContent),
    server: await fetch("/fixture/state").then((response) => response.json()),
  }));
  assert.equal(afterRejection.server.postCount, 2, `the save receives a 409 and one reconcile retry: ${JSON.stringify(afterRejection)}`);
  assert.equal(afterRejection.error, "UNRELATED_ERROR", "chat autosave failure must not replace an unrelated App error");
  assert.equal(afterRejection.chatStorageError?.kind, "save", "the failed chat save is owned by the chat storage hook");
  assert.equal(afterRejection.chatStorageError?.message, "CHAT_SAVE_CONFLICT");

  await page.getByRole("button", { name: "Retry" }).click();
  await page.waitForFunction(() => document.querySelector("#state")?.textContent.includes('"chatStorageError":null'));
  const afterRecovery = await page.evaluate(() => ({
    error: JSON.parse(document.querySelector("#state").textContent).error,
    chatStorageError: JSON.parse(document.querySelector("#state").textContent).chatStorageError,
    alertText: [...document.querySelectorAll('[role="alert"]')].map((alert) => alert.textContent),
  }));
  assert.equal(afterRecovery.error, "UNRELATED_ERROR", "successful storage reload must not clear unrelated App errors");
  assert.equal(afterRecovery.chatStorageError, null, "successful reload and save clear the resolved chat save error");
  assert.equal(afterRecovery.alertText.some((text) => text.includes("CHAT_SAVE_CONFLICT")), false);
  assert.equal(afterRecovery.alertText.some((text) => text.includes("UNRELATED_ERROR")), true);
  assert.deepEqual(posts.map((post) => post.status), [409, 409, 200]);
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
  delayNextSaveResponse = true;
  const uncertainPostIndex = posts.length;
  await page.evaluate(() => {
    window.testApi.sessions.updateChat("chat", (chat) => ({ ...chat, title: "Timed out save" }));
    window.timedOutSave = window.testApi.sessions.persistChatsNow().then(() => "resolved", () => "rejected");
  });
  await page.waitForFunction(() => JSON.parse(document.querySelector("#state").textContent).chatStorageError?.kind === "save");
  const timedOutState = await page.evaluate(async () => ({
    pending: await window.timedOutSave,
    alertText: [...document.querySelectorAll('[role="alert"]')].map((alert) => alert.textContent),
  }));
  assert.equal(timedOutState.pending, "rejected", "the timeout releases the save promise");
  assert.ok(timedOutState.alertText.some((text) => text.includes("chat.saveUnavailable")), "the timeout appears in the storage error banner");
  const uncertain = posts[uncertainPostIndex];
  await page.evaluate(() => {
    window.testApi.sessions.updateChat("chat", (chat) => ({ ...chat, title: "Saved after timeout" }));
    return window.testApi.sessions.persistChatsNow();
  });
  await page.waitForFunction(() => JSON.parse(document.querySelector("#state").textContent).chatStorageError === null);
  const recoveredAfterTimeout = await page.evaluate(() => ({
    chatStorageError: JSON.parse(document.querySelector("#state").textContent).chatStorageError,
    alertText: [...document.querySelectorAll('[role="alert"]')].map((alert) => alert.textContent),
  }));
  assert.equal(recoveredAfterTimeout.chatStorageError, null, "a confirmed retry and newer revision clear the timeout banner");
  assert.equal(recoveredAfterTimeout.alertText.some((text) => text.includes("chat.saveUnavailable")), false);
  assert.equal(posts[uncertainPostIndex + 1].chatSaveId, uncertain.chatSaveId, "unknown completion retries with the same chatSaveId");
  assert.equal(posts[uncertainPostIndex + 1].chatOriginId, uncertain.chatOriginId, "unknown completion retries with the same chatOriginId");
  assert.notEqual(posts[uncertainPostIndex + 2].chatSaveId, uncertain.chatSaveId, "the newer revision gets its own save ID");
  assert.equal(chats[0].title, "Saved after timeout");
  releaseDelayedSaveResponse?.();
  await page.waitForTimeout(50);
  assert.equal(chats[0].title, "Saved after timeout", "the late original response does not change the newer revision");
  assert.ok(posts.every((post) => post.requestedIds.includes("chat")));
  console.log(JSON.stringify({ status: "passed", saveResponses: posts.map((post) => post.status),
    independentErrorPreserved: afterRecovery.error, recoveredChatStorageError: afterRecovery.chatStorageError }));
} finally {
  releaseDelayedSaveResponse?.();
  await browser?.close();
  server.closeAllConnections();
  await new Promise((resolve) => server.close(resolve));
}
