import assert from "node:assert/strict";
import { createStartupBrowserFixture } from "./test_startup_splash_browser.mjs";
import { en, history, openWorkspace, unity } from "./test_sidebar_project_navigation_ui.mjs";

const owner = history("reports", unity), other = history("other", unity);
owner.items = Array.from({ length: 32 }, (_, index) => ({
  ...owner.items[0], id: "entry-" + index, text: ("Prior work in entry " + index + ". ").repeat(14),
}));
let goal;
const fixture = await createStartupBrowserFixture();
try {
  const { page, requests, errors, composer } = await openWorkspace(fixture.openStartup, {
    chats: [owner, other], selectedProjectPath: unity.path,
    respond: async ({ path, method, body }, route) => {
      const reply = async json => { await route.fulfill({ json }); return true; };
      if (path === "/api/app/runtime/snapshot") return reply({ ok: true, goals: { goals: goal ? [goal] : [] } });
      if (method !== "POST") return;
      if (path === "/api/app/agent/goals") {
        goal = { ...body, status: "active", goalId: "report", elapsedSeconds: 83 };
        return reply({ ok: true, goal });
      }
      if (path === "/api/app/agent/goals/report") {
        goal = { ...goal, ...body };
        return reply({ ok: true, goal });
      }
    },
  });
  await page.locator('[data-vrcforge-chat-id="reports"]').click();
  const rail = page.locator("[data-vrcforge-project-workbench]");
  const left = page.locator('[data-vrcforge-chat-id="other"]');
  await rail.waitFor();
  for (const [side, panel] of [["left", left], ["right", rail]]) {
    const toggle = page.locator("[data-vrcforge-" + side + "-sidebar-toggle]");
    assert.equal(await toggle.count(), 1);
    assert.equal(await toggle.evaluate(button => Boolean(button.closest("header"))), true);
    assert.equal(await toggle.getAttribute("aria-pressed"), "true");
    await toggle.click();
    await panel.waitFor({ state: "hidden" });
    assert.equal(await toggle.getAttribute("aria-pressed"), "false");
    await toggle.click();
    await panel.waitFor();
  }
  const scroll = page.locator("[data-chat-history-scroll]");
  const jump = page.locator("[data-chat-scroll-to-bottom]");
  const atBottom = () => page.waitForFunction(() => {
    const view = document.querySelector("[data-chat-history-scroll]");
    return view?.scrollHeight > view?.clientHeight && view.scrollHeight - view.clientHeight - view.scrollTop <= 2;
  });
  await atBottom();
  assert.equal(await jump.isVisible(), false);
  await scroll.evaluate(el => el.scrollTo(0, 0));
  await jump.click();
  await atBottom();
  await jump.waitFor({ state: "hidden" });

  const bar = page.locator("[data-chat-active-goal]");
  const elapsed = bar.locator("[data-chat-active-goal-elapsed]");
  assert.equal(await bar.count(), 0);
  await composer.fill("/goal Prepare reports");
  await composer.press("Enter");
  await bar.getByText("Prepare reports").waitFor();
  assert.equal(goal.chatId, owner.id);
  assert.equal(goal.sessionId, owner.sessionId);
  assert.equal(goal.projectRoot, unity.path);
  assert.equal(await rail.getByText("Prepare reports").count(), 0);
  const box = await bar.boundingBox();
  assert.ok(box.y + box.height <= (await composer.boundingBox()).y);
  const start = await elapsed.innerText();
  assert.ok(start.includes("1m 23s"));
  await page.waitForFunction(initial => document.querySelector("[data-chat-active-goal-elapsed]")?.innerText !== initial, start);
  await bar.getByRole("button", { name: en.goal.pause }).click();
  await bar.getByRole("button", { name: en.goal.resume }).waitFor();
  assert.equal(goal.status, "paused");
  await page.locator('[data-vrcforge-chat-id="other"]').click();
  await page.getByText(other.items[0].text).first().waitFor();
  assert.equal(await bar.count(), 0, "a different chat cannot control this goal");
  await page.locator('[data-vrcforge-chat-id="reports"]').click();
  await bar.getByRole("button", { name: en.goal.resume }).click();
  await bar.getByRole("button", { name: en.goal.pause }).waitFor();
  await bar.getByRole("button", { name: en.goal.cancel }).click();
  await bar.waitFor({ state: "detached" });
  assert.deepEqual(requests.filter(request => request.path === "/api/app/agent/goals/report")
    .map(request => request.body.status), ["paused", "active", "cancelled"]);
  assert.equal(requests.some(request => request.path === "/api/app/agent/message"), false);
  assert.deepEqual(errors, []);
} finally {
  await fixture.close();
}
