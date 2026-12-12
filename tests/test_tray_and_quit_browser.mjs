import assert from "node:assert/strict";
import { build } from "esbuild";
import { chromium } from "playwright";

const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import { StrictMode, useState } from "react";
    import { createRoot } from "react-dom/client";
    import { mockIPC, mockWindows } from "@tauri-apps/api/mocks";
    import { emit } from "@tauri-apps/api/event";
    import i18n from "i18next";
    import { initReactI18next } from "react-i18next";
    import { useChatSessions } from "./src/hooks/use-chat-sessions";
    import { useTrayAndQuit } from "./src/app/shell/use-tray-and-quit";

    await i18n.use(initReactI18next).init({ lng: "en", resources: { en: { translation: {} } } });
    const log = window.log = [], registrations = window.registrations = [];
    const root = createRoot(document.getElementById("root"));
    const noop = () => {}, paths = [];
    const initialChatState = { activeChatId: "a", chats: [{
      id: "a", sessionId: "a", projectPath: "", projectType: "general", revision: 0,
      items: [{ id: "start", type: "user", text: "start" }],
    }] };
    mockWindows("main");
    let fail = true;
    mockIPC(async (command, args) => {
      if (command === "save_chat_record") {
        const { chatId, chat } = args.request.body;
        log.push(["save", chatId, chat?.items.at(-1).text]);
        if (fail) { fail = false; throw Error("storage unavailable"); }
        await new Promise(resolve => { window.finishSave = resolve; });
        log.push("saved");
        return { ok: true, chatDigests: { a: "0".repeat(64) }, chatMetadataShapes: { a: {} } };
      }
      if (command === "confirm_app_quit") log.push("confirm");
    }, { shouldMockEvents: true });
    const invoke = window.__TAURI_INTERNALS__.invoke;
    window.__TAURI_INTERNALS__.invoke = (cmd, args) => {
      if (cmd === "plugin:event|listen") registrations.push(args.event);
      return invoke(cmd, args);
    };
    function Fixture() {
      const [activeView, setActiveView] = useState("settings");
      const sessions = useChatSessions({ endpoint: location.origin, activeView, runtimeConnected: false,
        projectPrefsReady: true, projectPaths: paths, customProjectPaths: paths, activeProjectPath: "",
        setActiveProjectPath: noop, setActiveView, setError: noop, expandProjectGroup: noop, initialChatState });
      useTrayAndQuit({
        hasActiveChat: Boolean(sessions.activeChatId),
        showChat: () => { log.push("open"); setActiveView("chat"); },
        openTemporaryChat: () => { log.push("temporary"); sessions.newTemporaryChat(); },
        checkForAppUpdateNow: async () => { log.push("check"); return { shouldNotify: window.notify }; },
        showUpdate: () => log.push("prompt"),
        flush: sessions.persistChatsNow,
        reportSaveFailure: () => log.push("failed"),
        reportQuitFailure: () => log.push("ipc failure"),
      });
      window.fixture = { sessions, emit, setActiveView, unmount: () => root.unmount() };
      return <main>{activeView + "/" + sessions.activeChatId}</main>;
    }
    root.render(<StrictMode><Fixture /></StrictMode>);
  ` }, bundle: true, write: false, format: "esm", jsx: "automatic",
});
const browser = await chromium.launch({ channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
try {
  const page = await browser.newPage();
  page.setDefaultTimeout(5000);
  await page.route("**/*", route => route.fulfill({ contentType: "text/html", body: '<div id="root"></div>' }));
  await page.goto("http://127.0.0.1/");
  await page.addScriptTag({ type: "module", content: bundle.outputFiles[0].text });
  await page.waitForFunction(() => window.fixture && registrations.length >= 3);
  const count = await page.evaluate(() => registrations.length);
  const emit = name => page.evaluate(name => fixture.emit("vrcforge-" + name), name);
  const events = () => page.evaluate(() => log.splice(0));
  const main = page.locator("main");
  await page.evaluate(() => document.body.hidden = true);
  await emit("tray-check-update");
  assert.deepEqual(await events(), ["check"]);
  assert.equal(await main.isVisible(), false);
  await page.evaluate(() => { document.body.hidden = false; window.notify = true; });
  await emit("tray-open-chat");
  await page.getByText("chat/a", { exact: true }).waitFor();
  await emit("tray-check-update");
  assert.deepEqual(await events(), ["open", "check", "prompt"]);
  await page.evaluate(() => {
    fixture.sessions.appendToChat("a", { id: "edit", type: "user", text: "pending" });
    fixture.sessions.setActiveChatId("");
    fixture.setActiveView("settings");
  });
  await page.getByText("settings/", { exact: true }).waitFor();
  await emit("tray-open-chat");
  await page.getByText("chat/", { exact: true }).waitFor();
  assert.deepEqual(await events(), ["open", "temporary"]);
  await emit("app-quit-requested");
  await page.waitForFunction(() => log.includes("failed") || log.includes("confirm"));
  const save = ["save", "a", "pending"];
  assert.deepEqual(await events(), [save, "failed"]);
  assert.equal(await main.isVisible(), true);
  await emit("app-quit-requested");
  await page.waitForFunction(() => window.finishSave);
  await emit("app-quit-requested");
  assert.deepEqual(await events(), [save]);
  await page.evaluate(() => finishSave());
  await page.waitForFunction(() => log.includes("confirm"));
  await emit("app-quit-requested");
  assert.deepEqual(await events(), ["saved", "confirm"]);
  await page.evaluate(() => fixture.unmount());
  await emit("tray-open-chat");
  await emit("tray-check-update");
  assert.deepEqual(await events(), []);
  console.log("Tray navigation, quiet check, save failure, retry, duplicate quit and disposal passed");
  assert.equal(await page.evaluate(() => registrations.length), count, "chat edits must not re-register window listeners");
} finally {
  await browser.close();
}
