import assert from "node:assert/strict";
import { createStartupBrowserFixture } from "./test_startup_splash_browser.mjs";
import { openDesktop } from "./test_panel_toggle_dedupe_ui.mjs";
import { readFileSync } from "node:fs";

const read = (path) => readFileSync(new URL(`../${path}`, import.meta.url), "utf8");
const rust = read("src-tauri/src/theme_background.rs");
const backend = read("src-tauri/src/backend.rs");
const offlineInstaller = read("installer/VRCForge_Offline_Installer_x64.nsi");
const webInstaller = read("installer/VRCForge_Web_Installer_x64.nsi");
const tauriConfig = JSON.parse(read("src-tauri/tauri.conf.json"));
const en = JSON.parse(read("src/locales/en-US.json"));
const zhCn = JSON.parse(read("src/locales/zh-CN.json"));
const zhTw = JSON.parse(read("src/locales/zh-TW.json"));
const ja = JSON.parse(read("src/locales/ja-JP.json"));

// Native file ownership and installer defaults are packaging constraints.
assert.match(rust, /persist_theme_background_file/);
assert.match(rust, /remove_managed_backgrounds\(&theme_dir, Some\(&destination\)\)/);
assert.match(rust, /asset_protocol_scope\(\)\s*\n?\s*\.allow_file\(path\)/);
assert.match(rust, /authorize_theme_background/);
assert.equal(en.settings.themeBackgroundScopeWorkspace, "Center workspace only");
assert.equal(en.settings.themeBackgroundScopeApp, "Entire app (including sidebars)");
assert.equal(zhCn.settings.themeBackgroundScopeWorkspace, "仅中间工作区");
assert.equal(zhCn.settings.themeBackgroundScopeApp, "整个应用（含左右栏）");
assert.equal(en.settings.themeCustomSurface, "Background base color");
assert.equal(zhCn.settings.themeCustomSurface, "背景基色");
assert.equal(zhCn.settings.themeRecentColors, "最近使用");

// This action restores all theme settings and removes the managed background;
// it is not presented as the ambiguous "reset theme" action.
assert.equal(en.settings.themeReset, "Restore defaults");
assert.equal(zhCn.settings.themeReset, "恢复默认");
assert.equal(zhTw.settings.themeReset, "恢復預設");
assert.equal(ja.settings.themeReset, "デフォルトに戻す");
for (const locale of [en, zhCn, zhTw, ja]) {
  assert.doesNotMatch(JSON.stringify(locale.settings), /2\s*MB/i);
}

assert.equal(tauriConfig.app.security.assetProtocol.enable, true);
assert.deepEqual(tauriConfig.app.security.assetProtocol.scope, [
  "$LOCALDATA/VRCForge/agentic-app/theme/**/*",
  "$DATA/VRCForge/agentic-app/theme/**/*",
  // The legacy launcher fallback stores backend-owned user data directly
  // under VRCForge; keep its managed theme directory readable as well.
  "$LOCALDATA/VRCForge/theme/**/*",
  "$DATA/VRCForge/theme/**/*",
]);
assert.match(tauriConfig.app.security.csp, /asset:/);

// Theme choices are personal data. Upgrades keep the stable WebView identity
// that owns localStorage and keep the managed background under the persistent
// user-data root. Only the explicit uninstall checkbox may clear that root.
assert.equal(tauriConfig.identifier, "app.vrcforge.agentic");
assert.match(backend, /join\("VRCForge"\)\.join\("agentic-app"\)/);
for (const installer of [offlineInstaller, webInstaller]) {
  assert.match(installer, /!define USER_DATA_RELATIVE "VRCForge\\agentic-app"/);
  assert.match(installer, /\$\{If\} \$ClearUserData == \$\{BST_CHECKED\}[\s\S]*RMDir \/r "\$DataDir"/);
  assert.match(installer, /\$\{NSD_SetState\} \$ClearUserDataCheckbox \$\{BST_UNCHECKED\}/);
}

