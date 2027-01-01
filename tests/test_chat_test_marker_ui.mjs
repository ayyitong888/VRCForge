import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { createStartupBrowserFixture } from "./test_startup_splash_browser.mjs";
import { en, history, openWorkspace, unity } from "./test_sidebar_project_navigation_ui.mjs";

const require = createRequire(import.meta.url);
for (const localeName of ["en-US", "zh-CN", "zh-TW", "ja-JP"]) {
  const locale = require("../src/locales/" + localeName + ".json");
  assert.ok(locale.sidebar.testChats.trim());
  assert.ok(locale.contextMenu.markTestChat.trim());
  assert.ok(locale.contextMenu.unmarkTestChat.trim());
}

const fixture = await createStartupBrowserFixture();
try {
  const chat = history("sample", unity);
  const { page, errors } = await openWorkspace(fixture.openStartup, { chats: [chat] });
  const row = page.locator('[data-vrcforge-chat-id="sample"]');
  const group = page.getByText(en.sidebar.testChats, { exact: true });
  await row.click();
  await page.getByText(chat.items[0].text, { exact: true }).first().waitFor();
  const originalText = await row.textContent();
  assert.equal(await group.count(), 0);
  const changeMarker = async (label, expected) => {
    await row.click({ button: "right" });
    const save = page.waitForRequest(request => request.url().endsWith("/api/app/chats/single") &&
      request.postDataJSON().chatPatch?.metadataPatch?.some(change => change.path === "/isTestChat" && change.value === expected));
    await page.getByText(label, { exact: true }).click();
    const saved = (await save).postDataJSON();
    assert.equal(saved.chatId, chat.id);
    assert.deepEqual(saved.chatPatch.itemOrder, [chat.items[0].id]);
    assert.deepEqual(saved.chatPatch.itemPatches, {});
    await group.waitFor({ state: expected ? "visible" : "hidden" });
    assert.equal(await row.textContent(), originalText, "the group conveys test status without a duplicate badge");
  };
  await changeMarker(en.contextMenu.markTestChat, true);
  await changeMarker(en.contextMenu.unmarkTestChat, false);
  await page.close();
  assert.deepEqual(errors, []);

  const restored = await openWorkspace(fixture.openStartup, { chats: [{ ...chat, isTestChat: true }] });
  const marker = restored.page.getByText(en.sidebar.testChats, { exact: true });
  await marker.waitFor();
  await restored.page.locator('[data-vrcforge-chat-id="sample"]').click();
  await restored.page.getByText(chat.items[0].text, { exact: true }).first().waitFor();
  const message = "Please inspect the current project.";
  await restored.composer.fill(message);
  const sent = restored.page.waitForRequest("**/api/app/agent/message");
  await restored.composer.press("Enter");
  const body = (await sent).postDataJSON();
  assert.equal(body.chatId, chat.id);
  assert.equal(body.projectPath, unity.path);
  assert.equal(body.projectType, "unity");
  assert.equal(body.message, message);
  assert.equal(Object.hasOwn(body, "isTestChat"), false);
  assert.deepEqual(restored.errors, []);
  console.log("PASS: marking, unmarking and restoring a test chat affect storage and grouping only.");
} finally {
  await fixture.close();
}
