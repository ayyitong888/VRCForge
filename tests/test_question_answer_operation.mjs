import assert from "node:assert/strict";
import { build } from "esbuild";

const root = process.cwd();
const bundle = await build({
  stdin: {
    resolveDir: root,
    sourcefile: "question-answer-operation-entry.mjs",
    contents: 'export { createQuestionAnswerActions } from "./src/features/chat/turns/answer-question"; export { questionAnswerHistory } from "./src/features/chat/turns/question-answer-history";',
  },
  bundle: true,
  format: "esm",
  platform: "node",
  write: false,
  plugins: [{
    name: "question-answer-operation-fixtures",
    setup(builder) {
      builder.onResolve({ filter: /lib\/api$/ }, () => ({ path: "api", namespace: "fixture" }));
      builder.onLoad({ filter: /.*/, namespace: "fixture" }, () => ({
        loader: "js",
        contents: `
          globalThis.answerCalls ||= [];
          globalThis.answerRespond ||= async () => ({ question: { questionId: "q-answer", status: "answered" } });
          export async function answerAgentQuestion(endpoint, questionId, payload) {
            globalThis.answerCalls.push({ endpoint, questionId, payload });
            return globalThis.answerRespond(endpoint, questionId, payload);
          }`,
      }));
    },
  }],
});
globalThis.answerCalls = [];
globalThis.answerRespond = async () => ({ question: { questionId: "q-answer", status: "answered" } });
const moduleUrl = `data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].contents).toString("base64")}`;
const { createQuestionAnswerActions, questionAnswerHistory } = await import(moduleUrl);

const question = {
  questionId: "q-answer", status: "pending", questionFeedbackRevision: 3,
  sessionId: "session-a", projectRoot: "D:/project/a",
};
const owner = { id: "chat-a", sessionId: "session-a", projectPath: "D:/project/a", items: [
  { type: "user", id: "origin", clientTurnId: "origin" },
] };
question.originClientTurnId = "origin";
const other = { ...owner, id: "chat-b", items: [] };
const saves = [];
const history = questionAnswerHistory({
  sidebarChats: [other, owner],
  readContextChat: async id => id === owner.id ? owner : other,
  loadChatOwner: async () => assert.fail("a shared session must be disambiguated by the source turn"),
  updateChat: (id, change) => { assert.equal(id, owner.id); Object.assign(owner, change(owner)); },
  persistChatsNow: async id => { saves.push(id); },
  reportChatSaveError: assert.fail,
});
const questions = new Map([[question.questionId, question]]);
const inFlight = new Set();
let resolveAnswer;
globalThis.answerRespond = async () => { throw new Error("temporary answer failure"); };
let loadedQuestion;
let accepted;
const persisted = [];
let activated = 0;
let reportCount = 0;
const actions = createQuestionAnswerActions({
  endpoint: "http://runtime.test",
  getQuestion: (id) => questions.get(id),
  inFlight,
  loadOwner: async (value) => { loadedQuestion = value; return history.loadQuestionOwner(value); },
  updateQuestion: (value) => { questions.set(value.questionId, value); accepted = value; },
  persistAnswer: (chatId, item) => { persisted.push({ chatId, item }); history.persistQuestionAnswer(chatId, item); },
  refreshContinuations: () => {},
  activateChat: () => { activated += 1; },
  unavailableMessage: () => "Question is unavailable",
  reportFailure: (cause) => { reportCount += 1; return cause instanceof Error ? cause.message : String(cause); },
});

const attachment = { id: "img", name: "evidence.png", size: 3, type: "image/png", dataUrl: "data:image/png;base64,AA==" };
await assert.rejects(actions.answerFromCard(question.questionId, { answerAction: "custom" }, "custom answer"), /temporary answer failure/);
assert.equal(inFlight.size, 0, "a rejected answer releases its slot for an explicit retry");
assert.equal(reportCount, 1, "the shared owner retains the existing translated error presentation callback");
globalThis.answerRespond = () => new Promise((resolve) => { resolveAnswer = resolve; });
const first = actions.submitFromComposer(question.questionId, "custom answer", [attachment]);
await assert.rejects(actions.answerFromCard(question.questionId, { answerAction: "custom" }, "custom answer"), /Question is unavailable/);
const duplicate = actions.submitFromComposer(question.questionId, "custom answer", [attachment]);
assert.equal(await actions.submitFromComposer(question.questionId, "different unsent draft", [attachment]), false,
  "a different composer draft is not reported as sent while another answer is in flight");