const image = "R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7";
const legacy = "data:image/gif;base64," + image;
const storage = "vrcforge_theme_customization";
const fixture = await createStartupBrowserFixture();
const errors = [];
const preferences = page => page.evaluate(key => JSON.parse(localStorage.getItem(key)), storage);
const button = (page, name) => page.getByRole("button", { name, exact: true });
const settings = async page => {
  await button(page, en.sidebar.settings).click();
  await page.locator("[data-vrcforge-theme-customization]").waitFor();
};

async function start(importMode = "success") {
  const page = await openDesktop(fixture, errors, async page => {
    page.setDefaultTimeout(8000);
    await page.route("https://asset.localhost/**", route => route.fulfill({
      contentType: "image/gif", body: Buffer.from(image, "base64"),
    }));
    await page.addInitScript(({ legacy, storage, importMode }) => {
      if (!localStorage.getItem(storage)) localStorage.setItem(storage, JSON.stringify({ backgroundImageDataUrl: legacy }));
      const api = window.__TAURI_INTERNALS__;
      const { invoke } = api;
      window.wallpaper = { imports: [], authorized: [], cleared: 0, picked: null };
      api.convertFileSrc = path => "https://asset.localhost/" + path;
      api.invoke = async (command, args) => {
        const log = window.wallpaper;
        if (command === "import_legacy_theme_background") {
          log.imports.push(args);
          if (importMode === "failure") throw Error("import failed");
          if (importMode === "pending") await new Promise(resolve => { log.resume = resolve; });
          return "theme/legacy.gif";
        }
        if (command === "authorize_theme_background") {
          log.authorized.push(args.path);
          if (log.deny) throw Error("access denied");
          return args.path;
        }
        if (command === "pick_theme_background") return log.picked;
        if (command === "clear_theme_background") { log.cleared++; return; }
        return invoke(command, args);
      };
    }, { legacy, storage, importMode });
  });
  await settings(page);
  return page;
}

