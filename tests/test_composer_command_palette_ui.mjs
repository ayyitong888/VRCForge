import assert from "node:assert/strict";
import { createStartupBrowserFixture } from "./test_startup_splash_browser.mjs";
import { en, history, openWorkspace } from "./test_sidebar_project_navigation_ui.mjs";

const fixture = await createStartupBrowserFixture();
try {
  const chat = history("commands");
  let replyCount = 0;
  const { page, composer, errors, requests } = await openWorkspace(fixture.openStartup, {
    chats: [chat],
    async respond({ path, body }, route) {
      const headers = { "Access-Control-Allow-Origin": "*" };
      if (path === "/api/app/agent/compact") {
        await route.fulfill({ headers, json: { ok: true, status: "below_threshold" } });
        return true;
      }
      if (path !== "/api/app/agent/message") return;
      const reply = "Message receipt " + ++replyCount;
      await route.fulfill({ headers, json: {
        ok: true, status: "completed", sessionId: body.session_id, clientTurnId: body.clientTurnId,
        turnId: "reply-" + body.clientTurnId, plan: { reply, nextStep: "done" },
        timeline: [{ id: "event-" + body.clientTurnId, sequence: 1, kind: "assistant", timestamp: new Date().toISOString(),
          payload: { messageId: "message-" + body.clientTurnId, phase: "final_answer", authorRole: "model", summary: reply, status: "done" } }],
      } });
      return true;
    },
  });
  await page.locator('[data-vrcforge-chat-id="commands"]').click();
  const transcript = page.locator("[data-chat-history-scroll]");
  await transcript.getByText(chat.items[0].text, { exact: true }).waitFor();
  const messages = () => requests.filter(request => request.path === "/api/app/agent/message");
  const compactions = () => requests.filter(request => request.path === "/api/app/agent/compact");
  const sent = [];
  async function expectMessage(text) {
    sent.push(text);
    await transcript.getByText("Message receipt " + sent.length, { exact: true }).waitFor();
    assert.deepEqual(messages().map(({ body }) => body.message), sent);
    assert.equal(messages().at(-1).body.session_id, chat.sessionId);
    assert.equal(await composer.inputValue(), "");
  }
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
  await row("delegate").click();
  assert.equal(await composer.inputValue(), "/delegate ");

  await page.mouse.move(0, 0);
  await composer.fill("/");
  await row("compact").hover();
  await page.mouse.move(0, 0);
  await composer.press("ArrowUp");
  await composer.press("Enter");
  await page.locator('[data-composer-agent-mode-trigger][data-agent-mode="orchestrator"]').waitFor();
  await menu.waitFor({ state: "hidden" });
  assert.equal(messages().length, 0);
  // The previous selection must not survive a new query, even with a fast Enter.
  await composer.selectText();
  await Promise.all([page.keyboard.insertText("/comp"), page.keyboard.press("Enter")]);
  await expectMessage("/comp");
  await composer.fill("/comp");
  await row("compact").hover();
  await composer.press("Enter");
  await expectMessage("/comp");
  await composer.fill("/pla");
  await row("plan").waitFor();
  await composer.press("Enter");
  await expectMessage("/pla");
  await composer.fill("/unknown-command");
  await composer.press("Enter");
  await expectMessage("/unknown-command");
  await composer.fill("/comp");
  await composer.press("ArrowDown");
  await composer.press("Enter");
  assert.equal(await composer.inputValue(), "/compact ", "an explicit keyboard choice completes the selected command");
  assert.equal(compactions().length, 0);
  await composer.fill("/compact");
  await Promise.all([
    page.waitForResponse(response => new URL(response.url()).pathname === "/api/app/agent/compact"),
    composer.press("Enter"),
  ]);
  assert.deepEqual(compactions().map(({ body }) => [body.sessionId, body.trigger]), [[chat.sessionId, "manual"]]);
  assert.equal(await composer.inputValue(), "");
  await composer.fill("/plan");
  await composer.press("Enter");
  await page.locator("[data-composer-plan-mode]").waitFor();
  assert.equal(await composer.inputValue(), "");
  await page.locator("[data-composer-plan-mode]").click();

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
  assert.deepEqual(messages().map(({ body }) => body.message), sent);
  assert.deepEqual(errors, []);
  console.log("PASS: literal partial and unknown commands, full commands, menu selection, disabled actions and draft ownership");
} finally {
  await fixture.close();
}
