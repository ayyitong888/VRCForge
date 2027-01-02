import assert from "node:assert/strict";
import test from "node:test";
import { deliveryPage } from "../../../tests/fixtures/chat-delivery.mjs";

test("a blocked turn shows the model's explanation once and keeps distinct notices", () => deliveryPage(`
  import { initializeI18n } from "./src/i18n";
  import { ConversationCard } from "./src/components/chat/conversation-card";
  await initializeI18n();
  window.show = ({ text, reason, code = "task_blocked", developer = false, hardError }) => {
    const plan = {
      nextStep: "paused", taskCompletion: { status: "blocked" },
      reply: text || reason, publicMessages: text ? [{ id: "final", phase: "final_answer", text }] : [],
      businessStatus: { code, message: reason, next: "Open the project." }, hardError,
    };
    render(<ConversationCard item={{ id: "answer", type: "agent", response: { plan } }}
      developerOptionsEnabled={developer} />);
  };
`, async page => {
  const show = args => page.evaluate(input => window.show(input), args);
  const reason = "The editor is not connected.";
  const text = "I saved your changes. Testing is blocked because the editor is offline.";
  const status = page.locator("[data-vrcforge-terminal-status]");
  await show({ text, reason });
  assert.equal(await page.locator("[data-vrcforge-final-reply]").innerText(), text);
  assert.equal(await status.count(), 0);
  await show({ text, reason, developer: true, hardError: { code: "provider_timeout" } });
  assert.equal(await page.locator("[data-vrcforge-hard-error]").count(), 1);
  assert.ok((await page.locator("[data-chat-tool-diagnostics]").allTextContents()).some(s => s.includes(reason)));

  await show({ reason });
  assert.equal(await status.innerText(), reason, "an unpublished plan.reply cannot replace the status");
  await show({ text, reason, code: "runtime_continuation_interrupted" });
  assert.equal(await status.innerText(), reason);
  await show({ text: "I checked. " + reason, reason, code: "runtime_continuation_interrupted" });
  assert.equal((await page.locator("body").innerText()).split(reason).length - 1, 1);
}));