await new Promise((resolve) => setTimeout(resolve, 0));
assert.equal(globalThis.answerCalls.length, 2, "the retry starts only one second POST while duplicates are rejected");
assert.equal(globalThis.answerCalls[1].payload.sessionId, "session-a");
assert.equal(globalThis.answerCalls[1].payload.projectRoot, "D:/project/a");
assert.equal(globalThis.answerCalls[1].payload.answer, "custom answer");
assert.equal(globalThis.answerCalls[1].payload.answerAction, "custom");
assert.equal(globalThis.answerCalls[1].payload.selectedOptionId, undefined, "free text cannot select a business choice");
assert.deepEqual(globalThis.answerCalls[1].payload.attachments, [{
  id: "img", name: "evidence.png", size: 3, type: "image/png", dataUrl: "data:image/png;base64,AA==",
  text: undefined, payloadKind: "data_url", payloadHash: undefined, truncated: false, error: "",
}], "the production attachment serializer preserves the actual data URL and metadata");
resolveAnswer({
  question: { questionId: "q-answer", status: "answered", answer: "custom answer",
    runtimeContinuation: { status: "queued", clientTurnId: "question-continuation" } },
  runtimeContinuation: { status: "running", turnId: "turn-answer", sessionId: "session-a" },
});
assert.equal(await first, true);
assert.equal(await duplicate, false, "a duplicate UI path is not falsely reported as its distinct unsent answer");
assert.equal(loadedQuestion, question);
assert.equal(accepted.status, "answered");
assert.equal(accepted.runtimeContinuation.status, "running");
assert.equal(accepted.runtimeContinuation.turnId, "turn-answer");
assert.equal(accepted.runtimeContinuation.clientTurnId, "question-continuation",
  "continuation fields on both the question and top-level receipt are retained");
assert.equal(persisted[0].chatId, owner.id, "the response belongs to the resolved source chat");
assert.equal(persisted[0].item.text, "custom answer");
assert.deepEqual(saves, ["chat-a"]);
history.persistQuestionAnswer(owner.id, persisted[0].item);
assert.equal(owner.items.filter(item => item.type === "question_answer").length, 1);
assert.deepEqual(other.items, [], "another chat on the same session never inherits the answer");
assert.equal(inFlight.size, 0, "the answer slot is released after the receipt");
assert.ok(activated > 0, "submitting from the question card activates chat");

assert.equal(await actions.submitFromComposer(question.questionId, "again"), false, "an already-ended question cannot be sent again");
assert.equal(globalThis.answerCalls.length, 2);
globalThis.answerRespond = async () => ({ question: {
  questionId: "q-later", status: "answered", selectedOptionId: "later", resolution: "later",
} });
const laterQuestion = { ...question, questionId: "q-later" };
questions.set(laterQuestion.questionId, laterQuestion);
await actions.answerFromCard(laterQuestion.questionId, { answerAction: "option", selectedOptionId: "later" }, "Later");
assert.equal(globalThis.answerCalls[2].payload.answerAction, "option");
assert.equal(globalThis.answerCalls[2].payload.selectedOptionId, "later");
assert.equal(globalThis.answerCalls[2].payload.answer, "Later");
assert.equal(accepted.resolution, "later", "the owner keeps Later distinct from pass or fail");
const visualQuestion = { ...question, questionId: "q-visual", kind: "visual_checkpoint", question: "Review the avatar.",
  options: [{ id: "request-adjustment", label: "Needs changes", resolution: "fail" }] };
questions.set(visualQuestion.questionId, visualQuestion);
globalThis.answerRespond = () => ({ question: { questionId: "q-visual", kind: "visual_checkpoint", status: "answered",
  question: "Review the avatar.", answer: "Needs changes\\n\\nThe ankle needs another check.", selectedOptionId: "request-adjustment", resolution: "fail" } });
await actions.answerFromCard("q-visual", { answerAction: "option", selectedOptionId: "request-adjustment" }, "The ankle needs another check.");
assert.equal(persisted.at(-1).item.text, "The ankle needs another check.",
  "visual rejection receipts preserve only the user's typed feedback in the user message");
assert.equal(persisted.at(-1).item.question, "Review the avatar.", "the review prompt remains structured for history");
assert.equal(persisted.at(-1).item.questionKind, "visual_checkpoint");
console.log("question answer operation: source session, duplicate admission, attachments, and ended-question guard passed");
