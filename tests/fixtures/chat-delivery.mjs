import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { resolve } from "node:path";
import { build } from "esbuild";

const root = resolve(import.meta.dirname, "../..");

export async function deliveryPage(contents, check) {
  const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
  const bundle = await build({
    stdin: { resolveDir: root, loader: "tsx", contents: `
      import React from "react";
      import { createRoot } from "react-dom/client";
      import { flushSync } from "react-dom";
      const root = createRoot(document.getElementById("root"));
      const render = element => flushSync(() => root.render(element));
      ${contents}
      window.ready = true;
    ` },
    bundle: true, write: false, format: "esm", jsx: "automatic",
  });
  const browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  try {
    const page = await browser.newPage({ serviceWorkers: "block" });
    page.setDefaultTimeout(5000);
    const errors = [];
    page.on("pageerror", error => { errors.push(error.message); console.error(error); });
    // No listening socket, real backend, or desktop host. The page owns its private IndexedDB.
    await page.route("**/*", route => {
      const url = route.request().url();
      if (url === "https://delivery.test/") return route.fulfill({
        contentType: "text/html", body: '<div id="root"></div><script type="module" src="/entry.js"></script>',
      });
      if (url === "https://delivery.test/entry.js") return route.fulfill({
        contentType: "text/javascript", body: bundle.outputFiles[0].text,
      });
      if (url.startsWith("https://delivery.test/api/app/agent/runs/queue?") && route.request().method() === "GET") {
        return route.fulfill({ json: { ok: true, items: [] } });
      }
      errors.push("Unexpected request: " + url);
      return route.abort();
    });
    await page.goto("https://delivery.test/");
    assert.ok(await page.evaluate(() => window.ready), errors.join("\n"));
    await check(page);
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
}

export const runController = `
  import { useChatRunController } from "./src/features/chat/turns/use-chat-run-controller";
  const chat = window.chat = { id: "owner", sessionId: "session", title: "Saved chat", projectPath: "", items: [] };
  window.events = [];
  window.errors = [];
  function Harness() {
    const updateChat = (id, update) => { if (id === chat.id) Object.assign(chat, update(chat)); };
    window.controller = useChatRunController({
      endpoint: location.origin, runtimeConnected: true, chats: [chat],
      getChatById: id => id === chat.id ? chat : undefined, ensureActiveChat: () => chat.id,
      updateChat, appendToChat: (id, item) => updateChat(id, c => ({ ...c, items: [...c.items, item] })),
      touchChat: c => c, startRuntime: async () => location.origin, refresh: async () => {},
      refreshRuntimeRuns: async () => {}, refreshBackgroundGoals: () => {},
      handleRuntimeSessionFailure: () => {}, setError: e => window.errors.push(e),
      reportChatSaveError: e => window.errors.push(e.message),
      persistChatsNow: async () => { if (window.failSave) throw new Error("snapshot failed"); },
      traceSteerDelivery: event => window.events.push(event),
    });
    return null;
  }
  let generation = 0;
  window.mountController = items => { chat.items = items; render(<Harness key={++generation}/>); };
  render(<Harness/>);
  window.submit = id => window.controller.submitTurn({
    id, chatId: chat.id, sessionId: chat.sessionId, text: "input " + id, attachments: [],
  });
`;

export async function startRun(page, id = "parent") {
  const request = Promise.withResolvers();
  await page.route("**/api/app/agent/message", route => request.resolve(route), { times: 1 });
  await Promise.all([
    page.waitForRequest("**/api/app/agent/message"),
    page.evaluate(id => { window.run = window.submit(id); }, id),
  ]);
  return request.promise;
}

export async function loadChatModules(contents) {
  const bundle = await build({
    stdin: { resolveDir: root, contents }, bundle: true, write: false, platform: "node", format: "esm",
  });
  return import("data:text/javascript;base64," + Buffer.from(bundle.outputFiles[0].contents).toString("base64"));
}