try {
  const page = await start();
  const remove = button(page, en.settings.themeClearBackground);
  await remove.waitFor();
  await page.locator('html[data-vrcforge-wallpaper="active"]').waitFor();
  const migrated = await preferences(page);
  assert.equal(migrated.backgroundImagePath, "theme/legacy.gif");
  assert.equal(migrated.backgroundImageDataUrl, undefined);
  const imported = await page.evaluate(() => window.wallpaper.imports);
  assert.deepEqual(imported[0], { bytes: [...Buffer.from(image, "base64")], extension: "gif" });
  await remove.click();
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  const afterRemoval = await page.evaluate(() => window.wallpaper);
  assert.equal(afterRemoval.cleared, 1);
  assert.equal(afterRemoval.imports.length, imported.length, "removing a migrated wallpaper must not re-import it");
  assert.equal(imported.length, 1, "only one native import per legacy image");
  assert.equal((await preferences(page)).backgroundImagePath, "");
  assert.equal(await remove.count(), 0);
  assert.equal(await page.locator("html[data-vrcforge-wallpaper]").count(), 0);

  const toggleTheme = button(page, en.window.toggleTheme);
  const mode = () => page.locator("html").getAttribute("data-theme");
  if (await mode() !== "dark") await toggleTheme.click();
  const accents = new Set();
  for (const id of ["ocean", "violet", "sakura", "forest", "sunset", "custom"]) {
    const label = en.settings[`themePalette${id[0].toUpperCase()}${id.slice(1)}`];
    const option = button(page, label);
    await option.click();
    assert.equal(await option.getAttribute("aria-pressed"), "true");
    assert.equal((await preferences(page)).palette, id);
    assert.equal(await page.locator("html").getAttribute("data-vrcforge-palette"), id);
    const colors = await page.evaluate(() => {
      const el = document.body.appendChild(document.createElement("span"));
      el.style.cssText = "color:hsl(var(--primary-foreground));background-color:hsl(var(--primary))";
      const colors = [getComputedStyle(el).backgroundColor, getComputedStyle(el).color];
      el.remove();
      return colors;
    });
    if (id !== "custom") accents.add(colors[0]);
    assert.notEqual(colors[0], colors[1]);
    if (id === "violet" || id === "sakura") assert.equal(colors[1], id === "violet" ? "rgb(21, 17, 29)" : "rgb(29, 17, 21)");
  }
  assert.equal(accents.size, 5);
  await toggleTheme.click();
  assert.equal(await mode(), "light");
  const accent = page.getByRole("textbox", { name: en.settings.themeCustomAccent + " HEX" });
  const surface = page.getByRole("textbox", { name: en.settings.themeCustomSurface + " HEX" });
  const edit = async (input, color) => { await input.fill(color); await input.press("Enter"); };
  const token = name => page.evaluate(name => getComputedStyle(document.documentElement).getPropertyValue(name).trim(), name);
  const originalCard = await token("--card");
  await edit(accent, "#0000ff");
  const darkForeground = await token("--primary-foreground");
  await edit(surface, "#ffcc99");
  assert.notEqual(await token("--card"), originalCard);
  await edit(accent, "#ffff00");
  assert.notEqual(await token("--primary-foreground"), darkForeground);
  await edit(accent, "#ff00ff");
  await edit(accent, "#ffff00");
  const custom = await preferences(page);
  assert.equal(custom.accentColor, "#ffff00");
  assert.equal(custom.surfaceColor, "#ffcc99");
  assert.deepEqual(custom.recentColors, ["#ffff00", "#ff00ff", "#ffcc99"]);
  await edit(accent, "#12345677");
  assert.deepEqual(await preferences(page), custom, "transparent colors cannot become theme seeds");

  const selection = await page.evaluate(() => {
    const samples = document.body.appendChild(document.createElement("section"));
    samples.style.backgroundColor = "hsl(var(--primary) / 0.28)";
    samples.innerHTML = '<input><textarea></textarea><pre><span>a</span></pre><code><span>b</span></code>'
      + '<div contenteditable="true"><span>c</span></div><div data-chat-quote-content><span>d</span></div>';
    const expected = getComputedStyle(samples).backgroundColor;
    const mismatches = [...samples.querySelectorAll("*")].filter(el =>
      getComputedStyle(el, "::selection").backgroundColor !== expected).map(el => el.outerHTML);
    samples.remove();
    return mismatches;
  });
  assert.deepEqual(selection, []);

  const choose = button(page, en.settings.themeChooseBackground);
  await choose.click();
  assert.deepEqual(await preferences(page), custom, "cancelled selection leaves preferences intact");
  await page.evaluate(() => { window.wallpaper.picked = "theme/selected.gif"; });
  await choose.click();
  await page.locator('html[data-vrcforge-wallpaper="active"]').waitFor();
  assert.equal((await preferences(page)).backgroundImagePath, "theme/selected.gif");
  assert.deepEqual(await page.evaluate(() => window.wallpaper.authorized), ["theme/legacy.gif", "theme/selected.gif"]);
  const root = page.locator("#root > main");
  const workspace = root.locator(":scope > div > .bg-workspace");
  const imageOf = el => el.evaluate(node => getComputedStyle(node).backgroundImage);
  assert.equal(await imageOf(root), "none");
  assert.match(await imageOf(workspace), /linear-gradient\(.*0\.82.*\), url\("https:\/\/asset\.localhost\/theme\/selected.gif"\)/);
  const radio = name => page.getByRole("radio", { name });
  assert.equal(await radio(en.settings.themeBackgroundScopeWorkspace).getAttribute("aria-checked"), "true");
  const slider = page.getByRole("slider", { name: new RegExp(en.settings.themeBackgroundOpacity) });
  for (const [key, value] of [["Home", 0], ["End", 1]]) {
    await slider.press(key);
    assert.equal((await preferences(page)).backgroundOpacity, value);
    assert.equal(Number(await token("--vrcforge-wallpaper-scrim")), 1 - value);
  }
  const appRadio = radio(en.settings.themeBackgroundScopeApp);
  await appRadio.click();
  assert.equal(await appRadio.getAttribute("aria-checked"), "true");
  assert.equal((await preferences(page)).backgroundScope, "app");
  await button(page, en.settings.backToApp).click();
  await page.locator('[data-vrcforge-status="external-agent"]').waitFor();
  await page.mouse.move(790, 350);
  await root.locator("[data-layout-splitter] > div").evaluateAll(lines =>
    Promise.all(lines.flatMap(line => line.getAnimations().map(animation => animation.finished))));
  const composite = await imageOf(root);
  assert.ok(composite.startsWith("linear-gradient("));
  assert.equal(composite.split("url(").length, 2);
  assert.ok(composite.endsWith('url("https://asset.localhost/theme/selected.gif")'));
  const transparent = "rgba(0, 0, 0, 0)";
  const panes = root.locator(":scope > div > :is(.bg-workspace, .bg-sidebar, [data-layout-splitter])");
  assert.equal(await panes.count(), 5);
  for (const pane of await panes.all()) {
    const style = await pane.evaluate(el => {
      const css = getComputedStyle(el);
      return {
        backdrop: [css.backgroundColor, css.backgroundImage, css.backgroundPosition, css.backgroundRepeat, css.backgroundSize],
        borders: el.matches(".bg-sidebar") ? [css.borderLeftColor, css.borderRightColor] : null,
        drag: el.matches("[data-layout-splitter]") ? [css.cursor, css.touchAction, getComputedStyle(el.firstElementChild).backgroundColor] : null,
      };
    });
    assert.deepEqual(style.backdrop, [transparent, "none", "0% 0%", "repeat", "auto"]);
    if (style.borders) assert.deepEqual(style.borders, [transparent, transparent]);
    if (style.drag) assert.deepEqual(style.drag, ["col-resize", "none", transparent]);
  }
  await settings(page);
  await button(page, en.settings.themeReset).click();
  await page.locator("html[data-vrcforge-wallpaper]").waitFor({ state: "detached" });
  assert.deepEqual(await preferences(page), { ...migrated, backgroundImagePath: "", recentColors: custom.recentColors });
  assert.equal(await page.evaluate(() => window.wallpaper.cleared), 2);
  await page.reload();
  await page.waitForFunction(() => window.startupReplay.invoked > 0);
  await page.evaluate(() => window.startupReplay.send({ status: "ready", ok: true }));
  await settings(page);
  assert.equal(await remove.count(), 0);
  assert.deepEqual(await page.evaluate(() => window.wallpaper.imports), []);
  await page.close();

  const denied = await start("failure");
  assert.equal((await preferences(denied)).backgroundImageDataUrl, legacy, "failed migration must keep its source");
  await denied.evaluate(() => { window.wallpaper.picked = "theme/denied.gif"; window.wallpaper.deny = true; });
  await button(denied, en.settings.themeChooseBackground).click();
  await denied.locator("[data-vrcforge-theme-customization]").getByRole("alert").filter({ hasText: "access denied" }).waitFor();
  assert.equal(await denied.locator("html[data-vrcforge-wallpaper]").count(), 0);
  await button(denied, en.settings.themeReset).click();
  assert.equal((await preferences(denied)).backgroundImagePath, "");
  assert.equal(await denied.evaluate(() => window.wallpaper.imports.length), 1);

  await denied.close();

  const pending = await start("pending");
  await pending.waitForFunction(() => window.wallpaper.resume);
  await button(pending, en.settings.themeReset).click();
  await pending.waitForFunction(key => JSON.parse(localStorage.getItem(key)).backgroundImagePath === "", storage);
  await pending.evaluate(() => {
    window.wallpaper.resume();
    return new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  });
  assert.deepEqual(await pending.evaluate(() => window.wallpaper.authorized), [], "a late import cannot undo a reset");
  assert.equal((await preferences(pending)).backgroundImagePath, "");
  assert.deepEqual(errors, []);
} finally {
  await fixture.close();
}
