import assert from "node:assert/strict";
import { createStartupBrowserFixture } from "./test_startup_splash_browser.mjs";
import { en, history, openWorkspace } from "./test_sidebar_project_navigation_ui.mjs";

const fixture = await createStartupBrowserFixture();
try {
  const chat = history("vision");
  const notices = en.notifications;
  chat.items.push({ id: "prior", type: "agent", createdAt: chat.createdAt, response: {
    ok: true, sessionId: chat.sessionId, turnId: "prior",
    plan: { reply: "Previous inspection" },
    vision: { status: "error", errorType: "input_invalid", retryable: false, retainImages: false },
  } });
  const { page, composer, errors } = await openWorkspace(fixture.openStartup, {
    chats: [chat],
    async respond({ path, body }, route) {
      if (path !== "/api/app/agent/message") return;
      await route.fulfill({ headers: { "Access-Control-Allow-Origin": "*" }, json: {
        ok: true, sessionId: chat.sessionId, clientTurnId: body.clientTurnId, turnId: "new-vision",
        status: "completed", plan: { nextStep: "done", reply: "Inspection reported" },
        skill: { tool: "vrcforge_vision_audit_multi", result: { results: [
          { ok: true }, { providerError: { errorType: "transient_provider_failure", retryable: true, retainImages: true } },
        ] } },
      } });
      return true;
    },
  });
  await page.locator('[data-vrcforge-chat-id="vision"]').click();
  const vision = page.locator("[data-chat-vision-error]");
  await vision.waitFor();
  assert.equal(await vision.innerText(), notices.visionInput + " " + notices.visionReattach);
  await composer.fill("Inspect again");
  await composer.press("Enter");
  await vision.nth(1).waitFor();
  assert.equal(await vision.nth(1).innerText(), notices.visionBusy + " " + notices.visionRetryable);
  const toast = page.locator(".transient-failure-toast");
  assert.equal(await toast.count(), 0, "a vision error stays with its turn without a second notification");

  const input = page.locator("[data-chat-composer-dock] input[type=file]");
  const binary = { name: "sample.bin", mimeType: "application/octet-stream", buffer: Buffer.from([0, 1, 2]) };
  await input.setInputFiles(binary);
  await page.getByText(en.attachments.inlineUnsupported, { exact: true }).waitFor();
  assert.equal(await toast.count(), 0, "a metadata-only attachment already explains its limitation inline");
  const now = Date.now();
  await page.clock.install({ time: new Date(now) });
  await page.clock.pauseAt(new Date(now + 1000));
  const files = Array.from({ length: 10 }, (_, i) => ({ ...binary, name: `sample-${i}.bin` }));
  await input.setInputFiles(files);
  const alert = toast.getByRole("alert");
  await alert.getByText(notices.uploadFailed, { exact: true }).waitFor();
  assert.ok((await alert.innerText()).includes(en.attachments.limitOneTurn.replace("{{max}}", "10")));
  assert.equal(await page.locator("[data-attachment-capability]").count(), 10);
  await page.getByText("sample-8.bin", { exact: true }).waitFor();
  assert.equal(await page.getByText("sample-9.bin", { exact: true }).count(), 0);
  await page.clock.fastForward(2999);
  assert.equal(await alert.isVisible(), true);
  await page.clock.fastForward(1);
  await toast.waitFor({ state: "detached" });
  assert.equal(await vision.count(), 2);
  await input.setInputFiles(binary);
  await alert.getByText(en.attachments.limitReached.replace("{{max}}", "10"), { exact: true }).waitFor();
  const dismiss = toast.getByRole("button", { name: notices.dismiss });
  await dismiss.locator("svg").waitFor();
  await dismiss.click();
  await toast.waitFor({ state: "detached" });
  assert.deepEqual(errors, []);
  console.log("PASS: persistent native and tool vision failures, attachment capability, 3000 ms upload notice and dismissal");
} finally {
  await fixture.close();
}
