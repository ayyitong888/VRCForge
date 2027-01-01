import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
import { createStartupBrowserFixture } from "./test_startup_splash_browser.mjs";
import { en, openWorkspace } from "./test_sidebar_project_navigation_ui.mjs";
import { emptySkills } from "./test_workspace_layout_resilience_ui.mjs";

export async function openDesktop(fixture, errors, setup) {
  const desktop = await fixture.openStartup({
    enabled: false, connected: true, viewport: { width: 1560, height: 1000 },
    async beforeNavigate(page) {
      page.on("pageerror", error => errors.push(error.message));
      await page.addInitScript(() => {
        window.isTauri = true;
        const { invoke } = window.__TAURI_INTERNALS__;
        window.__TAURI_INTERNALS__.invoke = (command, args) => {
          if (command === "fetch_runtime_continuations" || command === "take_pending_vsk_paths") return Promise.resolve([]);
          if (command === "fetch_project_prefs") return Promise.resolve({ ok: true, customPaths: [], customProjects: [], hiddenPaths: [] });
          if (command === "fetch_agent_notes") return Promise.resolve({ ok: true, content: "" });
          if (command === "fetch_agent_memory_review") return Promise.resolve({ ok: true, runStatus: { state: "idle" }, candidates: [] });
          if (command === "fetch_sub_agents") return Promise.resolve({ ok: true, tasks: [] });
          if (command === "fetch_skills" || command === "check_skills" || command === "fetch_skill_packages") {
            return Promise.resolve({ ok: true, skills: [], packages: [], checks: [] });
          }
          return invoke(command, args);
        };
      });
      await setup?.(page);
    },
  });
  await desktop.evaluate(() => window.startupReplay.send({ status: "ready", ok: true }));
  return desktop;
}

async function runTests() {
  const fixture = await createStartupBrowserFixture();
  const errors = [];
  try {
    const web = await openWorkspace(fixture.openStartup, { respond: emptySkills });
    const desktop = await openDesktop(fixture, errors);
    for (const page of [web.page, desktop]) {
      page.setDefaultTimeout(8000);
      const titlebar = page.locator("[data-desktop-titlebar]");
      const skills = page.getByRole("button", { name: en.sidebar.skills, exact: true });
      await skills.waitFor();
      assert.equal(await titlebar.count(), page === desktop ? 1 : 0);
      for (const [side, hide, show] of [
        ["left", en.workspace.hideLeftSidebar, en.workspace.showLeftSidebar],
        ["right", en.workspace.hideSidebar, en.workspace.showSidebar],
      ]) {
        const toggle = page.locator(`[data-vrcforge-${side}-sidebar-toggle]`);
        const splitter = page.locator(`[data-layout-splitter="${side}"]`);
        const drawer = page.locator(`[data-vrcforge-sidebar-drawer="${side}"]`);
        const edge = page.locator(`[data-vrcforge-sidebar-edge="${side}"]`);
        await splitter.waitFor();
        assert.equal(await toggle.count(), 1);
        assert.equal(await toggle.evaluate(el => Boolean(el.closest("[data-desktop-titlebar]"))), page === desktop);
        assert.equal(await toggle.getAttribute("aria-pressed"), "true");
        await page.getByRole("button", { name: hide, exact: true }).click();
        await splitter.waitFor({ state: "detached" });
        assert.equal(await toggle.getAttribute("aria-pressed"), "false");
        await edge.hover();
        await drawer.waitFor();
        assert.equal(await toggle.count(), 1);
        assert.equal(await page.getByRole("button", { name: show, exact: true }).count(), 1);
        assert.equal(await page.locator("[data-vrcforge-right-sidebar-restore]").count(), 0);
        await page.keyboard.press("Escape");
        await drawer.waitFor({ state: "detached" });
        await toggle.click();
        await splitter.waitFor();
        assert.equal(await edge.count(), 0);
        assert.equal(await toggle.getAttribute("aria-label"), hide);
      }
      await skills.click();
      await page.locator("[data-vrcforge-skills-layout]").waitFor();
      const unavailable = page.getByRole("button", { name: en.workspace.sidebarChatOnly, exact: true });
      assert.equal(await unavailable.isDisabled(), true);
      assert.equal(await page.locator('[data-layout-splitter="right"], [data-vrcforge-sidebar-edge="right"]').count(), 0);
      assert.equal(await page.locator("[data-vrcforge-left-sidebar-toggle]").isEnabled(), true);
    }
    assert.deepEqual([...web.errors, ...errors], []);
  } finally {
    await fixture.close();
  }
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) await runTests();
