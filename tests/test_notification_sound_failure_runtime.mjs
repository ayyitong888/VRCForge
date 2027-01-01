import assert from "node:assert/strict";
import { build } from "esbuild";
import { chromium } from "playwright";

const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import { createRoot } from "react-dom/client";
    import { mockIPC } from "@tauri-apps/api/mocks";
    import { initializeI18n } from "./src/i18n";
    import { useQuestionNotifications } from "./src/features/attention/use-question-notifications";
    import { showApprovalNotification } from "./src/lib/approval-notifications";
    import { notifyBackgroundGoal } from "./src/lib/background-goal-notifications";
    import { saveAgentQuestionNotificationSounds } from "./src/lib/agent-question-notification-sound";
    const sound = { enabled: true, dataUrl: "data:audio/wav;base64,AAAA", name: "test" };
    saveAgentQuestionNotificationSounds({ ordinary: sound, blocking: sound });
    window.calls = [];
    window.audios = [];
    window.Audio = class {
      constructor() {
        if (window.mode === "constructor-throw") throw Error("Audio setup failed");
        this.mode = window.mode;
        window.audios.push(this);
      }
      play() {
        if (this.mode === "pending") return new Promise(() => {});
        return this.mode === "play-reject" ? Promise.reject(Error("Rejected")) : Promise.resolve();
      }
      pause() { this.paused = true; if (this.mode === "stop-throw") throw Error("Cannot pause"); }
      set currentTime(value) { if (this.mode === "stop-throw") throw Error("Cannot seek"); }
    };
    mockIPC(async (command, { request }) => { window.calls.push({ command, request }); });
    function Owner() {
      const notify = useQuestionNotifications(() => ({ id: "owner", title: "Fixture" }));
      window.question = (questionId, status = "pending") => notify([{
        questionId, status, sourceTool: "call_user", notifyOnCreate: true,
        sessionId: "owner-session", question: "Choose one", needsUserAction: true,
      }]);
      return null;
    }
    window.approval = id => showApprovalNotification({id}, "title", "body");
    window.sendAll = id => {
      window.mode = id;
      window.calls = [];
      window.question(id);
      void window.approval(id);
      void notifyBackgroundGoal({status: "blocked_question"}, true, key => key, id);
    };
    initializeI18n().then(() => createRoot(document.getElementById("root")).render(<Owner />));
  ` }, bundle: true, write: false, jsx: "automatic", define: { "import.meta.url": "location.href" },
});
const browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
try {
  const page = await browser.newPage({ locale: "en-US" });
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  await page.route("**/*", route => route.fulfill({ contentType: "text/html", body: '<div id="root"></div>' }));
  await page.goto("https://fixture.test/");
  await page.clock.install();
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  await page.waitForFunction(() => !!window.question);
  for (const mode of ["constructor-throw", "play-reject", "pending", "success"]) {
    if (mode === "success") {
      await page.evaluate(async () => { window.mode = "stop-throw"; await window.approval("primer"); });
    }
    await page.evaluate(mode => window.sendAll(mode), mode);
    if (mode === "pending") await page.clock.runFor(1800);
    const calls = await page.evaluate(() => window.calls);
    assert.deepEqual(calls.map(call => call.command).sort(),
      ["show_agent_question_notification", "show_approval_notification", "show_background_goal_notification"], mode);
    assert.ok(calls.every(call => call.request.silent === (mode === "success")), mode);
    if (mode === "pending") {
      const stopped = await page.evaluate(() => window.audios.filter(audio => audio.mode === "pending").map(audio => audio.paused));
      assert.deepEqual(stopped, [true, true, true]);
      await page.evaluate(() => {
        window.mode = "success";
        window.question("pending", "answered");
        window.question("pending");
      });
      assert.equal(await page.evaluate(() => window.calls.at(3)?.request.questionId), "pending", "the timed-out question can notify again");
    }
  }
  const played = await page.evaluate(() => window.audios.length);
  await page.evaluate(() => window.approval("success"));
  assert.equal(await page.evaluate(() => window.audios.length), played, "a toast retry reuses the played sound receipt");
  assert.equal(await page.evaluate(() => window.calls.at(-1).request.silent), true);
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
