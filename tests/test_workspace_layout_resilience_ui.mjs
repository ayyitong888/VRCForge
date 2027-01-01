import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
import { createStartupBrowserFixture } from "./test_startup_splash_browser.mjs";
import { en, openWorkspace } from "./test_sidebar_project_navigation_ui.mjs";

export async function emptySkills({ path }, route) {
  if (path !== "/api/app/skills" && path !== "/api/app/skills/check" && path !== "/api/app/skill-packages") return false;
  await route.fulfill({
    json: { ok: true, skills: [], checks: [], packages: [], count: 0, availableCount: 0, errorCount: 0, warningCount: 0 },
    headers: { "Access-Control-Allow-Origin": "*" },
  });
  return true;
}

async function runTests() {
  const fixture = await createStartupBrowserFixture();
  try {
    const { page, errors } = await openWorkspace(fixture.openStartup, { respond: emptySkills });
    await page.getByRole("button", { name: en.sidebar.skills, exact: true }).click();
    const layout = page.locator("[data-vrcforge-skills-layout]");
    const editor = layout.locator("[data-vrcforge-skill-editor]");
    await editor.locator("summary").first().click();
    const fields = editor.locator("form").locator("input, button");
    await fields.first().waitFor();

    // The window stays fixed while the available center column shrinks and grows.
    const viewport = page.viewportSize();
    for (const [width, regular, compact] of [[780, 2, 4], [420, 1, 2], [290, 1, 1], [780, 2, 4]]) {
      await layout.evaluate((el, width) => { el.style.width = `${width}px`; }, width);
      const rects = await fields.evaluateAll(elements => elements.slice(0, 6).map(el => {
        const { top, left, right } = el.getBoundingClientRect();
        const form = el.form.getBoundingClientRect();
        return { top, left, right, contained: left >= form.left - 1 && right <= form.right + 1 };
      }));
      assert.equal(rects.length, 6);
      assert.ok(rects.every(rect => rect.contained && rect.right > rect.left), `controls fit at ${width}px`);
      for (const [group, columns] of [[rects.slice(0, 2), regular], [rects.slice(2), compact]]) {
        assert.equal(new Set(group.map(box => box.left)).size, columns, `column count at ${width}px`);
        assert.equal(new Set(group.map(box => box.top)).size, group.length / columns, `row count at ${width}px`);
      }
      assert.deepEqual(page.viewportSize(), viewport);
    }
    assert.deepEqual(errors, []);
  } finally {
    await fixture.close();
  }
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) await runTests();
