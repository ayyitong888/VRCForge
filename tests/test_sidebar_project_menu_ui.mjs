import assert from "node:assert/strict";
import { createStartupBrowserFixture } from "./test_startup_splash_browser.mjs";
import { en, general, history, openWorkspace } from "./test_sidebar_project_navigation_ui.mjs";

const fixture = await createStartupBrowserFixture();
try {
  const chat = history("saved", general);
  const { page, errors } = await openWorkspace(fixture.openStartup, { chats: [chat], customProjects: [general] });
  await page.locator('[data-vrcforge-chat-id="saved"]').click();
  await page.getByText(chat.items[0].text, { exact: true }).first().waitFor();
  const project = page.locator('[data-vrcforge-project-drag-row="Notes"]');
  const menu = page.getByRole("menu", { name: en.project.menu });
  const open = async () => {
    await project.click({ button: "right" });
    await menu.waitFor();
  };
  await open();
  await menu.getByRole("menuitem", { name: en.project.pinProject }).and(page.locator(":focus")).waitFor();
  assert.ok(await menu.evaluate(node => {
    const r = node.getBoundingClientRect();
    return node.parentElement === document.body && getComputedStyle(node).position === "fixed" &&
      r.left >= 0 && r.right <= innerWidth && r.top >= 0 && r.bottom <= innerHeight;
  }), "the portal must escape sidebar clipping and stay on screen");
  await menu.getByRole("menuitem", { name: en.project.removeProject }).click({ trial: true });
  await page.keyboard.press("Escape");
  await menu.waitFor({ state: "hidden" });
  await open();
  const tempChat = page.getByRole("button", { name: en.sidebar.tempChat, exact: true });
  const box = await tempChat.boundingBox();
  await page.mouse.click(box.x + box.width / 2, box.y + box.height / 2);
  await menu.waitFor({ state: "hidden" });
  assert.equal(await tempChat.getAttribute("aria-current"), null, "the backdrop must consume the outside click");
  await open();
  await menu.getByRole("menuitem", { name: en.project.newChatInProject }).click();
  await menu.waitFor({ state: "hidden" });
  const header = page.locator("header").first();
  await header.getByText(en.header.newTask, { exact: true }).waitFor();
  assert.equal(await header.getByText(general.name, { exact: true }).isVisible(), true);
  assert.equal(await page.getByText(chat.items[0].text, { exact: true }).count(), 0);
  assert.deepEqual(errors, []);
  console.log("PASS: project context menu is reachable above the sidebar and retains the chosen project.");
} finally {
  await fixture.close();
}
