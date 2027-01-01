import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { createStartupBrowserFixture } from "./test_startup_splash_browser.mjs";

const startup = await createStartupBrowserFixture();
const errors = [];
try {
  const page = await startup.openStartup({
    enabled: false, connected: true, viewport: { width: 900, height: 480 },
    beforeNavigate: async page => {
      page.setDefaultTimeout(12000);
      page.on("pageerror", error => errors.push(error.message));
      await page.addInitScript(() => {
        const ipc = window.__TAURI_INTERNALS__;
        const invoke = ipc.invoke;
        const register = ipc.transformCallback;
        const callbacks = new Map();
        ipc.transformCallback = callback => {
          const id = register(callback);
          callbacks.set(id, callback);
          return id;
        };
        const state = window.vsk = {
          pending: ["bad.vsk", "errors.vsk", "late.vsk", "unverified.vsk", "unverified.vsk"],
          checks: [], imports: [], drains: 0,
        };
        ipc.invoke = async (command, args) => {
          if (command === "plugin:event|listen" && args.event === "vrcforge:vsk-open") {
            state.notify = callbacks.get(args.handler);
          }
          if (command === "take_pending_vsk_paths") {
            state.drains++;
            return state.pending.splice(0);
          }
          if (command === "preflight_skill_package") {
            const { packagePath } = args.request.body;
            state.checks.push(args.request.body);
            if (packagePath === "bad.vsk") return { ok: false, preview: {} };
            if (packagePath === "errors.vsk") return { ok: true, preview: { errors: ["Invalid manifest"] } };
            if (packagePath === "late.vsk") return new Promise(resolve => { state.finishLate = resolve; });
            if (packagePath === "unverified.vsk") return { ok: true, preview: {
              manifest: { name: "Unverified", official: true, officialPublisher: "Untrusted claim",
                description: "<b>Untrusted description</b>" },
            } };
            if (packagePath === "governed.vsk") return { ok: true, preview: {
              manifest: { name: "Reviewed package" },
              governance: { official: true, officialPublisher: "Governance publisher" },
            } };
            if (packagePath === "verified.vsk") return { ok: true, preview: {
              official: true, officialPublisher: "Verified studio",
              manifest: { name: "Current package", author: "Package author" }, signature_status: "signed",
              signer_fingerprint: "fixture-fingerprint", governance: { signerTrustStatus: "trusted" },
            } };
            return { ok: true, preview: { manifest: { name: packagePath } } };
          }
          if (command === "import_skill_package") {
            state.imports.push(args.request.body);
            return new Promise(resolve => { state.finish = resolve; });
          }
          if (command === "fetch_project_prefs") return { ok: true, customPaths: [], hiddenPaths: [] };
          if (command === "fetch_runtime_continuations") return [];
          if (command === "fetch_sub_agents") return { ok: true, tasks: [] };
          if (command === "fetch_skills") return { ok: true, skills: [], count: 0 };
          if (command === "fetch_skill_packages") return { installed: [], audit: [] };
          if (command === "fetch_official_skill_signing_key") return { key: {} };
          if (command === "check_skills") return { checks: [] };
          return invoke(command, args);
        };
      });
    },
  });
  assert.equal(await page.evaluate(() => window.vsk.drains), 0);
  await page.evaluate(() => window.startupReplay.send({ ok: true, status: "ready" }));
  const dialog = page.getByRole("dialog", { name: "Import this Skill package?" });
  const cancel = dialog.getByRole("button", { name: "Cancel" });
  const confirm = dialog.getByRole("button", { name: "Confirm import" });
  for (const reason of ["Package verification failed.", "Invalid manifest"]) {
    await dialog.getByRole("alert").filter({ hasText: reason }).waitFor();
    assert.ok(await confirm.isDisabled());
    assert.ok(await cancel.evaluate(button => button === document.activeElement));
    await cancel.click();
  }
  await dialog.getByRole("status").waitFor();
  assert.ok(await confirm.isDisabled());
  await cancel.click();
  await dialog.getByText("Unverified", { exact: true }).waitFor();
  await page.evaluate(() => window.vsk.finishLate({ ok: true, preview: { manifest: { name: "Stale result" } } }));
  await dialog.locator("summary").click();
  assert.ok(await dialog.getByText("<b>Untrusted description</b>", { exact: true }).isVisible());
  assert.match(await dialog.innerText(), /Author · Not provided/);
  assert.doesNotMatch(await dialog.innerText(), /Untrusted claim|Verified publisher|Stale result/);
  await cancel.click();
  await dialog.waitFor({ state: "detached" });

  const enqueue = paths => page.evaluate(paths => {
    window.vsk.pending.push(...paths);
    window.vsk.notify({ event: "vrcforge:vsk-open" });
  }, paths);
  const paths = Array.from({ length: 33 }, (_, index) => "queued-" + index + ".vsk");
  await enqueue(paths);
  for (const path of paths.slice(0, 32)) {
    await dialog.getByText(path, { exact: true }).first().waitFor();
    await cancel.click();
  }
  await dialog.waitFor({ state: "detached" });
  await enqueue(["governed.vsk", "verified.vsk"]);
  await dialog.getByText("Reviewed package", { exact: true }).waitFor();
  await dialog.locator("summary").click();
  assert.match(await dialog.innerText(), /Verified publisher · Governance publisher/);
  await dialog.locator("summary").click();
  await cancel.click();
  await dialog.getByText("Current package", { exact: true }).waitFor();
  assert.deepEqual(await page.evaluate(() => window.vsk.imports), []);
  assert.deepEqual(await page.evaluate(() => window.vsk.checks),
    ["bad.vsk", "errors.vsk", "late.vsk", "unverified.vsk", ...paths.slice(0, 32), "governed.vsk", "verified.vsk"].map(packagePath => ({ packagePath })));
  assert.equal(await dialog.locator("details").getAttribute("open"), null);
  await dialog.locator("summary").click();
  const text = await dialog.innerText();
  for (const detail of ["Package author", "Signed", "Trusted", "Verified studio", "fixture-fingerprint", "verified.vsk"]) {
    assert.ok(text.includes(detail), detail);
  }
  assert.ok(await dialog.locator("h2").evaluate(title => {
    const body = title.parentElement;
    return body.clientHeight <= innerHeight * 0.85 + 1 && getComputedStyle(body).overflowY === "auto";
  }));
  assert.ok(await confirm.isEnabled(), "valid preflight must enable import");
  await confirm.evaluate(button => { button.click(); button.click(); });
  await page.getByRole("progressbar", { name: "Importing…" }).waitFor();
  await page.keyboard.press("Escape");
  assert.ok(await page.getByRole("progressbar").isVisible());
  assert.deepEqual(await page.evaluate(() => window.vsk.imports), [{ packagePath: "verified.vsk" }]);
  await page.evaluate(() => window.vsk.finish({ ok: true, changed: true }));
  await page.waitForFunction(() => document.activeElement?.hasAttribute("data-vsk-done"));
  await page.getByRole("button", { name: "Manage Skills" }).click();
  await page.locator("[data-vrcforge-installed-skills]").waitFor();
  assert.deepEqual(errors, []);
} finally {
  await startup.close();
}

for (const language of ["zh-CN", "zh-TW", "en-US", "ja-JP"]) {
  const locale = JSON.parse(await readFile(new URL(`../src/locales/${language}.json`, import.meta.url), "utf8"));
  for (const key of ["title", "author", "path", "details", "notProvided", "signature", "signerTrust", "signerTrustUnknown", "signerFingerprint", "checking", "invalid", "confirm", "importing", "imported", "done", "manage"]) {
    assert.ok(locale.vskOpen[key], `${language}.${key}`);
  }
  assert.equal(locale.vskOpen.signatureStatus.signed, language === "en-US" ? "Signed" : language === "ja-JP" ? "署名済み" : language === "zh-CN" ? "已签名" : "已簽章");
  for (const status of ["trusted", "untrusted", "revoked", "unsigned_dev"]) assert.ok(locale.vskOpen.signerTrustStatus[status], `${language}.signerTrustStatus.${status}`);
}
