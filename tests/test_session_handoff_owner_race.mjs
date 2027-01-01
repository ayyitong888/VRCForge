import assert from "node:assert/strict";
import { build } from "esbuild";
import { chromium } from "playwright";

const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import React, { useState } from "react";
    import { createRoot } from "react-dom/client";
    import { useSessionHandoff } from "./src/hooks/use-session-handoff";
    const card = { id: "card-1", handoffId: "handoff-AB", type: "handoff_card", status: "pending_review" };
    const chats = [
      { id: "chat-B", projectPath: "C:/p", title: "B", items: [card] },
      { id: "chat-D", projectPath: "c:/p", title: "D", items: [] },
      { id: "chat-X", projectPath: "C:/other", title: "X", items: [] },
    ];
    const log = window.receipts = { updates: [], saved: [], released: [], navigation: [], closed: false };
    function View() {
      const [id, select] = useState("chat-B");
      const getChatById = id => chats.find(chat => chat.id === id);
      const handoff = useSessionHandoff(location.origin, {
        activeChatId: id, displayChat: getChatById(id), getChatById, sidebarChats: chats,
        projectItems: [{ path: "C:/p", name: "Project" }], titleFallback: "Session",
        closeSend: () => { log.closed = true; },
        persistChatsNow: async id => { log.saved.push(id); },
        loadChatOwner: async id => getChatById(id),
        readReleasedChatItems: async (id, ids) => { log.released.push([id, ids]); return [card]; },
        openCreatedConversation: async (id, only, mayNavigate) => log.navigation.push([id, only, mayNavigate()]),
        reportChatSaveError: error => { throw error; },
        updateChat: (id, update) => log.updates.push({
          id, restored: update({ items: [] }).items,
          retained: update({ items: [card, { id: "other", type: "user" }] }).items,
        }),
      });
      return <>
        <output>{JSON.stringify([handoff.targetChats, handoff.targetProjects])}</output>
        <button onClick={async () => {
          await handoff.beforeSend(id);
          await handoff.accept(card.handoffId);
          handoff.onCreated("created-chat", id);
        }}>Accept</button>
        <button onClick={() => select("chat-D")}>Switch to D</button>
        <strong>{id}</strong>
      </>;
    }
    createRoot(document.getElementById("root")).render(<View/>);
  ` }, bundle: true, write: false, format: "iife", platform: "browser",
});
const browser = await chromium.launch({ channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge", headless: true });
try {
  const page = await browser.newPage();
  page.setDefaultTimeout(5000);
  const receipt = Promise.withResolvers();
  const calls = [];
  await page.route("**/*", async route => {
    const request = route.request();
    if (request.isNavigationRequest()) return route.fulfill({ contentType: "text/html", body: '<div id="root"></div>' });
    calls.push([request.method(), new URL(request.url()).pathname]);
    await receipt.promise;
    return route.fulfill({ json: { ok: true } });
  });
  await page.goto("https://handoff.invalid/");
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  assert.deepEqual(JSON.parse(await page.locator("output").textContent()), [
    [{ id: "chat-D", title: "D" }], [{ path: "C:/p", title: "Project" }],
  ]);
  const accepted = page.waitForRequest("**/handoff-AB/accept");
  await page.getByRole("button", { name: "Accept" }).click();
  await accepted;
  assert.deepEqual(await page.evaluate(() => window.receipts.saved), ["chat-B"]);
  await page.getByRole("button", { name: "Switch to D" }).click();
  await page.getByText("chat-D", { exact: true }).waitFor();
  receipt.resolve();
  await page.waitForFunction(() => window.receipts.navigation.length > 0);
  const materialized = { id: "card-1", handoffId: "handoff-AB", type: "handoff_card", status: "materialized" };
  assert.deepEqual(calls, [["POST", "/api/app/session-handoff/handoff-AB/accept"]]);
  assert.deepEqual(await page.evaluate(() => window.receipts), {
    saved: ["chat-B"], released: [["chat-B", ["card-1"]]], closed: false,
    navigation: [["created-chat", false, false]],
    updates: [{ id: "chat-B", restored: [materialized], retained: [materialized, { id: "other", type: "user" }] }],
  });
  console.log("PASS: delayed handoff receipts update the original card without navigating the current chat.");
} finally {
  await browser.close();
}
