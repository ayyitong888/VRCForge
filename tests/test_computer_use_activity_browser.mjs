import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { build } from "esbuild";
import { chromium } from "playwright";
import postcss from "postcss";
import tailwindcss from "tailwindcss";

const bundle = await build({
  stdin: { loader: "tsx", resolveDir: process.cwd(), contents: `
    import { createRoot } from "react-dom/client";
    import i18next from "i18next";
    import { initReactI18next } from "react-i18next";
    import en from "./src/locales/en-US.json";
    import { ComputerUseActivitySurface } from "./src/components/runtime/computer-use-activity-surface";
    import { resolveComputerUseAppearance } from "./src/lib/computer-use-visuals";
    const root = createRoot(document.getElementById("root"));
    i18next.use(initReactI18next).init({ lng: "en", resources: { en: { translation: en } } }).then(() => {
      window.setActivity = (status, extra = {}) => {
        const action = { actionId: "fixture", action: "computer_use", status, ...extra };
        const terminal = status === "completed" || status === "failed";
        root.render(<ComputerUseActivitySurface theme="dark" actions={terminal ? [] : [action]}
          recentActions={terminal ? [action] : []} cancellingActionIds={[]} onCancel={() => {}}
          onChooseApp={(...choice) => { window.handoffChoice = choice; }}
          onOpenApp={() => { window.openAppCalled = true; }} />);
      };
      window.readAppearance = () => resolveComputerUseAppearance("dark");
    });
  ` },
  bundle: true, write: false, platform: "browser", jsx: "automatic",
});
const theme = await readFile("src/theme.css", "utf8");
const { css } = await postcss([tailwindcss("./tailwind.config.ts")]).process(
  theme + "\n@tailwind base;\n@tailwind components;\n@tailwind utilities;",
  { from: "src/styles.css" },
);
const browser = await chromium.launch({ channel: "msedge", headless: true });
try {
  const page = await browser.newPage({ reducedMotion: "reduce", viewport: { width: 1100, height: 720 } });
  await page.setContent('<!doctype html><style>' + css + '</style><div id="root"></div>');
  await page.evaluate(() => {
    document.documentElement.style.setProperty("--primary", "330 70% 60%");
    document.documentElement.style.setProperty("--card", "216 20% 12%");
    document.documentElement.style.setProperty("--radius", "12px");
  });
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  await page.waitForFunction(() => window.setActivity);
  const appearance = await page.evaluate(() => window.readAppearance());
  assert.equal(appearance.accent, "#e05299");
  assert.equal(appearance.card, "#181d25");
  assert.equal(appearance.radius, 12);
  const activity = page.locator("[data-vrcforge-computer-use]");
  const show = async (status, expected, extra) => {
    await page.evaluate(([status, extra]) => window.setActivity(status, extra), [status, extra]);
    await activity.and(page.locator(`[data-state="${expected}"]`)).waitFor();
  };
  const banner = page.locator("[data-vrcforge-computer-use-banner]");
  await show("requested", "starting");
  assert.equal(Math.round((await banner.boundingBox()).height), 40);
  await show("running", "running", { params: { appName: "Editor", stepLabel: "Open the document" } });
  assert.match(await banner.textContent(), /Editor.*Open the document/);
  assert.deepEqual(await page.locator(".computer-use-glow").evaluate((node) => {
    const style = getComputedStyle(node);
    return [style.animationName, style.opacity];
  }), ["none", "0.16"]);
  await show("claimed", "waiting_for_user", { appConsent: "Editor" });
  assert.equal(Math.round((await banner.boundingBox()).height), 64);
  assert.match(await banner.textContent(), /keyboard and mouse/i);
  assert.match(await banner.textContent(), /Ctrl\+Shift\+Enter/);
  const continueButton = banner.locator('[aria-keyshortcuts="Control+Shift+Enter"]');
  assert.match(await continueButton.textContent(), /Ctrl\+Shift\+Enter/);
  await page.keyboard.press("Control+Shift+Enter");
  assert.deepEqual(await page.evaluate(() => window.handoffChoice), ["fixture", "Editor", "once"]);
  assert.doesNotMatch(await banner.textContent(), /screenshot|screen capture/i);
  await show("completed", "completed");
  assert.equal(await page.locator("[data-vrcforge-computer-use-cancel]").count(), 0);
  await show("running", "running");
  await show("failed", "error", { error: "The target window closed." });
  assert.match(await banner.textContent(), /target window closed/);
  assert.equal(await banner.locator("[data-vrcforge-computer-use-open-app]").evaluate((node) => node.tagName), "BUTTON");
  await banner.getByRole("button", { name: "Open VRCForge" }).click();
  await activity.waitFor({ state: "hidden" });
  assert.equal(await page.evaluate(() => window.openAppCalled), true);
  await show("running", "running");
  await show("failed", "error", { error: "The target window closed." });
  await banner.getByRole("button", { name: "Close" }).click();
  await activity.waitFor({ state: "hidden" });
  console.log("PASS Computer Use five states, theme tokens, reduced motion, and accurate handoff copy");
} finally {
  await browser.close();
}
