import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { createStartupBrowserFixture } from "./test_startup_splash_browser.mjs";
import { en, history, openWorkspace } from "./test_sidebar_project_navigation_ui.mjs";
import { emptySkills } from "./test_workspace_layout_resilience_ui.mjs";

const require = createRequire(import.meta.url);
for (const language of ["zh-CN", "zh-TW", "en-US", "ja-JP"]) {
  const { contextMenu, workspace } = require(`../src/locales/${language}.json`);
  for (const label of [contextMenu.cut, contextMenu.copy, contextMenu.paste, contextMenu.selectAll,
    workspace.externalAgent, workspace.serviceReady, workspace.toolsReady]) {
    assert.ok(label?.trim(), language);
  }
}

const fixture = await createStartupBrowserFixture();
try {
  const chat = history("example");
  const { page, composer, errors } = await openWorkspace(fixture.openStartup, {
    chats: [chat], respond: emptySkills,
    health: { components: { externalAgentConnection: { status: "ok", detail: { connected: true } } } },
    beforeNavigate: page => page.addInitScript(() => {
      Object.defineProperty(navigator, "clipboard", { value: {
        writeText: async value => { window.buffer = value; },
        readText: async () => window.buffer,
      } });
    }),
  });
  const status = page.locator('[data-vrcforge-status="external-agent"]');
  const splitter = page.locator('[data-layout-splitter="right"]');
  const center = page.locator("main > div > section.bg-workspace").first();
  await status.getByText(en.workspace.externalAgent, { exact: true }).waitFor();
  await status.getByText(en.workspace.externalAgentConnected, { exact: true }).waitFor();
  const chatWidth = (await center.boundingBox()).width;
  await page.locator('[data-vrcforge-chat-id="example"]').click();
  const message = page.getByText(chat.items[0].text, { exact: true }).first();
  await message.waitFor();

  const menu = page.getByRole("menu");
  async function choose(target, action) {
    const prevented = await target.evaluate(el => !el.dispatchEvent(
      new MouseEvent("contextmenu", { bubbles: true, cancelable: true, clientX: 80, clientY: 90 })));
    assert.equal(prevented, true, "the native menu must not open underneath");
    await menu.getByText(action, { exact: true }).click();
    await menu.waitFor({ state: "hidden" });
  }
  await message.evaluate(el => window.getSelection().selectAllChildren(el));
  await choose(message, en.contextMenu.quoteToComposer);
  await page.locator("[data-composer-selected-text-chip]").waitFor();

  async function exerciseEditing(field) {
    const { selectAll, copy, paste, cut } = en.contextMenu;
    await field.fill("example draft");
    await choose(field, selectAll);
    assert.deepEqual(await field.evaluate(el => [el.selectionStart, el.selectionEnd]), [0, 13]);
    await choose(field, copy);
    assert.equal(await page.evaluate(() => window.buffer), "example draft");
    await field.evaluate(el => el.setSelectionRange(8, 13));
    await choose(field, cut);
    assert.equal(await field.inputValue(), "example ");
    assert.equal(await page.evaluate(() => window.buffer), "draft");
    await choose(field, paste);
    assert.equal(await field.inputValue(), "example draft");
  }
  await exerciseEditing(composer);
  await page.getByRole("button", { name: en.sidebar.skills, exact: true }).click();
  await page.locator("[data-vrcforge-skill-editor] summary").first().click();
  assert.equal(await status.count(), 0);
  assert.equal(await splitter.count(), 0);
  assert.ok((await center.boundingBox()).width > chatWidth, "no empty runtime column in Skills");
  await exerciseEditing(page.locator("[data-vrcforge-skill-editor] form input").first());
  await page.locator('[data-vrcforge-chat-id="example"]').click();
  await splitter.waitFor();
  await status.waitFor();
  assert.equal((await center.boundingBox()).width, chatWidth);
  assert.deepEqual(errors, []);
} finally {
  await fixture.close();
}
