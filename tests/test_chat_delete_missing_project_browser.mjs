import assert from "node:assert/strict";
import { build } from "esbuild";
import { chromium } from "playwright";

const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import { createRoot } from "react-dom/client";
    import i18n from "i18next";
    import { initReactI18next } from "react-i18next";
    import { useChatSessions } from "./src/hooks/use-chat-sessions";
    await i18n.use(initReactI18next).init({ lng: "en", resources: { en: { translation: {} } } });
    const noop = () => {};
    const paths = [];
    function Fixture() {
      window.sessions = useChatSessions({
        endpoint: location.origin, activeView: "chat", runtimeConnected: true, projectPrefsReady: true,
        projectPaths: paths, customProjectPaths: paths, activeProjectPath: "", setActiveProjectPath: noop,
        setActiveView: noop, setError: noop, expandProjectGroup: noop, initialChatState: { chats: [], activeChatId: "" },
      });
      return null;
    }
    createRoot(document.getElementById("root")).render(<Fixture />);
  ` },
  bundle: true, write: false, format: "esm", jsx: "automatic",
});

const origin = "http://127.0.0.1:8765";
const project = "C:/removed/project";
const entry = { id: "removed-chat", title: "Removed project chat", projectPath: project,
  sourceProjectPath: project, sourceStoreId: "chat.project.removed", sessionId: "removed-session" };
const sameNameEntry = { id: "kept-chat", title: "Removed project chat", projectPath: "C:/retained/project",
  sourceProjectPath: "C:/retained/project", sourceStoreId: "chat.project.retained", sessionId: "kept-session" };
const operations = [];
let deleteStatus = 422;
let deleted = false;
const browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
try {
  const page = await browser.newPage();
  await page.route(`${origin}/**`, async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.pathname === "/") {
      return route.fulfill({ contentType: "text/html", body: '<div id="root"></div><script type="module" src="/fixture.js"></script>' });
    }
    if (url.pathname === "/fixture.js") {
      return route.fulfill({ contentType: "text/javascript", body: bundle.outputFiles[0].text });
    }
    if (url.pathname === "/api/app/chats" && url.searchParams.has("catalog")) {
      return route.fulfill({ json: { ok: true, entries: deleted ? [sameNameEntry] : [entry, sameNameEntry], sources: [], pendingChatIds: [], recoveries: [], writeBlocked: false } });
    }
    if (url.pathname === "/api/app/chats") {
      operations.push("read missing transcript");
      return route.fulfill({ status: 404, json: { detail: { code: "chat_not_found" } } });
    }
    if (url.pathname === "/api/app/chats/single") {
      const body = request.postDataJSON();
      operations.push([body.chatId, body.projectPath, body.delete]);
      deleted = deleteStatus === 200;
      return route.fulfill({ status: deleteStatus, json: { ok: deleted } });
    }
    if (url.pathname === "/api/app/agent/chats/removed-session") {
      operations.push("runtime cleanup");
      return route.fulfill({ json: { ok: true, removed: true } });
    }
    return route.abort();
  });
  await page.goto(origin);
  await page.waitForFunction(() => window.sessions?.chatStorageReady);
  const deleteChat = () => page.evaluate(() => window.sessions.deleteChatPermanently("removed-chat"));
  await deleteChat();
  await page.waitForFunction(() => window.sessions.sidebarChats.length === 2);
  assert.deepEqual(operations, [["removed-chat", project, true]], "an unopened chat can be deleted without loading its transcript");

  deleteStatus = 200;
  await deleteChat();
  assert.deepEqual(operations, [["removed-chat", project, true], ["removed-chat", project, true], "runtime cleanup"]);
  await page.waitForFunction(() => window.sessions.sidebarChats.length === 1);
  assert.deepEqual(await page.evaluate(() => window.sessions.sidebarChats.map(({ id, projectPath, title }) => ({ id, projectPath, title }))), [
    { id: "kept-chat", projectPath: "C:/retained/project", title: "Removed project chat" },
  ], "deleting a chat from an unavailable project preserves a different project's same-name chat");
  console.log("PASS unavailable-project deletion, retry, and same-name chat isolation");
} finally {
  await browser.close();
}
