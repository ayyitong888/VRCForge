import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { build } from "esbuild";
import { chromium } from "playwright";
import postcss from "postcss";
import tailwindcss from "tailwindcss";

const bundle = await build({
  stdin: { loader: "tsx", resolveDir: process.cwd(), contents: `
    import { createRoot } from "react-dom/client";
    import { flushSync } from "react-dom";
    import { useLayoutEffect, useState } from "react";
    import i18next from "i18next";
    import { initReactI18next } from "react-i18next";
    import en from "./src/locales/en-US.json";
    import { ComputerUseActivitySurface } from "./src/components/runtime/computer-use-activity-surface";
    import { resolveComputerUseAppearance } from "./src/lib/computer-use-visuals";
    import { useThemeCustomization } from "./src/hooks/use-theme-customization";
    function Fixture() {
      const [theme, setTheme] = useState("light");
      const [action, setAction] = useState(null);
      const { updateThemeCustomization } = useThemeCustomization();
      useLayoutEffect(() => {
        const root = document.documentElement;
        root.dataset.theme = theme;
        root.classList.toggle("dark", theme === "dark");
      }, [theme]);
      window.setTheme = (theme, palette, surfaceColor = "#b48769") => flushSync(() => {
        setTheme(theme);
        updateThemeCustomization({ palette, accentColor: "#14b8a6", surfaceColor });
      });
      window.setActivity = (status, extra = {}) => {
        setAction({ actionId: "fixture", action: "computer_use", status, ...extra });
      };
      window.readAppearance = (theme, palette) => resolveComputerUseAppearance(theme, palette);
      const terminal = action?.status === "completed" || action?.status === "failed";
      return <ComputerUseActivitySurface theme={theme} actions={action && !terminal ? [action] : []}
        recentActions={terminal ? [action] : []} cancellingActionIds={[]} onCancel={() => {}}
        onChooseApp={(...choice) => { window.handoffChoice = choice; }}
        onOpenApp={() => { window.openAppCalled = true; }} />;
    }
    i18next.use(initReactI18next).init({ lng: "en", resources: { en: { translation: en } } }).then(() => {
      createRoot(document.getElementById("root")).render(<Fixture />);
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
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  await page.waitForFunction(() => window.setActivity);
  await page.evaluate(() => {
    document.documentElement.style.setProperty("--primary", "330 70% 60%");
    document.documentElement.style.setProperty("--card", "216 20% 12%");
    document.documentElement.style.setProperty("--radius", "12px");
  });
  const appearance = await page.evaluate(() => window.readAppearance("dark", "default"));
  assert.equal(appearance.accent, "#e05299");
  assert.equal(appearance.card, "#181d25");
  assert.equal(appearance.radius, 12);
  await page.evaluate(() => {
    const style = document.documentElement.style;
    style.setProperty("--radius", "40px");
    if (window.readAppearance("light").radius !== 24) throw new Error("radius must be clamped");
    style.removeProperty("--card");
    style.removeProperty("--radius");
  });
  const activity = page.locator("[data-vrcforge-computer-use]");
  const show = async (status, expected, extra) => {
    await page.evaluate(([status, extra]) => window.setActivity(status, extra), [status, extra]);
    await activity.and(page.locator(`[data-state="${expected}"]`)).waitFor();
  };
  const banner = page.locator("[data-vrcforge-computer-use-banner]");
  const cssTokens = {
    background: "background", accent: "primary", primaryForeground: "primary-foreground", card: "card", border: "border",
    mutedSurface: "muted", foreground: "foreground", muted: "muted-foreground", warning: "warning", success: "success",
    destructive: "destructive", destructiveForeground: "destructive-foreground",
  };
  for (const mode of ["light", "dark"]) {
    const colors = new Map();
    for (const palette of ["default", "ocean", "violet", "sakura", "forest", "sunset", "custom"]) {
      const { snapshot, expected, radius } = await page.evaluate(({ mode, palette, cssTokens }) => {
        window.setTheme(mode, palette);
        const probe = document.createElement("span");
        probe.style.borderRadius = "var(--radius)";
        document.body.append(probe);
        const style = getComputedStyle(probe);
        const expected = Object.fromEntries(Object.entries(cssTokens).map(([key, token]) => {
          probe.style.color = `hsl(var(--${token}))`;
          return [key, style.color.match(/\d+/g).map(Number)];
        }));
        const radius = parseFloat(style.borderTopLeftRadius);
        probe.remove();
        return { snapshot: window.readAppearance(mode), expected, radius };
      }, { mode, palette, cssTokens });
      assert.equal(snapshot.theme, mode);
      assert.equal(snapshot.palette, palette);
      assert.equal(snapshot.radius, radius);
      for (const [key, rgb] of Object.entries(expected)) {
        assert.match(snapshot[key], /^#[\da-f]{6}$/);
        const hex = snapshot[key].slice(1).match(/../g).map(channel => parseInt(channel, 16));
        assert.ok(hex.every((channel, index) => Math.abs(rgb[index] - channel) <= 1), `${mode}/${palette}: ${key} matches CSS`);
      }
      colors.set(palette, snapshot);
      for (const [status, phase, token] of [["running", "running", "primary"], ["waiting_for_user", "waiting_for_user", "warning"], ["completed", "completed", "success"]]) {
        await show(status, phase);
        const actual = await activity.evaluate(el => getComputedStyle(el).getPropertyValue("--computer-use-accent").trim());
        assert.equal(actual, `hsl(${await page.evaluate(token => getComputedStyle(document.documentElement).getPropertyValue(`--${token}`).trim(), token)})`);
      }
    }
    assert.equal(new Set([...colors.values()].map(snapshot => snapshot.accent)).size, 7);
    assert.notEqual(colors.get("custom").card, colors.get("default").card);
    assert.notEqual(colors.get("custom").background, colors.get("default").background);
    const [low, high] = await page.evaluate((mode) => ["#202020", "#e0e0e0"].map(color => {
      window.setTheme(mode, "custom", color);
      return window.readAppearance(mode);
    }), mode);
    for (const surface of ["background", "card", "border", "mutedSurface"]) {
      assert.ok(parseInt(low[surface].slice(1), 16) < parseInt(high[surface].slice(1), 16), `${mode}: native ${surface} uses saved lightness`);
    }
  }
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
