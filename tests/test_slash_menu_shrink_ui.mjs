import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { createStartupBrowserFixture } from "./test_startup_splash_browser.mjs";
import { en, history, openWorkspace } from "./test_sidebar_project_navigation_ui.mjs";

const require = createRequire(import.meta.url);
for (const locale of ["zh-CN", "zh-TW", "en-US", "ja-JP"]) {
  assert.ok(require(`../src/locales/${locale}.json`).chat.slashHandoff?.trim(), locale);
}

const fixture = await createStartupBrowserFixture();
try {
  const { page, requests, errors } = await openWorkspace(fixture.openStartup, {
    chats: [history("source"), history("target")],
    respond({ path }, _route, bootstrap) {
      if (path === "/api/app/bootstrap") {
        bootstrap.agentManifest = { skills: [{ id: "custom", name: "skill-sentinel", enabled: true }] };
      }
    },
  });
  await page.locator('[data-vrcforge-chat-id="source"]').click();
  await page.getByText("source original transcript", { exact: true }).waitFor();
  const composer = page.locator("[data-vrcforge-composer-dropzone] textarea");
  const handoff = page.locator("[data-session-handoff-send]");
  assert.equal(await handoff.count(), 0, "the handoff panel is opt-in");
  await composer.fill("/");
  const menu = page.locator("[data-composer-command-palette]");
  await menu.waitFor();
  const commands = menu.locator("[data-composer-slash-command]:not([data-composer-action])");
  assert.deepEqual(await commands.evaluateAll(rows => rows.map(row => row.dataset.composerSlashCommand)),
    ["compact", "goal", "memory", "delegate", "handoff"]);
  for (const title of [en.chat.slashCompact, en.chat.slashGoal, en.chat.slashMemory, en.chat.slashDelegate, en.chat.slashHandoff]) {
    await commands.getByText(title, { exact: true }).waitFor();
  }
  await composer.fill("/skill-sentinel");
  await menu.waitFor({ state: "detached" });
  await composer.fill("/hand");
  await page.locator('[data-composer-slash-command="handoff"]').click();
  assert.equal(await composer.inputValue(), "/handoff ");
  await composer.press("Enter");
  await handoff.locator("textarea").waitFor();
  assert.equal(await composer.inputValue(), "");
  await handoff.locator("summary").click();
  await handoff.waitFor({ state: "detached" });

  await composer.fill("/handoff more context");
  await composer.press("Enter");
  await handoff.locator("textarea").waitFor();
  await composer.fill("/handoff ");
  await composer.press("Enter");
  await handoff.waitFor({ state: "detached" });
  assert.equal(requests.some(({ path }) => path === "/api/app/agent/message" || path.endsWith("/session-handoff/send")), false);
  assert.deepEqual(errors, []);
  console.log("PASS: generic slash commands, filtered skills, handoff opening, summary close and slash toggle");
} finally {
  await fixture.close();
}
