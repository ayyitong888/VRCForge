import assert from "node:assert/strict";
import { createStartupBrowserFixture } from "./test_startup_splash_browser.mjs";
import { en, openWorkspace } from "./test_sidebar_project_navigation_ui.mjs";
import { build } from "esbuild";
import { mockIPC, clearMocks } from "@tauri-apps/api/mocks";

const bundle = await build({
  entryPoints: ["src/lib/api/notes-chats.ts"], bundle: true, write: false, format: "esm", platform: "node",
});
const { requestChatTitle } = await import(`data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].contents).toString("base64")}`);
const endpoint = "https://fixture.invalid";
const body = { message: "我的第一条消息", provider: "custom", model: "fixture-model" };
const response = { ok: true, title: "Generated title" };
const calls = [];
const original = { window: globalThis.window, fetch: globalThis.fetch };
globalThis.window = { setTimeout, clearTimeout };
globalThis.fetch = async (url, init) => {
  calls.push([init.method, url, JSON.parse(init.body)]);
  return Response.json(response);
};
try {
  const request = () => requestChatTitle(endpoint, body.message, body.provider, body.model);
  assert.deepEqual(await request(), response);
  mockIPC((command, args) => { calls.push([command, args]); return response; });
  assert.deepEqual(await request(), response);
  assert.deepEqual(calls, [
    ["POST", endpoint + "/api/app/chat-title", body],
    ["generate_chat_title", { request: { body, timeoutMs: 16000 } }],
  ]);
} finally {
  clearMocks();
  Object.assign(globalThis, original);
}
console.log("PASS: title generation uses the first message, provider and model on HTTP and desktop.");

const fixture = await createStartupBrowserFixture();
const delayed = Promise.withResolvers();
try {
  const { page, requests, errors, composer } = await openWorkspace(fixture.openStartup, {
    projects: [],
    respond: async ({ path }, route) => {
      if (path !== "/api/app/chat-title") return;
      await delayed.promise;
      await route.fulfill({ json: response, headers: { "Access-Control-Allow-Origin": "*" } });
      return true;
    },
  });
  await page.locator("html[data-vrcforge-sidebars=ready]").waitFor();
  const firstTitle = page.waitForRequest("**/api/app/chat-title");
  await composer.fill(body.message);
  await composer.press("Enter");
  const requested = (await firstTitle).postDataJSON();
  const message = requests.find(({ path }) => path === "/api/app/agent/message").body;
  assert.deepEqual(requested, { message: body.message, provider: message.provider, model: message.model });
  const row = page.locator('[data-vrcforge-chat-id="' + message.chatId + '"]');
  await row.click({ button: "right" });
  await page.getByText(en.contextMenu.renameChat, { exact: true }).click();
  const rename = page.locator("input:focus");
  await rename.fill("Edited by hand");
  const saved = page.waitForRequest(request => request.url().endsWith("/api/app/chats/single") &&
    request.postDataJSON().chatPatch?.metadataPatch.some(change => change.path === "/titleSource" && change.value === "manual"));
  await rename.press("Enter");
  assert.equal((await saved).postDataJSON().chatId, message.chatId);
  const receipt = page.waitForResponse("**/api/app/chat-title");
  delayed.resolve();
  await (await receipt).finished();
  await row.getByText("Edited by hand", { exact: true }).waitFor();

  const second = page.waitForResponse("**/api/app/agent/message");
  await composer.fill("Follow up");
  await composer.press("Enter");
  await (await second).finished();
  await page.getByText("Follow up", { exact: true }).first().waitFor();
  assert.equal(requests.filter(entry => entry.path === "/api/app/chat-title").length, 1);
  assert.ok(await row.getByText("Edited by hand", { exact: true }).isVisible());
  assert.deepEqual(errors, []);
  console.log("PASS: a late generated title cannot overwrite a persisted rename or restart on the next turn.");
} finally {
  delayed.resolve();
  await fixture.close();
}
