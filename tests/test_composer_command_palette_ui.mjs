import assert from "node:assert/strict";
import { createStartupBrowserFixture } from "./test_startup_splash_browser.mjs";
import { en, openWorkspace } from "./test_sidebar_project_navigation_ui.mjs";

const fixture = await createStartupBrowserFixture();
try {
  const { page, composer, errors, requests } = await openWorkspace(fixture.openStartup);
  const menu = page.locator("[data-composer-command-palette]");
  const row = name => menu.locator(`[data-composer-slash-command="${name}"]`);
  await composer.fill("/");
  await row("delegate").waitFor();
  assert.equal(await menu.evaluate(node => {
    const style = getComputedStyle(node);
    return style.overflowY === "auto" && node.scrollHeight > node.clientHeight && node.clientHeight <= 288;
  }), true, "all commands must remain reachable in a bounded scrollable menu");
  const labels = await row("delegate").locator("span").filter({ hasText: /^\/delegate$/ }).boundingBox();
  const explanation = await row("delegate").getByText(en.chat.slashDelegate, { exact: true }).boundingBox();
  assert.ok(labels.width > 0 && explanation.width > 0 && labels.x + labels.width <= explanation.x,
    "the command and description have separate visible columns");
  await composer.press("ArrowDown");
  await composer.press("Enter");
  assert.equal(await composer.inputValue(), "/goal ");
  await menu.waitFor({ state: "detached" });

  await composer.fill("/de");
  await composer.press("Escape");
  await menu.waitFor({ state: "detached" });
  assert.equal(await composer.inputValue(), "/de");
  await composer.press("Backspace");
  await row("delegate").waitFor();
  await row("delegate").hover();
  await composer.press("Enter");
  assert.equal(await composer.inputValue(), "/delegate ");

  await page.mouse.move(0, 0);
  await composer.fill("/");
  await row("compact").hover();
  await page.mouse.move(0, 0);
  await composer.press("ArrowUp");
  await composer.press("Enter");
  await page.locator('[data-composer-agent-mode-trigger][data-agent-mode="orchestrator"]').waitFor();
  await menu.waitFor({ state: "hidden" });
  // Queue the real input and Enter back to back. Waiting for another render
  // here masks an invalid selection while a long list shrinks to one row.
  await composer.selectText();
  await Promise.all([page.keyboard.insertText("/comp"), page.keyboard.press("Enter")]);
  assert.equal(await composer.inputValue(), "/compact ", "filtering clamps a previously high selection to the remaining row");

  await composer.fill("keep this draft");
  await page.getByRole("button", { name: en.composerAction.addContext }).click();
  const attach = row("attach");
  assert.equal(await attach.getAttribute("data-composer-action"), "attach");
  await attach.getByText(en.composerAction.attach, { exact: true }).waitFor();
  await attach.locator("svg").waitFor();
  assert.equal(await row("compact").count(), 0);
  await row("plan").click();
  await menu.waitFor({ state: "detached" });
  await page.locator("[data-composer-plan-mode]").waitFor();
  assert.equal(await composer.inputValue(), "keep this draft");

  // The app normally supplies enabled actions. Exercise the component's public
  // disabled and no-actions props under the same production styles.
  await page.evaluate(async () => {
    const { default: React } = await import("/@id/react");
    const { default: { createRoot } } = await import("/@id/react-dom/client");
    const { Composer } = await import("/src/components/chat/composer.tsx");
    const host = document.body.appendChild(document.createElement("section"));
    host.id = "action-sample";
    host.style.cssText = "position:fixed;bottom:0;left:0;z-index:1000;width:520px";
    const root = createRoot(host);
    window.actionEvents = [];
    const render = actions => root.render(React.createElement(Composer, {
      input: "retain this draft", setInput: () => {}, sending: false,
      onSubmit: () => window.actionEvents.push("submit"), onSwitchMode: () => {},
      actions, onAction: id => window.actionEvents.push(id),
    }));
    render([{ id: "screenshot", label: "Capture", description: "Capture scene",
      disabled: true, disabledReason: "Camera disconnected" }]);
    window.clearActions = () => render([]);
  });
  const sample = page.locator("#action-sample");
  await sample.locator("[data-composer-action-menu]").click();
  const disabled = sample.getByRole("button", { name: /Camera disconnected/ });
  assert.equal(await disabled.isDisabled(), true);
  const box = await disabled.boundingBox();
  await page.mouse.click(box.x + 12, box.y + box.height / 2);
  await sample.locator("textarea").press("Enter");
  assert.deepEqual(await page.evaluate(() => window.actionEvents), [], "a disabled item cannot submit the underlying draft");
  assert.equal(await sample.locator("textarea").inputValue(), "retain this draft");
  await page.evaluate(() => window.clearActions());
  const chooser = page.waitForEvent("filechooser");
  await sample.locator('[data-composer-action="attach"]').click();
  assert.equal((await chooser).isMultiple(), true);
  await sample.locator("[data-composer-command-palette]").waitFor({ state: "detached" });
  assert.equal(requests.some(request => request.path === "/api/app/agent/message"), false);
  assert.deepEqual(errors, []);
  console.log("PASS: palette navigation, filtering, pointer selection, disabled action, attachment fallback and draft ownership");
} finally {
  await fixture.close();
}
