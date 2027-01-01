import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { build } from "esbuild";
import { chromium } from "playwright";
import postcss from "postcss";
import tailwind from "tailwindcss";

const config = await readFile("src-tauri/tauri.conf.json", "utf8");
const locales = await Promise.all(["zh-CN", "zh-TW", "en-US", "ja-JP"].map(async locale =>
  JSON.parse(await readFile("src/locales/" + locale + ".json", "utf8"))
));
const { package: copy, vskOpen } = locales[2];
const { css } = await postcss([tailwind]).process(
  (await readFile("src/theme.css", "utf8")) + "\n@tailwind base; @tailwind utilities;",
  { from: "src/styles.css" },
);
const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import { StrictMode, Suspense, useState } from "react";
    import { createRoot } from "react-dom/client";
    import { mockIPC, mockWindows } from "@tauri-apps/api/mocks";
    import { emit, TauriEvent } from "@tauri-apps/api/event";
    import { initializeI18n } from "./src/i18n";
    import { fetchOfficialKey } from "./src/lib/api/skill-packages";
    import { useSkillsWorkspaceController } from "./src/features/skills/use-skills-workspace-controller";

    const registry = [{ name: "Custom entry", source: "user" }, { name: "Builtin entry", source: "builtin" }];
    const packages = window.packages;
    const calls = window.calls = [];
    mockWindows("main");
    mockIPC(async (command, args) => {
      const request = args?.request;
      calls.push([command, request?.body, request?.id]);
      if (command === "fetch_official_skill_signing_key") return { key: {
        exists: true, fingerprint: "fixture-fingerprint", publicKeyPath: "public.pem",
      } };
      if (command === "fetch_skills") return { skills: registry, count: registry.length };
      if (command === "check_skills") return { checks: [] };
      if (command === "fetch_skill_packages") return { installed: packages };
      if (command === "request_unity_tool_install") return { ok: true, status: "pending_approval" };
      if (command === "set_skill_package_enabled") {
        const entry = packages.find(pkg => pkg.id === request.id);
        entry.enabled = request.body.enabled;
        return { ok: true, state: { registryEntry: entry } };
      }
      if (command === "preflight_skill_package") {
        if (window.rejectPreview) throw Error("Preview unavailable");
        return new Promise(resolve => { window.finishPreview = resolve; });
      }
      if (command === "import_skill_package" || command === "export_skill_package") return { ok: true };
      throw Error("Unexpected IPC: " + command);
    }, { shouldMockEvents: true });
    window.readKey = () => fetchOfficialKey("fixture");
    window.drop = payload => emit(TauriEvent.DRAG_DROP, payload);
    function Fixture({ t }) {
      const [project, setProject] = useState("");
      window.setProject = setProject;
      const controller = useSkillsWorkspaceController({
        endpoint: "fixture", runtimeConnected: true, bootstrapSkills: registry, isSkillsActive: true,
        showSkills() {}, refresh: async () => {}, t, setError: message => { if (message) throw Error(message); },
      });
      window.openSkills = () => controller.openSkills();
      return <Suspense>{controller.renderSkillsWorkspace({ selectedUnityProjectPath: project,
        onRefreshApprovals: () => calls.push(["refreshApprovals"]) })}</Suspense>;
    }
    initializeI18n().then(i18n => createRoot(document.getElementById("root")).render(<StrictMode><Fixture t={i18n.t} /></StrictMode>));
  ` },
  bundle: true, write: false, jsx: "automatic",
});
const browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
try {
  const page = await browser.newPage({ locale: "en-US", deviceScaleFactor: 2, viewport: { width: 1100, height: 900 } });
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  page.setDefaultTimeout(5000);
  const id = "fixture." + "identifier".repeat(8);
  const title = "Display" + "Name".repeat(22);
  await page.setContent('<div id="root"></div>');
  await page.evaluate(({ id, title }) => {
    window.packages = [
      { id, official: true, enabled: true, signature_status: "signed", riskLevel: "high", executionMode: "agentic",
        manifest: { title, execution: "deterministic", entrypoints: { unityTools: "tools", executionPlan: "steps" } } },
      { id: "legacy", name: "Legacy", author: "VRCForge", enabled: true },
    ];
  }, { id, title });
  await page.addStyleTag({ content: css });
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  await page.waitForFunction(() => window.openSkills !== undefined);
  await page.evaluate(() => window.openSkills());
  const manager = page.locator("[data-vrcforge-installed-skills]");
  const catalog = page.locator("[data-vrcforge-skill-catalog]");
  const editor = page.locator("[data-vrcforge-skill-editor]");
  const zone = manager.locator("[data-vrcforge-skill-dropzone]");
  await zone.getByText(copy.dropHint, { exact: true }).waitFor();
  const installed = manager.locator("[data-vrcforge-installed-skill-card]");
  const current = installed.filter({ hasText: title });
  const legacy = installed.filter({ hasText: "Legacy" });
  await current.waitFor();
  assert.equal(await installed.count(), 2);
  assert.ok(await manager.evaluate(el => el.open && el === el.parentElement.firstElementChild));
  assert.equal(await catalog.evaluate(el => el.open), false);
  assert.equal(await editor.evaluate(el => el.open), false);
  assert.ok((await manager.boundingBox()).y < (await editor.boundingBox()).y);
  assert.ok((await editor.boundingBox()).y < (await catalog.boundingBox()).y);
  await manager.getByText(copy.title, { exact: true }).click();
  assert.equal(await zone.isVisible(), false);
  await manager.getByText(copy.title, { exact: true }).click();
  await catalog.locator("summary").click();
  await catalog.getByText("Custom entry", { exact: true }).waitFor();
  const builtin = catalog.getByText("Builtin entry", { exact: true });
  assert.equal(await builtin.count(), 0);
  await catalog.locator("[data-vrcforge-show-builtin-skills]").click();
  await builtin.waitFor();
  await catalog.locator("summary").click();

  const governance = manager.getByText(copy.governance, { exact: true });
  assert.ok((await legacy.boundingBox()).y < (await zone.boundingBox()).y);
  assert.ok((await legacy.boundingBox()).y < (await governance.boundingBox()).y);
  assert.ok(await manager.getByText(copy.officialKey).isHidden());
  await governance.click();
  await manager.getByText(copy.officialKey, { exact: true }).click();
  await manager.getByText("fixture-fingerprint", { exact: true }).waitFor();
  assert.equal((await page.evaluate(() => window.readKey())).publicKeyPath, "public.pem");
  await governance.click();

  for (const card of [current, legacy]) await card.getByText(vskOpen.details, { exact: true }).click();
  for (const label of ["Official", "Signed", copy.risk.high, copy.executionMode.deterministic, copy.executionMode.deterministicDescription]) {
    assert.ok(await current.getByText(label, { exact: true }).isVisible(), label);
  }
  assert.ok(await legacy.getByText(copy.executionMode.agentic, { exact: true }).isVisible());
  assert.equal(await legacy.getByText("Official", { exact: true }).count(), 0);
  assert.ok(await legacy.getByText("Legacy", { exact: true }).evaluate(el =>
    el.offsetHeight === parseFloat(getComputedStyle(el).lineHeight)));
  const toggle = current.getByRole("switch");
  const prepare = current.getByRole("button", { name: copy.export, exact: true });
  await page.setViewportSize({ width: 390, height: 760 });
  for (const value of [title, id]) {
    assert.ok(await current.getByText(value, { exact: true }).evaluate(el =>
      el.scrollWidth <= el.clientWidth + 1 && el.scrollHeight <= el.clientHeight + 1 && el.offsetHeight > parseFloat(getComputedStyle(el).lineHeight)));
  }
  const [switchBox, exportBox] = await Promise.all([toggle.boundingBox(), prepare.boundingBox()]);
  assert.ok(switchBox.x + switchBox.width < exportBox.x || switchBox.y + switchBox.height < exportBox.y);
  assert.ok(await current.evaluate(el => el.scrollWidth <= el.clientWidth + 1));
  // A closed management section must not push the import controls out of the workspace.
  for (const width of [390, 320]) {
    await page.setViewportSize({ width, height: 760 });
    for (const expanded of [false, true]) {
      if (expanded) await governance.click();
      assert.equal(await manager.getByText("fixture-fingerprint", { exact: true }).isVisible(), expanded);
      const bounds = await manager.evaluate(panel => {
        const frame = panel.getBoundingClientRect();
        const outside = [...panel.querySelectorAll("button, input, [role=switch]")].filter(el => {
          const box = el.getBoundingClientRect();
          return el.checkVisibility() && (box.left < frame.left - 1 || box.right > frame.right + 1);
        });
        return { overflow: panel.scrollWidth > panel.clientWidth + 1, outside: outside.map(el => el.innerText || el.tagName) };
      });
      assert.deepEqual(bounds, { overflow: false, outside: [] }, "management at " + width + "px, expanded=" + expanded);
    }
    await governance.click();
  }
  await page.setViewportSize({ width: 1100, height: 900 });

  const install = current.getByRole("button", { name: copy.installUnityTools });
  assert.equal(await legacy.getByRole("button", { name: copy.installUnityTools }).count(), 0);
  assert.ok(await install.isDisabled());
  await page.evaluate(() => window.setProject("selected-project"));
  await install.click();
  await manager.getByText(copy.unityToolInstallQueued, { exact: true }).waitFor();
  assert.deepEqual(await page.evaluate(() => window.calls.slice(-2)), [
    ["request_unity_tool_install", { projectPath: "selected-project" }, id], ["refreshApprovals"],
  ]);
  const enabled = await current.getByText(copy.messages.packageEnabled, { exact: true }).evaluate(el => getComputedStyle(el).color);
  await toggle.click();
  await current.locator('[data-vrcforge-skill-package-enabled="false"]').waitFor();
  assert.equal(await toggle.getAttribute("aria-checked"), "false");
  assert.ok(await install.isDisabled());
  const disabled = await manager.getByText(copy.messages.packageDisabled, { exact: true }).evaluateAll(els =>
    els.map(el => getComputedStyle(el).color));
  assert.equal(disabled.length, 2);
  assert.ok(disabled.every(color => color === disabled[0] && color !== enabled));
  await toggle.click();
  await current.locator('[data-vrcforge-skill-package-enabled="true"]').waitFor();
  assert.deepEqual(await page.evaluate(() => window.calls.filter(([cmd]) => cmd === "set_skill_package_enabled")),
    [false, true].map(enabled => ["set_skill_package_enabled", { enabled, syncProjectedSkill: true }, id]));

  const exportPanel = manager.locator("details").filter({ has: page.getByText(copy.exportSection, { exact: true }) });
  assert.ok(await exportPanel.getByLabel(copy.outputPath).isHidden());
  await prepare.click();
  assert.equal(await exportPanel.getByLabel(copy.skillName).inputValue(), title);
  await exportPanel.getByLabel(copy.outputPath).fill("  exported.vsk  ");
  await exportPanel.getByRole("button", { name: copy.export, exact: true }).click();
  assert.deepEqual(await page.evaluate(() => window.calls.at(-1).slice(0, 2)), [
    "export_skill_package", { skillName: title, outputPath: "exported.vsk", release: false, privateKeyPath: undefined },
  ]);

  // Tauri supplies physical coordinates. Use a real drop event at two device pixels per CSS pixel.
  const drop = async (paths, outside = false) => {
    await zone.scrollIntoViewIfNeeded();
    await zone.evaluate((node, { paths, outside }) => {
      const rect = node.getBoundingClientRect();
      const x = outside ? rect.left - 1 : rect.left + rect.width / 2;
      const y = rect.top + rect.height / 2;
      return window.drop({ paths, position: { x: x * devicePixelRatio, y: y * devicePixelRatio } });
    }, { paths, outside });
  };
  const packageCalls = () => page.evaluate(() => window.calls
    .filter(([cmd]) => cmd === "preflight_skill_package" || cmd === "import_skill_package").map(item => item.slice(0, 2)));
  await drop(["outside.vsk"], true);
  await drop(["readme.txt"]);
  await manager.getByText(copy.dropInvalid, { exact: true }).waitFor();
  assert.deepEqual(await packageCalls(), []);
  await page.evaluate(() => { window.rejectPreview = true; });
  await drop(["failed.vsk"]);
  await manager.getByText("Preview unavailable", { exact: true }).waitFor();
  assert.deepEqual(await packageCalls(), [["preflight_skill_package", { packagePath: "failed.vsk" }]]);
  await page.evaluate(() => { window.rejectPreview = false; window.calls.length = 0; });
  const request = { packagePath: "C:/selected folder/first.VSK" };
  await drop(["not-a-package.txt", request.packagePath, "second.vsk"]);
  assert.deepEqual(await packageCalls(), [["preflight_skill_package", request]], "no import before preflight resolves");
  await page.evaluate(() => window.finishPreview({ ok: true, preview: { warnings: ["Preview warning"] } }));
  await manager.getByText(copy.messages.packageImported, { exact: true }).waitFor();
  assert.deepEqual(await packageCalls(), [["preflight_skill_package", request], ["import_skill_package", request]]);
  assert.equal(await zone.getByLabel(copy.packagePath).inputValue(), request.packagePath);
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}

assert.ok(locales.every((locale) => locale.package.executionMode.agentic && locale.package.risk.high), "all locales must expose smart execution and risk labels");
assert.ok(locales.every((locale) => /permission|权限|權限|権限/.test(locale.package.executionMode.deterministicDescription)), "deterministic mode must follow the current permission mode");
for (const locale of locales) {
  assert.ok(locale.package.dropHint && locale.package.dropInvalid, "all locales must define native skill drop copy");
  assert.ok(locale.package.pathToSkillAdvanced && locale.package.exportSection, "all locales must define advanced section labels");
  assert.ok(locale.package.installUnityTools && locale.package.unityToolInstallQueued && locale.package.unityToolNeedsUnity && locale.package.unityToolCompileHint, "all locales must define Unity tool install copy");
}
assert.ok(!locales[0].package.pathToSkillAdvanced.includes("工作流转"), "operation capture must not present workflows and Skills as separate capability types");
assert.ok(locales[0].package.pathToSkill.description.includes("原子工具"), "Skill authoring must explain that execution steps and atomic tools belong to the same Skill");
assert.ok(JSON.parse(config).app.security.csp.includes("asset:"), "asset protocol must be allowed for exact native dropped paths");
assert.equal(JSON.parse(config).app.windows[0].dragDropEnabled, true, "Tauri native drag/drop must be enabled");
