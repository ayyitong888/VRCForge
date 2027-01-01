import assert from "node:assert/strict";
import test from "node:test";
import * as module from "../src/lib/agent-question-notifications.ts";
import { deliveryPage } from "./fixtures/chat-delivery.mjs";

test("a toast opens its owner only, with no answer or approval side effects", async () => {
  await deliveryPage(`
    import { mockIPC } from "@tauri-apps/api/mocks";
    import { emit } from "@tauri-apps/api/event";
    import { useQuestionNotifications } from "./src/features/attention/use-question-notifications";
    import { useNotificationActions } from "./src/features/attention/use-notification-actions";
    const owner = { id: "owner", sessionId: "session", title: "Original chat", items: [] };
    const other = { ...owner, id: "visible", sessionId: "other" };
    const question = { questionId: "q", sessionId: owner.sessionId, question: "Choose\\n clothing",
      status: "pending", notifyOnCreate: true };
    window.Audio = class { async play() {} pause() {} };
    const calls = window.calls = [];
    window.opened = [];
    window.shown = [];
    mockIPC((command, {request}) => {
      calls.push({command, request});
      if (command === "fetch_agent_questions") return { ok: true, questions: [
        { ...question, questionId: "wrong" }, { ...question, questionId: "restored" },
        { ...question, sessionId: "gone", questionId: "orphan" },
      ] };
    }, { shouldMockEvents: true });
    function Harness() {
      const notify = useQuestionNotifications(id => id === owner.sessionId ? owner : undefined);
      window.notify = () => notify([question, { ...question, questionId: "quiet", notifyOnCreate: false },
        { ...question, questionId: "closed", status: "answered" }]);
      useNotificationActions(location.origin, {
        sidebarChats: [other, owner], activityOwners: [other, owner], agentQuestions: [question],
        openQuestionReview: (chat, id) => window.opened.push([chat.id, id]),
        upsertAgentQuestion: q => window.shown.push(q.questionId), showChat: () => window.shown.push("show"),
        setError: message => { throw new Error(message); }, actionErrorMessage: (_, cause) => cause.message,
      });
      return null;
    }
    render(<Harness/>);
    window.openToast = (questionId, chatId, action = "open") =>
      emit("vrcforge-agent-question-notification-action", { questionId, chatId, action });
  `, async page => {
    await page.evaluate(() => { window.notify(); window.notify(); });
    await page.waitForFunction(() => localStorage.getItem("vrcforge.agent-question.notifications.v1") === '["q"]');
    await page.evaluate(async () => {
      window.notify();
      await window.openToast("q", "owner", "approve");
      await window.openToast("q", "visible");
      await window.openToast("q", "owner");
      await window.openToast("restored", "missing");
      await window.openToast("orphan", "missing");
    });
    await page.waitForFunction(() => window.shown.includes("show"));
    const {calls, opened, shown} = await page.evaluate(() => ({
      calls: window.calls, opened: window.opened, shown: window.shown,
    }));
    assert.deepEqual(calls.map(c => c.command), [
      "show_agent_question_notification", "fetch_agent_questions", "fetch_agent_questions",
    ]);
    assert.deepEqual(calls[0].request, {
      chatId: "owner", questionId: "q", title: "Original chat", body: "Choose clothing", silent: true,
    });
    assert.deepEqual(opened, [["owner", "q"], ["owner", "restored"]]);
    assert.deepEqual(shown, ["q", "q", "restored", "orphan", "show"]);
  });
});

test("question answer ownership follows the question, falling back to its loaded chat", async () => {
  await deliveryPage(`
    import { createQuestionAnswerActions } from "./src/features/chat/turns/answer-question";
    const owner = { id: "owner", sessionId: "owner-session", projectPath: "project" };
    const saved = window.saved = [];
    const questions = {
      known: { questionId: "known", sessionId: "question-session", projectRoot: "original", status: "pending" },
      fallback: { questionId: "fallback", status: "pending" },
    };
    const actions = createQuestionAnswerActions({
      endpoint: location.origin, getQuestion: id => questions[id], loadOwner: async () => owner,
      inFlight: new Set(), activateChat() {}, updateQuestion: q => questions[q.questionId] = q,
      persistAnswer: (id, item) => saved.push([id, item.questionId, item.type, item.text]),
      refreshContinuations() {}, reportFailure: error => error.message,
    });
    window.submit = id => actions.submitFromComposer(id, "Use the original");
  `, async page => {
    const requests = [];
    await page.route("**/api/app/agent/questions/*/answer", route => {
      const request = route.request();
      const questionId = new URL(request.url()).pathname.split("/").at(-2);
      const body = request.postDataJSON();
      requests.push([request.method(), questionId, body.sessionId, body.projectRoot, body.answerAction]);
      return route.fulfill({ json: { ok: true, question: { questionId, status: "answered", answer: body.answer } } });
    });
    assert.deepEqual(await page.evaluate(() => Promise.all([
      window.submit("known"), window.submit("known"), window.submit("fallback"),
    ])), [true, false, true]);
    assert.deepEqual(requests.sort(), [
      ["POST", "fallback", "owner-session", "project", "custom"],
      ["POST", "known", "question-session", "original", "custom"],
    ]);
    assert.deepEqual(await page.evaluate(() => window.saved.sort()), ["fallback", "known"].map(id =>
      ["owner", id, "question_answer", "Use the original"]));
  });
});

test("production notification helpers suppress delivered and concurrent deliveries", async () => {
  const delivered = new Set();
  const inflight = new Set();
  assert.equal(module.shouldStartAgentQuestionNotification("q-1", delivered, inflight), true);
  inflight.add("q-1");
  assert.equal(module.shouldStartAgentQuestionNotification("q-1", delivered, inflight), false);
  assert.equal(module.normalizeAgentQuestionNotificationBody("line one\nline two\t"), "line one line two");
  assert.equal(module.normalizeAgentQuestionNotificationBody("x".repeat(1000)).length, 512);
  assert.equal(module.shouldSilenceNativeNotification(true), true);
  assert.equal(module.shouldSilenceNativeNotification(false), false);
  assert.equal(module.shouldRetainAgentQuestionNotificationAfterSound(true), true);
  assert.equal(module.shouldRetainAgentQuestionNotificationAfterSound(false), false);
  inflight.delete("q-1");
  module.markAgentQuestionNotificationDelivered("q-1", delivered);
  assert.equal(module.shouldStartAgentQuestionNotification("q-1", delivered, inflight), false);
});

test("question sound gate requires server blocking authority and an agent association", async () => {
  const ordinary = { questionId: "q-ordinary", sourceTool: "call_user", sessionId: "s1", status: "pending" };
  assert.equal(module.isBlockingAgentQuestion(ordinary), false);
  assert.equal(module.isBlockingAgentQuestion({ ...ordinary, needsUserAction: true }), true);
  assert.equal(module.isBlockingAgentQuestion({ ...ordinary, needsUserAction: true, sessionId: "" }), false);
  assert.equal(module.isBlockingAgentQuestion({ ...ordinary, needsUserAction: true, status: "answered" }), false);
  assert.equal(module.isBlockingAgentQuestion({ ...ordinary, runtimeContinuation: { status: "blocked" } }), false);
});

