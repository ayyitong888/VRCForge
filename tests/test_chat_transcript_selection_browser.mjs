import assert from "node:assert/strict";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { build } from "esbuild";

const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const cold = { id: "cold", sessionId: "cold-session", title: "Existing cold conversation", projectPath: "", projectType: "general",
  revision: 0, createdAt: "2026-01-01T00:00:00Z", updatedAt: "2026-01-01T00:00:00Z" };
const message = { id: "cold-message", type: "user", text: "Authority returned this page" };
const source = { storeId: "chat.app", scope: "app", exists: true, digest: "a".repeat(64), status: "ok" };
const heldCatalog = Promise.withResolvers();
const slow = { ...cold, id: "slow", sessionId: "slow-session", title: "Another conversation" };
const readingSlow = Promise.withResolvers();
const releaseSlow = Promise.withResolvers();
let slowReads = 0;
let catalogReads = 0;
let posts = 0;
const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import React from "react";
    import {createRoot} from "react-dom/client";
    import i18n from "i18next";
    import {initReactI18next} from "react-i18next";
    import {useChatSessions} from "./src/hooks/use-chat-sessions";
    await i18n.use(initReactI18next).init({lng:"en",resources:{en:{translation:{}}}});
    function Fixture(){
      const sessions=useChatSessions({endpoint:location.origin,activeView:"chat",runtimeConnected:true,projectPrefsReady:true,
        projectPaths:[],customProjectPaths:[],activeProjectPath:"",setActiveProjectPath:()=>{},setActiveView:()=>{},setError:()=>{},
        expandProjectGroup:()=>{},initialChatState:{chats:[],activeChatId:""}});
      window.testApi=sessions;
      return <pre id="state">{JSON.stringify({title:sessions.selectedChatTitle || "",pending:sessions.activeChatPending,
        displayId:sessions.displayChat?.id ?? null,previewId:sessions.previewChat?.id ?? null,active:sessions.activeChat,
        chats:sessions.chats})}</pre>;
    }
    createRoot(document.getElementById("root")).render(<Fixture/>);
  ` }, bundle: true, write: false, format: "esm", jsx: "automatic", define: { "process.env.NODE_ENV": '"test"' },
});
const server = createServer(async (request, response) => {
  const url = new URL(request.url, "http://127.0.0.1");
  if (url.pathname === "/fixture.js") {
    response.setHeader("Content-Type", "text/javascript");
    response.end(bundle.outputFiles[0].text);
    return;
  }
  response.setHeader("Content-Type", "application/json");
  if (url.pathname === "/api/app/chats" && request.method === "GET" && url.searchParams.get("catalog") === "1") {
    await heldCatalog.promise;
    catalogReads++;
    response.end(JSON.stringify({ ok: true, entries: [cold, slow].map(chat => ({ ...chat, sourceProjectPath: "", sourceStoreId: source.storeId })),
      sources: [source], recoveries: [], pendingChatIds: [], writeBlocked: false }));
    return;
  }
  if (url.pathname === "/api/app/chats" && url.searchParams.get("chatId") === slow.id) {
    if (!url.searchParams.has("owner") && ++slowReads === 1) {
      readingSlow.resolve();
      await releaseSlow.promise;
    }
    response.end(JSON.stringify({ ok: true, chats: [{ ...slow, items: [{ ...message, id: "slow-message" }] }],
      itemOrder: ["slow-message"], sourceRevision: source, hasOlder: false, nextBefore: null,
      chatDigests: { slow: "b".repeat(64) }, chatMetadataShapes: { slow: { title: true } } }));
    return;
  }
  if (url.pathname === "/api/app/chats" && request.method === "GET" && url.searchParams.get("chatId") === "cold") {
    response.end(JSON.stringify({ ok: true, chats: [{ ...cold, items: [message] }], sourceRevision: source,
      hasOlder: false, nextBefore: null }));
    return;
  }
  if (url.pathname.startsWith("/api/app/chats") && request.method === "POST") {
    posts += 1;
    response.end(JSON.stringify({ ok: true, sourceRevisions: [source] }));
    return;
  }
  response.setHeader("Content-Type", "text/html; charset=utf-8");
  response.end('<div id="root"></div><script type="module" src="/fixture.js"></script>');
});
await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
let browser;
try {
  browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  const context = await browser.newContext();
  const page = await context.newPage();
  await page.goto(`http://127.0.0.1:${server.address().port}`);
  await page.evaluate(chat => localStorage.setItem("vrcforge_chat_sidebar_cache", JSON.stringify([chat])), cold);
  await page.reload();
  page.setDefaultTimeout(5000);
  await page.waitForFunction(() => window.testApi?.sidebarChats.some(chat => chat.id === "cold"));
  const open = id => page.evaluate(id => window.testApi.openChat(window.testApi.sidebarChats.find(row => row.id === id)), id);
  await open("cold");
  await page.waitForFunction(() => window.testApi.activeChatId === "cold");
  const beforeAuthority = JSON.parse(await page.locator("#state").textContent());
  assert.equal(beforeAuthority.title, cold.title, "the selected cached sidebar row keeps its title during cold authority loading");
  assert.equal(beforeAuthority.pending, true);
  assert.equal(beforeAuthority.displayId, null, "cached metadata cannot enter the authoritative display chat");
  assert.equal(beforeAuthority.previewId, null, "sidebar metadata alone does not fabricate a history page");
  assert.equal(beforeAuthority.active, null);
  assert.deepEqual(beforeAuthority.chats, []);
  assert.equal(posts, 0, "selecting a cached row never creates a save candidate");

  heldCatalog.resolve();
  await page.waitForFunction(() => window.testApi?.displayChat?.items?.[0]?.id === "cold-message");
  const afterAuthority = JSON.parse(await page.locator("#state").textContent());
  assert.equal(afterAuthority.title, cold.title);
  assert.equal(afterAuthority.displayId, "cold");
  assert.equal(afterAuthority.pending, false);
  assert.equal(posts, 0, "reading the confirmed page remains read-only");
  const initialCatalogReads = catalogReads;
  await open("slow");
  await readingSlow.promise;
  assert.equal(await page.evaluate(() => window.testApi.selectedChatTitle), slow.title, "catalog title precedes the page");
  await open("cold");
  await page.waitForFunction(() => window.testApi.displayChat?.id === "cold");
  releaseSlow.resolve();
  await page.evaluate(() => window.testApi.startRenameChat(window.testApi.sidebarChats.find(row => row.id === "slow")));
  await page.waitForFunction(() => window.testApi.renamingChatId === "slow");
  await page.evaluate(() => window.testApi.setRenameDraft("My manual title"));
  await page.waitForFunction(() => window.testApi.renameDraft === "My manual title");
  await page.evaluate(() => window.testApi.commitRenameChat());
  await page.waitForFunction(() => window.testApi.getChatById("slow")?.titleSource === "manual");
  assert.equal(await page.evaluate(() => window.testApi.displayChat.id), "cold", "the late page cannot replace the selected chat");
  await open("slow");
  await page.waitForFunction(() => window.testApi.displayChat?.items[0]?.id === "slow-message");
  assert.equal(await page.evaluate(() => window.testApi.selectedChatTitle), "My manual title", "reopening an old page preserves a manual title");
  assert.equal(catalogReads, initialCatalogReads, "switching known chats does not reload the catalog");
  console.log("PASS cold title, read-only paging, stale selection and manual rename across navigation");
} finally {
  heldCatalog.resolve();
  releaseSlow.resolve();
  await browser?.close();
  server.closeAllConnections();
  await new Promise(resolve => server.close(resolve));
}
