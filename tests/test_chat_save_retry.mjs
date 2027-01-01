import assert from "node:assert/strict";
import { build } from "esbuild";
import { chromium } from "playwright";

const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import React, { useLayoutEffect } from "react";
    import { createRoot } from "react-dom/client";
    import { flushSync } from "react-dom";
    import i18n from "i18next";
    import { initReactI18next } from "react-i18next";
    import { useChatSessions } from "./src/hooks/use-chat-sessions";
    i18n.use(initReactI18next).init({lng: "en", resources: { en: { translation: {} } }});
    const noop = () => {};
    function View() {
      const sessions = useChatSessions({
        endpoint: location.origin, activeView: "chat", runtimeConnected: true, projectPrefsReady: true,
        projectPaths: [], customProjectPaths: [], activeProjectPath: "", activeProjectType: "general",
        initialChatState: { chats: [], activeChatId: "" }, setActiveProjectPath: noop, setActiveView: noop,
        expandProjectGroup: noop, setError: error => { if (error) throw Error(error); },
      });
      window.sessions = sessions;
      const chat = sessions.activeChat;
      // A second mutation between commit and passive effects must survive the earlier render.
      useLayoutEffect(() => {
        if (chat?.items[0]?.text !== "first") return;
        sessions.updateChat(chat.id, current => ({ ...current,
          items: current.items.map(item => ({ ...item, text: item.text + "second" })),
        }));
      }, [chat]);
      window.write = async () => {
        let id;
        flushSync(() => { id = sessions.ensureActiveChat(); });
        flushSync(() => sessions.updateChat(id, current => ({
          ...current, title: "Unsaved", sessionId: "session",
          items: [{ id: "input", type: "user", text: "first" }],
        })));
        try {
          await sessions.persistChatsNow(id);
          return { id, status: 200 };
        } catch (cause) {
          return { id, status: cause.status };
        }
      };
      return <>
        <output>{chat?.items[0]?.text}</output>
        {sessions.chatStorageError && <div role="alert">{sessions.chatStorageError.message}</div>}
        <button onClick={() => sessions.retryChatStorage()}>Retry</button>
      </>;
    }
    createRoot(document.querySelector("main")).render(<View/>);
  ` }, bundle: true, write: false, platform: "browser",
});

const browser = await chromium.launch({ channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge", headless: true });
try {
  async function exercise(rejection, expected, { times = 1, code } = {}) {
    const page = await browser.newPage();
    page.setDefaultTimeout(5000);
    const posts = [], reads = [];
    await page.route("**/*", async route => {
      const request = route.request();
      const url = new URL(request.url());
      if (request.isNavigationRequest()) return route.fulfill({ contentType: "text/html", body: "<main></main>" });
      if (request.method() === "GET") {
        reads.push(url.search);
        return route.fulfill({ json: { ok: true, entries: [], pendingChatIds: [], chats: [], sources: [], recoveries: [] } });
      }
      const body = request.postDataJSON();
      posts.push(body);
      if (posts.length <= times) {
        if (rejection === 0) return route.abort("connectionfailed");
        return route.fulfill({ status: rejection, json: { detail: code ? { detail: { code } } : "save failed" } });
      }
      return route.fulfill({ json: { ok: true, chatDigests: { [body.chatId]: "a".repeat(64) },
        chatMetadataShapes: { [body.chatId]: Object.fromEntries(Object.keys(body.chat).map(key => [key, true])) } } });
    });
    await page.goto("https://chat-save.invalid/");
    await page.addScriptTag({ content: bundle.outputFiles[0].text });
    await page.waitForFunction(() => window.sessions?.chatStorageReady);
    reads.length = 0;
    const { id, status } = await page.evaluate(() => window.write());
    assert.equal(status, expected ? rejection : 200);
    const saves = new Set(posts.map(post => post.chatSaveId));
    assert.equal(saves.size, rejection === 409 ? 2 : 1, "only a conflict permits a second logical save");
    if (!rejection) {
      // Transport loss replays the same operation once without reloading the chat.
      assert.equal(posts.length, 2);
      assert.deepEqual(posts[1], posts[0]);
    } else {
      assert.equal(posts.length, saves.size);
    }
    assert.equal(reads.length, rejection === 409 ? 1 : 0, "only conflict reconciliation rereads storage");
    assert.equal(await page.locator("output").textContent(), "firstsecond");
    assert.equal(await page.evaluate(id => window.sessions.getChatById(id).items[0].text, id), "firstsecond");
    if (expected) {
      const alert = page.getByRole("alert");
      assert.equal(await alert.innerText(), expected);
      const previous = posts.length;
      await page.getByRole("button", { name: "Retry" }).click();
      await alert.waitFor({ state: "hidden" });
      assert.equal(posts.length, previous + 1);
      if (!rejection) assert.deepEqual(posts.at(-1), posts[0], "an unknown outcome must replay the same save");
    }
    for (const post of posts) {
      assert.equal(post.chatId, id);
      assert.equal(post.chat.items[0].text, "firstsecond");
    }
    console.log("save outcome", rejection, code || "", status, posts.length, "writes");
    await page.close();
  }

  await exercise(422, "chat.saveUnavailable");
  await exercise(413, "chat.saveTooLarge");
  await exercise(500, "chat.saveUnavailable");
  await exercise(0, "chat.saveUnavailable", { times: 2 });
  await exercise(409, null);
  await exercise(409, "chat.sessionSaveConflict", { times: 2, code: "chat_snapshot_conflict" });
  await exercise(409, "chat.sessionSaveBlocked", { times: 2, code: "chat_store_recovery_required" });
} finally {
  await browser.close();
}
