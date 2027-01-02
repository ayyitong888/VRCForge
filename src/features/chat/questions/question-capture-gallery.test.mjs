import assert from "node:assert/strict";
import test from "node:test";
import { deliveryPage } from "../../../../tests/fixtures/chat-delivery.mjs";

const observations = [{
  avatarPath: "Scene/Avatar", stateIndex: 0, observationRunId: "run", coverageComplete: false,
  uncoveredRegions: ["state:0", "state:3"], unreadTaskIndices: [2],
  confirmedFindings: [{ region: "sleeve", confirmedProtrudingCount: 4 }],
  transientFindings: [{ region: "elbow", sampleIndices: [0], confirmedProtrudingCount: 2 }],
}];
const facts = { status: "inconclusive", diagnostic: true, incomplete: true, predatesFeedback: true, observations };
const captures = ["full", "upper", "lower"].map((label, index) => ({
  label, sessionId: "session", resourceUri: "frame-" + index,
  observation: {
    avatarPath: "Scene/Avatar", avatarInstanceId: -28024, viewIndex: index,
    sampleRole: ["baseline", "switch", "follow_up"][index], actualElapsedSeconds: 0.25,
  },
}));

test("visual review keeps captions and risk notices separate from developer diagnostics", () => deliveryPage(`
  import { initializeI18n, setLocale } from "./src/i18n";
  import { ToolDiagnosticsContext } from "./src/components/chat/chat-tool-detail";
  import { QuestionCaptureGallery } from "./src/features/chat/questions/question-capture-gallery";
  await initializeI18n();
  await setLocale("zh-CN");
  window.show = ({ captures, reviewFacts, developer, featured }) => render(
    <ToolDiagnosticsContext.Provider value={developer}>
      <QuestionCaptureGallery captures={captures} reviewFacts={reviewFacts} featured={featured} />
    </ToolDiagnosticsContext.Provider>
  );
`, async page => {
  const show = (reviewFacts, developer = false, featured = false) => page.evaluate(
    props => window.show(props), { captures, reviewFacts, developer, featured },
  );
  const reminder = page.locator("[data-review-facts]");
  const details = page.locator("[data-question-review-diagnostics]");
  await show(facts, false, true);
  const body = await page.locator("body").textContent();
  assert.match(body, /Avatar.*全身.*基准.*上半身.*刚切换.*下半身.*复查/);
  assert.doesNotMatch(body, /-28024|full|0\.25|state:|sleeve|elbow|诊断|覆盖|未读|未测|穿出|外观偏好|技术验收/);
  assert.equal(await details.count(), 0);
  assert.equal(await reminder.count(), 0);

  for (const [risk, message] of [
    [{ temporaryHidden: true }, /隐藏/],
    [{ changedSinceCapture: true }, /拍摄后模型已修改/],
    [{ status: "clipping" }, /穿模/],
    [{ temporaryHidden: true, changedSinceCapture: true, status: "clipping" }, /隐藏.*已修改.*穿模/],
  ]) {
    await show(risk);
    assert.equal(await reminder.count(), 1);
    assert.match(await reminder.innerText(), message);
  }

  await show(facts, true);
  const summary = details.locator("summary");
  assert.equal(await summary.innerText(), "查看观测诊断详情");
  assert.equal(await details.locator("pre").isVisible(), false);
  await summary.click();
  const debug = JSON.parse(await details.locator("pre").innerText());
  assert.deepEqual(debug.reviewFacts, facts);
  assert.deepEqual(debug.captures.map(c => c.observation), captures.map(c => c.observation));
  await show(facts, false);
  assert.equal(await details.count(), 0);
}));
