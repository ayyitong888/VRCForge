import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { pathToFileURL } from "node:url";
import { createStartupBrowserFixture } from "./test_startup_splash_browser.mjs";

export const en = createRequire(import.meta.url)("../src/locales/en-US.json");
export const unity = { path: "E:/fixtures/UnityLab", name: "UnityLab", projectType: "unity", activeMcp: true };
export const general = { path: "E:/fixtures/Notes", name: "Notes", projectType: "general" };

export function history(id, project, extra = {}) {
  const date = "2026-10-28T10:00:00Z";
  return {
    id, title: id + " history", sessionId: id + "-session", createdAt: date, updatedAt: date, revision: 0,
    projectPath: project?.path || "", projectType: project?.projectType || "general",
    items: [{ id: id + "-message", type: "user", text: id + " original transcript", createdAt: date }],
    ...extra,
  };
}

// Run the real entry point and its lazy surfaces. Only the HTTP boundary is substituted.
export async function openWorkspace(openStartup, {
  chats = [], projects = [unity], customProjects = [], selectedProjectPath = "", approvals = [],
  beforeNavigate, respond, health = {},
} = {}) {
  const requests = [], errors = [];
  const catalog = chats.map(chat => ({ ...chat, sourceProjectPath: chat.projectPath, sourceStoreId: "app" }));
  const chatMetadataShapes = Object.fromEntries(chats.map(chat =>
    [chat.id, Object.fromEntries(Object.keys(chat).map(field => [field, true]))]));
  const store = { ok: true, sources: [], recoveries: [], chatMetadataShapes,
    chatDigests: Object.fromEntries(chats.map((chat, index) => [chat.id, String(index + 1).repeat(64)])) };
  const bootstrap = {
    ok: true, app: { name: "VRCForge" }, permission: { pending: approvals }, approvals,
    health: { ok: true, version: "fixture", components: {}, state: { selectedProjectPath }, projects: { projects }, ...health },
    apiConfig: { provider: "custom", configured: true, base_url: "", model: "fixture-model", api_type: "auto" },
  };
  const page = await openStartup({
    desktop: false, enabled: false, viewport: { width: 1560, height: 1000 },
    beforeNavigate: async page => {
      page.setDefaultTimeout(12000);
      page.on("pageerror", error => errors.push(error.message));
      await page.route(url => url.pathname.startsWith("/api/"), async route => {
        const request = route.request();
        const url = new URL(request.url());
        const path = url.pathname;
        const reply = json => route.fulfill({ json, headers: { "Access-Control-Allow-Origin": "*" } });
        const body = request.postData() ? request.postDataJSON() : undefined;
        const entry = { path, query: url.searchParams, method: request.method(), body };
        requests.push(entry);
        if (await respond?.(entry, route, bootstrap)) return;
        if (path === "/api/app/bootstrap") return reply(bootstrap);
        if (path === "/api/app/projects/prefs") return reply(body ?? { ok: true, customProjects,
          customPaths: customProjects.map(project => project.path), hiddenPaths: [] });
        if (path === "/api/app/chats" && request.method() === "GET") {
          if (url.searchParams.has("catalog")) return reply({ ...store, entries: catalog, pendingChatIds: chats.map(chat => chat.id) });
          const id = url.searchParams.get("chatId");
          const loaded = id ? chats.filter(chat => chat.id === id) : chats;
          return reply({ ...store, chats: loaded, pendingChatIds: [], itemOrder: loaded[0]?.items.map(item => item.id) });
        }
        if (path === "/api/app/chats/single") {
          const { chatId, chat } = body;
          if (chat) {
            store.chatDigests[chatId] = "b".repeat(64);
            chatMetadataShapes[chatId] = Object.fromEntries(Object.keys(chat).map(field => [field, true]));
          }
          return reply({ ...store, count: 1, path: "fixture.json" });
        }
        if (path === "/api/app/runtime/continuations") return reply([]);
        if (path === "/api/app/agent/message") return reply({ ok: true, status: "completed", sessionId: body.session_id || "new-session",
          clientTurnId: body.clientTurnId, turnId: "reply-" + body.clientTurnId, plan: { nextStep: "done", reply: "Message received" } });
        return reply({ ok: true, items: [], questions: [], tasks: [], runs: [], actions: [], skills: [], settings: {} });
      });
      await beforeNavigate?.(page);
    },
  });
  return { page, requests, errors, composer: page.locator("[data-chat-composer-dock] textarea").first() };
}

async function runTests() {
  const fixture = await createStartupBrowserFixture();
  try {
    const chats = [history("unity", unity), history("general", general), history("quick"), history("test", null, { isTestChat: true })];
    const { page, requests, errors } = await openWorkspace(fixture.openStartup, {
      chats, customProjects: [general], selectedProjectPath: unity.path,
    });
    const header = page.locator("header").first();
    const quick = page.getByRole("button", { name: en.sidebar.tempChat, exact: true });
    await header.getByText(unity.name, { exact: true }).waitFor();
    await page.locator('[data-vrcforge-chat-id="unity"]').waitFor();
    assert.equal(await page.getByText(/original transcript/).count(), 0);
    assert.equal(requests.some(({ path }) => path === "/api/app/runtime/snapshot"), false);
    assert.equal(await quick.getAttribute("aria-current"), null);
    for (const chat of chats) {
      const row = page.locator('[data-vrcforge-chat-id="' + chat.id + '"]');
      await row.click();
      await page.getByText(chat.items[0].text, { exact: true }).first().waitFor();
      await header.getByText(chat.title, { exact: true }).waitFor();
      if (!chat.projectPath) continue;
      const project = chat.projectType === "unity" ? unity : general;
      const workbench = page.locator("[data-vrcforge-project-workbench]");
      await workbench.waitFor();
      assert.equal(await workbench.getAttribute("data-vrcforge-project-path"), project.path);
      await page.locator('[data-vrcforge-project-drag-row="' + project.name + '"]').click();
      await header.getByText(en.header.newTask, { exact: true }).waitFor();
      assert.equal(await page.getByText(chat.items[0].text, { exact: true }).count(), 0);
      await header.getByText(project.name, { exact: true }).waitFor();
    }
    assert.deepEqual(errors, []);
    await page.close();

    const single = await openWorkspace(fixture.openStartup);
    await single.page.getByRole("button", { name: unity.name, exact: true }).waitFor();
    assert.equal(await single.page.getByRole("button", { name: en.sidebar.tempChat, exact: true }).getAttribute("aria-current"),
      "page", "a sole active Unity candidate is not a selected project");
    assert.deepEqual(single.errors, []);
    await single.page.close();

    const release = Promise.withResolvers();
    const late = await openWorkspace(fixture.openStartup, {
      selectedProjectPath: unity.path,
      respond: async ({ path }) => { if (path === "/api/app/bootstrap") await release.promise; },
    });
    const temp = late.page.getByRole("button", { name: en.sidebar.tempChat, exact: true });
    await temp.click();
    release.resolve();
    await late.page.getByRole("button", { name: unity.name, exact: true }).waitFor();
    await late.page.locator("html[data-vrcforge-sidebars=ready]").waitFor();
    assert.equal(await temp.getAttribute("aria-current"), "page", "late selection cannot replace an explicit temporary chat");
    await late.page.locator("header").first().getByText(en.sidebar.tempChat, { exact: true }).waitFor();
    assert.deepEqual(late.errors, []);
    console.log("PASS: project authority, temporary override, project drafts and four history groups.");
  } finally {
    await fixture.close();
  }
}
if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) await runTests();
