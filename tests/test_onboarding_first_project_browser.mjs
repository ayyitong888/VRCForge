import { selectAppOption } from "./fixtures/app-select.mjs";
import assert from "node:assert/strict";
import { readFile, mkdtemp, rm } from "node:fs/promises";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { extname, resolve, sep } from "node:path";
import { chromium } from "playwright";
import { build } from "vite";

const scratch = await mkdtemp(resolve(tmpdir(), "vrcforge-first-project-"));
const types = { ".html": "text/html", ".js": "text/javascript", ".css": "text/css" };
const server = createServer(async (request, response) => {
  const path = new URL(request.url, "http://localhost").pathname;
  const file = resolve(scratch, `.${path === "/" ? "/index.html" : path}`);
  if (!file.startsWith(scratch + sep)) { response.writeHead(403).end(); return; }
  try {
    const contents = await readFile(file);
    response.writeHead(200, { "Content-Type": types[extname(file)] || "application/octet-stream" });
    response.end(contents);
  } catch {
    response.writeHead(404).end();
  }
});
let browser;
const pageErrors = [];
try {
  await build({ configLoader: "runner", cacheDir: resolve(scratch, "cache"), logLevel: "error", build: { outDir: scratch, minify: false } });
  await new Promise((done) => server.listen(0, "127.0.0.1", done));
  const origin = `http://127.0.0.1:${server.address().port}`;
  browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  const page = await browser.newPage({ viewport: { width: 1100, height: 720 }, reducedMotion: "reduce", locale: "ja-JP" });
  page.setDefaultTimeout(12_000);
  page.on("pageerror", (error) => pageErrors.push(error.message));
  page.on("console", (message) => {
    if (message.type() === "error" && /Error:|vrcforge:/.test(message.text())) pageErrors.push(message.text());
  });
  const projects = [
    { path: "D:/Fixture/FirstProject", name: "FirstProject", projectType: "unity", sources: ["custom"] },
    { path: "D:/Fixture/OtherProject", name: "OtherProject", projectType: "unity", sources: ["custom"] },
  ];
  const tools = { status: "ok", detail: { readiness: { ready: true }, vrcForgeToolsCount: 37 } };
  const readiness = [];
  let scopedProject = projects[1].path;
  const messages = [];
  const writes = [];
  const probes = [];
  let gatewayEnabled = false;
  let apiConfig = { configured: true, provider: "custom", model: "deployment-A", api_type: "chat_completions",
    base_url: "https://fixture.openai.azure.com/openai/v1", apiKeyPresent: true, credentialFingerprint: "fixture" };
  await page.route("**/*", async (route) => {
    const url = new URL(route.request().url());
    // Cold settings chunks can arrive after the tour script.
    if (url.origin === origin && /\/settings-workspace-.*\.js$/.test(url.pathname)) {
      await new Promise((resolve) => setTimeout(resolve, 700));
    }
    if (url.origin === origin) return route.continue();
    if (!url.pathname.startsWith("/api/")) return route.abort();
    const health = { ok: true, version: "fixture", components: { vrcForgeUnityTools: tools }, projects: { projects }, state: {} };
    let json = { ok: true, tasks: [], actions: [], questions: [], runs: [], items: [], sources: [], settings: {}, approvals: [] };
    switch (url.pathname) {
      case "/api/app/unity/readiness/refresh":
        readiness.push(route.request().postDataJSON()?.projectPath);
        json = { ok: true, projectPath: scopedProject, components: { vrcForgeUnityTools: tools } };
        break;
      case "/api/app/bootstrap":
        json = { ok: true, app: { name: "VRCForge" }, health, apiConfig, permission: { pending: [] }, approvals: [] };
        break;
      case "/api/app/chats": json = { ok: true, entries: [], sources: [], chats: [] }; break;
      case "/api/app/external-agent/connectors":
        json = { ok: true, gateway: { enabled: gatewayEnabled }, contextProjectPath: "", clients: {}, connectorActions: {}, clientConfigs: {} };
        break;
      case "/api/chatgpt/status": json = { accounts: [], pending: false }; break;
      case "/api/app/agent/memory/review": json = { ok: true, runStatus: { state: "idle" }, candidates: [] }; break;
      case "/api/config":
        if (route.request().method() === "POST") {
          const { provider, model, base_url, api_type } = route.request().postDataJSON();
          writes.push({ provider, model, base_url, api_type });
          apiConfig = { ...apiConfig, provider, model, base_url, api_type };
        }
        json = { ok: true, apiConfig };
        break;
      case "/api/app/provider/test":
        if (route.request().method() === "POST") probes.push(route.request().postDataJSON().model);
        json = { ok: true, capability: "text", status: "passed", message: "Fixture provider", credentialFingerprint: "fixture" };
        break;
      case "/api/app/agent/message": messages.push(route.request().postDataJSON()); break;
    }
    return route.fulfill({ json, headers: { "Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "*" } });
  });
  await page.goto(origin, { waitUntil: "domcontentloaded" });
  const languageGate = page.locator("[data-vrcforge-onboarding-language-gate]");
  const cannotDismiss = async modal => {
    await modal.waitFor();
    await page.keyboard.press("Escape");
    await page.mouse.click(2, 2);
    assert.equal(await modal.isVisible(), true);
  };
  await cannotDismiss(languageGate);
  assert.equal(await languageGate.locator('[data-vrcforge-onboarding-language-option="ja-JP"]').getAttribute("aria-pressed"), "true");
  const skipLanguage = languageGate.locator("[data-vrcforge-onboarding-skip]");
  assert.equal(await skipLanguage.count(), 1, "a new user can enter the workspace without confirming a language");
  await skipLanguage.click();
  await languageGate.waitFor({ state: "detached" });
  await page.locator("[data-vrcforge-composer-dropzone] textarea").waitFor();
  assert.equal(await page.evaluate(() => localStorage.getItem("vrcforge-locale")), null);
  // Exercise the independent explicit language-selection path on a fresh launch.
  await page.evaluate(() => localStorage.removeItem("vrcforge_onboarded"));
  await page.reload({ waitUntil: "domcontentloaded" });
  const locales = ["zh-CN", "zh-TW", "ja-JP", "en-US"];
  for (const locale of locales) {
    const option = languageGate.locator(`[data-vrcforge-onboarding-language-option="${locale}"]`);
    await option.click();
    assert.equal(await option.getAttribute("aria-pressed"), "true");
    assert.equal(await option.getAttribute("data-state"), "selected");
    assert.equal(await languageGate.locator('[aria-pressed="true"]').count(), 1);
    assert.equal(await option.locator("svg").count(), 1);
    const idle = languageGate.locator('[data-state="idle"]').first();
    assert.equal(await idle.getAttribute("aria-pressed"), "false");
    assert.notEqual(await option.evaluate(el => getComputedStyle(el).backgroundColor), await idle.evaluate(el => getComputedStyle(el).backgroundColor));
  }
  await languageGate.locator("[data-vrcforge-onboarding-language-continue]").click();
  const overlay = page.locator("[data-vrcforge-onboarding]");
  await cannotDismiss(overlay);
  const checklist = overlay.locator("[data-vrcforge-onboarding-checklist]");
  const steps = checklist.locator("[data-vrcforge-onboarding-checklist-item]");
  const current = checklist.locator('[aria-current="step"]');
  const providerStep = steps.first();
  assert.equal(await current.getAttribute("data-position"), "current");
  assert.equal(await providerStep.getAttribute("data-state"), "pending");
  assert.equal(await providerStep.locator("svg circle").count(), 1);
  assert.equal(await steps.nth(1).getAttribute("data-position"), "other");
  assert.notEqual(await providerStep.evaluate(el => getComputedStyle(el).backgroundColor),
    await steps.nth(1).evaluate(el => getComputedStyle(el).backgroundColor));
  await overlay.getByRole("combobox", { name: "Language" }).click();
  assert.deepEqual((await page.getByRole("option").evaluateAll(entries => entries.map(el => el.dataset.value))).sort(), locales.slice().sort());
  await page.keyboard.press("Escape");
  assert.equal(await overlay.locator("[data-vrcforge-onboarding-skip]").isVisible(), true);
  assert.equal(await page.evaluate(() => localStorage.getItem("vrcforge-locale")), "en-US");
  await overlay.getByRole("button", { name: "Set up internal AI" }).click();
  const continueChip = page.getByRole("button", { name: /Continue Onboarding/ });
  const nextTour = page.locator(".driver-popover-next-btn");
  const refreshModels = page.locator('[data-onboarding-provider="models-refresh"].driver-active-element');
  for (const step of ["connection", "credentials", "endpoint"]) {
    await page.locator(`[data-onboarding-provider="${step}"].driver-active-element`).waitFor();
    await nextTour.click();
  }
  await refreshModels.waitFor();
  for (const width of [1100, 900]) {
    await page.setViewportSize({ width, height: 720 });
    assert.equal(await continueChip.count(), 0, `floating onboarding chip overlays the highlighted refresh control at width ${width}`);
    await refreshModels.click({ trial: true });
  }
  await nextTour.click();
  const modelInput = page.locator('[data-onboarding-provider="model"].driver-active-element input').first();
  for (const width of [1100, 900]) {
    await page.setViewportSize({ width, height: 720 });
    assert.equal(await continueChip.count(), 0, `floating onboarding chip overlays the highlighted model input at width ${width}`);
    await modelInput.click({ trial: true });
  }
  await page.locator(".vrcforge-provider-tour-return").click();
  const next = overlay.getByRole("button", { name: "Next", exact: true });
  await overlay.getByText(/Your AI configuration is saved/).waitFor();
  assert.equal(await next.isDisabled(), true);
  assert.deepEqual(writes, [], "viewing a saved model must not save it again");
  await overlay.getByRole("button", { name: "Set up internal AI" }).click();
  const provider = page.locator('[data-onboarding-provider="connection"].driver-active-element [role=combobox]');
  assert.equal(await provider.innerText(), "Azure OpenAI v1");
  await selectAppOption(provider, "qwen");
  await nextTour.click();
  const endpoint = page.locator('[data-onboarding-provider="endpoint"].driver-active-element input');
  assert.match(await endpoint.inputValue(), /\{WorkspaceId\}/);
  const url = "https://fixture.cn-beijing.maas.aliyuncs.com/compatible-mode/v1";
  await endpoint.fill(url);
  await nextTour.click();
  await page.locator('[data-onboarding-provider="credentials"].driver-active-element input').fill("fixture-only");
  await nextTour.click();
  await refreshModels.waitFor();
  await nextTour.click();
  await modelInput.fill("fixture-model");
  await nextTour.click();
  const actions = page.locator('[data-onboarding-provider="actions"].driver-active-element');
  const save = actions.getByRole("button", { name: "Save", exact: true });
  await save.click();
  await page.waitForFunction(() => document.querySelector('[data-onboarding-provider="credentials"] input')?.value === "");
  assert.deepEqual(writes, [{ provider: "custom", model: "fixture-model", base_url: url, api_type: "chat_completions" }]);
  assert.deepEqual(probes, []);
  assert.ok(await actions.isVisible(), "saving alone must not exit the tour");
  await page.keyboard.press("Escape");
  await overlay.getByText(/Your AI configuration is saved/).waitFor();
  assert.equal(await next.isDisabled(), true);
  assert.equal(await page.evaluate(() => localStorage.getItem("vrcforge_onboarded")), null);
  assert.equal(await page.evaluate(() => localStorage.getItem("vrcforge-locale")), "en-US");
  gatewayEnabled = true;
  await page.evaluate(() => localStorage.removeItem("vrcforge_onboarding_language_gate_completed"));
  await page.reload({ waitUntil: "domcontentloaded" });
  await overlay.waitFor();
  assert.equal(await languageGate.count(), 0, "legacy saved locale bypasses the gate");
  assert.equal(await page.evaluate(() => localStorage.getItem("vrcforge_onboarding_language_gate_completed")), "true");
  await overlay.getByRole("button", { name: "Configure MCP client" }).click();
  await page.locator(".vrcforge-provider-tour-return").click();
  await overlay.getByText(/configured your MCP client manually/).waitFor();
  assert.equal(await overlay.getByText(/self-test passed/i).count(), 0);
  await overlay.getByRole("button", { name: "Next", exact: true }).click();
  await overlay.getByRole("button", { name: "Select Project", exact: true }).waitFor();
  await overlay.getByRole("button", { name: "Back", exact: true }).click();
  await overlay.getByRole("button", { name: "Set up internal AI" }).click();
  assert.equal(await provider.innerText(), "Qwen / Alibaba Cloud Bailian");
  assert.equal(await page.locator('[data-onboarding-provider="model"] input').inputValue(), "fixture-model");
  // Complete the independent provider check to reach the project picker.
  for (const step of ["connection", "credentials", "endpoint", "models-refresh", "model"]) {
    await page.locator(`[data-onboarding-provider="${step}"].driver-active-element`).waitFor();
    await nextTour.click();
  }
  await actions.getByRole("button", { name: "Test connection", exact: true }).click();
  await overlay.getByText("Connection test passed", { exact: true }).waitFor();
  assert.equal(await providerStep.getAttribute("data-state"), "done");
  assert.equal(await providerStep.getAttribute("aria-current"), "step");
  assert.equal(await providerStep.locator("svg path").count(), 1);
  assert.equal(await providerStep.locator("svg circle").count(), 0);
  assert.notEqual(await providerStep.locator("svg").evaluate(el => getComputedStyle(el).color),
    await steps.nth(1).locator("svg").evaluate(el => getComputedStyle(el).color));
  await overlay.getByRole("button", { name: "Next", exact: true }).click();
  assert.deepEqual(probes, ["fixture-model"]);
  assert.equal(writes.length, 1);
  assert.equal(await page.evaluate(() => localStorage.getItem("vrcforge_onboarded")), null);
  const selectProject = overlay.getByRole("button", { name: "Select Project", exact: true });
  assert.ok(await selectProject.isVisible());
  assert.equal(await overlay.getByRole("button", { name: "Ask for setup help" }).count(), 0);
  assert.equal(await current.getAttribute("data-state"), "pending", "a nonempty project list is not a selection");
  await selectProject.click();
  await page.getByRole("dialog").getByRole("button", { name: /FirstProject/ }).click();
  await overlay.waitFor();
  assert.equal(await current.getAttribute("data-state"), "done");
  await overlay.getByRole("button", { name: "Next", exact: true }).click();
  await overlay.getByText(/Keep Unity open/).waitFor();
  assert.equal(await current.getAttribute("data-state"), "pending", "readiness from another project must not satisfy this one");
  assert.doesNotMatch(await overlay.innerText(), /\/\s*68\b/);
  assert.equal(readiness.at(-1), projects[0].path);
  scopedProject = projects[0].path;
  await overlay.getByRole("button", { name: "Retry", exact: true }).click();
  await overlay.getByText(/Connected to Unity/).waitFor();
  assert.equal(await current.getAttribute("data-state"), "done");
  assert.equal(await steps.count(), 3);
  assert.equal(await steps.locator('svg circle').count(), 0);
  assert.equal(readiness.at(-1), projects[0].path);
  assert.deepEqual(messages, []);
  assert.deepEqual(pageErrors, []);
  console.log("PASS cold onboarding, read-only Azure, Bailian save and verification, legacy language, manual MCP, project selection without chat");
} catch (error) {
  if (pageErrors.length) console.error(pageErrors);
  throw error;
} finally {
  await browser?.close();
  server.closeAllConnections();
  await new Promise((done) => server.close(done));
  await rm(scratch, { recursive: true, force: true });
}
