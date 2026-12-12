import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { build } from "esbuild";

const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const html = await readFile(new URL("../index.html", import.meta.url), "utf8");
const appTheme = await readFile(new URL("../src/theme.css", import.meta.url), "utf8");
const url = "http://vrcforge-startup-fixture.test/";
const browser = await chromium.launch({
  headless: true,
  channel: process.env.VRCFORGE_BROWSER_CHANNEL || (process.platform === "win32" ? "msedge" : undefined),
});

try {
  for (const desktop of [true, false]) {
    const page = await browser.newPage();
    await page.route("**/*", route => route.request().url() === url
      ? route.fulfill({ contentType: "text/html", body: html })
      : route.abort());
    if (desktop) await page.addInitScript(() => { window.__TAURI_INTERNALS__ = {}; });
    await page.goto(url, { waitUntil: "domcontentloaded" });
    const state = await page.evaluate(() => {
      const target = document.getElementById("root");
      let deliveredContextActions = 0;
      target.addEventListener("contextmenu", () => ++deliveredContextActions);
      const cancelled = (type, button) => !target.dispatchEvent(new MouseEvent(type, { button, bubbles: true, cancelable: true }));
      return {
        contextCancelled: cancelled("contextmenu", 2),
        historyCancelled: [3, 4].every(button => ["mousedown", "mouseup", "auxclick"].every(type => cancelled(type, button))),
        middleClickCancelled: cancelled("auxclick", 1),
        deliveredContextActions,
      };
    });
    assert.deepEqual(state, {
      contextCancelled: desktop,
      historyCancelled: desktop,
      middleClickCancelled: false,
      deliveredContextActions: 1,
    }, "the first document suppresses desktop browser controls while leaving the app context action reachable");
    await page.close();
  }
  const customBackgrounds = {};
  for (const [mode, customization, expected] of [
    ["light", {}, "rgb(248, 250, 252)"],
    ["dark", {}, "rgb(15, 19, 26)"],
    ["dark", { palette: "sakura" }],
    ["light", { palette: "forest" }],
    ["dark", { palette: "custom", surfaceColor: "#663399" }],
    ...["light", "dark"].flatMap(mode => ["#202020", "#e0e0e0"].map(surfaceColor => [mode, { palette: "custom", surfaceColor }])),
  ]) {
    const page = await browser.newPage({ colorScheme: mode === "dark" ? "light" : "dark" });
    await page.route("**/*", route => route.request().url() === url
      ? route.fulfill({ contentType: "text/html", body: html })
      : route.abort());
    await page.addInitScript(({ mode, customization }) => {
      localStorage.setItem("vrcforge_theme", mode);
      localStorage.setItem("vrcforge_theme_customization", JSON.stringify(customization));
    }, { mode, customization });
    await page.goto(url, { waitUntil: "domcontentloaded" });
    const shell = page.locator("main[data-vrcforge-startup-shell]");
    const readBackground = () => shell.evaluate(element => getComputedStyle(element).backgroundColor);
    assert.equal(await page.locator("html").getAttribute("data-theme"), mode);
    const first = await readBackground();
    if (expected) assert.equal(first, expected);
    await page.addStyleTag({ content: appTheme });
    assert.equal(await readBackground(), first, "the loaded app palette matches the first paint");
    if (["#202020", "#e0e0e0"].includes(customization.surfaceColor)) {
      (customBackgrounds[mode] ??= []).push(Number(first.match(/\d+/)[0]));
    }
    await page.close();
  }
  for (const mode of ["light", "dark"]) {
    assert.ok(customBackgrounds[mode][0] < customBackgrounds[mode][1], `${mode}: saved lightness affects first paint`);
  }

  const themeSettings = await build({
    stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
      import { createRoot } from "react-dom/client";
      import { initializeI18n, setLocale } from "./src/i18n";
      import { ThemeCustomizationPanel } from "./src/components/settings/theme-customization-panel";
      import { useWindowTheme } from "./src/features/theme/use-window-theme";
      import { mockIPC } from "@tauri-apps/api/mocks";
      window.appearances = [];
      mockIPC((command, args) => {
        if (command === "sync_theme_appearance") window.appearances.push(args.appearance);
      });
      function Settings() {
        const { themeCustomization, updateThemeCustomization, resetThemeCustomization, toggleTheme } = useWindowTheme();
        window.toggleTheme = toggleTheme;
        return <ThemeCustomizationPanel value={themeCustomization} onChange={updateThemeCustomization} onReset={resetThemeCustomization} />;
      }
      void initializeI18n().then(async () => {
        await setLocale("en-US");
        createRoot(document.getElementById("root")).render(<Settings />);
      });
    ` },
    bundle: true, write: false, jsx: "automatic",
  });
  const settings = await browser.newPage();
  await settings.route("**/*", route => route.request().url() === url
    ? route.fulfill({ contentType: "text/html", body: html })
    : route.abort());
  await settings.addInitScript(() => localStorage.setItem("vrcforge_startup_animation", "false"));
  await settings.goto(url, { waitUntil: "domcontentloaded" });
  const mountSettings = async () => {
    await settings.addStyleTag({ content: appTheme });
    await settings.addScriptTag({ content: themeSettings.outputFiles[0].text });
  };
  await mountSettings();
  await settings.getByRole("button", { name: "Custom", exact: true }).click();
  const surfaceField = settings.getByRole("textbox", { name: "Background base color HEX" });
  const actualBackground = () => settings.locator("html").evaluate(root => getComputedStyle(root).backgroundColor);
  const savedColors = [];
  for (const next of ["#202020", "#e0e0e0"]) {
    await surfaceField.fill(next);
    await surfaceField.press("Enter");
    await settings.waitForFunction(next => JSON.parse(localStorage.getItem("vrcforge_theme_customization"))?.surfaceColor === next, next);
    savedColors.push(await actualBackground());
  }
  assert.notEqual(savedColors[0], savedColors[1], "editing only brightness in settings changes the rendered color");
  await settings.reload({ waitUntil: "domcontentloaded" });
  assert.equal(await actualBackground(), savedColors[1], "the same saved brightness drives the next first paint");
  await mountSettings();
  await surfaceField.waitFor();
  assert.equal(await surfaceField.inputValue(), "#E0E0E0");
  assert.equal(await actualBackground(), savedColors[1], "mounting settings preserves the rendered color");
  const assertWindowColors = async (mode) => {
    const { appearance, background, accent, scheme } = await settings.evaluate(() => {
      const content = document.createElement("div");
      content.style.cssText = "background:hsl(var(--background));color:hsl(var(--primary))";
      document.body.append(content);
      const style = getComputedStyle(content);
      const hex = rgb => "#" + rgb.match(/\d+/g).map(n => Number(n).toString(16).padStart(2, "0")).join("");
      const colors = { background: hex(style.backgroundColor), accent: hex(style.color) };
      content.remove();
      return { ...colors, appearance: window.appearances.at(-1), scheme: document.body.style.colorScheme };
    });
    assert.equal(scheme, mode);
    assert.equal(appearance.theme, mode);
    assert.equal(appearance.background, background);
    assert.equal(appearance.accent, accent);
    return appearance;
  };
  const initial = await assertWindowColors("light");
  const accentField = settings.getByRole("textbox", { name: "Accent color HEX" });
  await accentField.fill("#14b8a6");
  await accentField.press("Enter");
  const changed = await assertWindowColors("light");
  assert.notEqual(changed.accent, initial.accent);
  assert.equal(changed.background, initial.background);
  let previousBackground = initial.background;
  for (const mode of ["dark", "light"]) {
    await settings.evaluate(() => window.toggleTheme());
    await settings.waitForFunction(mode => window.appearances.at(-1)?.theme === mode, mode);
    const active = await assertWindowColors(mode);
    const painted = await actualBackground();
    assert.notEqual(active.background, previousBackground);
    previousBackground = active.background;
    await settings.reload({ waitUntil: "domcontentloaded" });
    assert.equal(await settings.locator("main[data-vrcforge-startup-shell]").evaluate(el => getComputedStyle(el).backgroundColor), painted, "startup shell matches the last window color");
    await mountSettings();
    await surfaceField.waitFor();
    assert.deepEqual(await assertWindowColors(mode), active);
  }
  await settings.close();
  console.log("startup controls, real theme settings, saved lightness and first paint after reload passed");
} finally {
  await browser.close();
}
