import assert from "node:assert/strict";
import Module from "node:module";
import { build } from "esbuild";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";

const bundle = await build({
  stdin: { resolveDir: process.cwd(), contents: `
    export * from "./src/lib/subagent-state";
    export { subAgentLifecycleItems } from "./src/lib/chat-timeline-presentation";
    export * from "./src/app/flows/use-sub-agent-delivery";
  ` },
  bundle: true, platform: "node", format: "cjs", write: false, external: ["react"],
  plugins: [{ name: "child-api", setup(api) {
    api.onResolve({ filter: /^(react-i18next|\.\.\/\.\.\/lib\/api)$/ }, ({path}) => ({ path, namespace: "fixture" }));
    api.onLoad({ filter: /.*/, namespace: "fixture" }, () => ({ contents: `
      export const useTranslation = () => ({ t: key => key });
      export const fetchSubAgent = (...args) => globalThis.readDetail(...args);
      export const acknowledgeSubAgentHandoff = (...args) => globalThis.acknowledge(...args);
    ` }));
  } }],
});
const fixture = new Module("child-list");
fixture.paths = Module._nodeModulePaths(process.cwd());
fixture._compile(bundle.outputFiles[0].text, "child-list.cjs");
const { updateSubAgentList, reconcileSubAgentList, reconcileSelectedSubAgent, useSubAgentDelivery } = fixture.exports;
const row = { id: "child", parentChatId: "parent", childSessionId: "thread", status: "completed",
  revision: 7, resultAvailable: true, mergeDecision: "adopted", handoffStatus: "adopted", events: [] };
const detail = { ...row, result: { finalReport: "Full answer", rawResult: { model: "actual", steps: [{ result: { evidence: "detail only" } }] } } };
const list = updateSubAgentList(null, detail);
assert.equal(list.tasks[0].result, undefined, "single-task reads must not promote results into the global list");
assert.equal(list.tasks[0].reportedModel, "actual");
assert.equal(fixture.exports.subAgentLifecycleItems(list.tasks[0], "child")[0].event.payload.subagentReportedModel, "actual");
assert.equal(reconcileSubAgentList(list, { ...list, tasks: [detail] }).tasks[0].result, undefined);
assert.equal(reconcileSelectedSubAgent(detail, [row]).result, detail.result);
assert.equal(reconcileSelectedSubAgent(detail, [{ ...row, revision: 6, status: "running" }]).status, "completed");

let chat = { id: "parent", items: [] }, reads = 0, saves = 0, deliver, failSave = false;
const acknowledgements = [];
globalThis.acknowledge = async (_, id, revision) => {
  acknowledgements.push({ id, revision });
  return { task: { id, revision: revision + 1, handoffStatus: "materialized" } };
};
globalThis.readDetail = async () => { reads++; return { task: detail }; };
function Harness() {
  deliver = useSubAgentDelivery("local", () => true, {
    getChatById: () => chat, loadChatOwner: async () => chat, readReleasedChatItems: async () => [],
    updateChat: (_, change) => { const old = chat; chat = change(chat); return old !== chat; },
    touchChat: value => value, persistChatsNow: async () => {
      saves++;
      if (failSave) throw new Error("save failed");
    },
  });
  return null;
}
renderToStaticMarkup(createElement(Harness));
const apply = () => assert.fail("should not acknowledge an adopted or missing task");
await deliver([row], apply);
assert.equal(chat.items.find(item => item.type === "subagent").task.result.finalReport, "Full answer");
await deliver([row], apply);
assert.equal(reads, 1, "retained adoption needs no detail request");
assert.equal(saves, 1);
chat.items = [{ id: "subagent-child", type: "subagent", task: row }];
await deliver([row], apply);
assert.equal(chat.items.find(item => item.type === "subagent").task.result.finalReport, "Full answer");
assert.equal(reads, 2);
chat.items = [];
globalThis.readDetail = async () => { throw new Error("offline"); };
assert.ok(await deliver([row], apply), "failed detail must request retry");
assert.equal(chat.items.length, 0, "do not save a summary as the adopted answer");
failSave = true;
assert.ok(await deliver([detail], apply));
const beforeRetry = saves;
failSave = false;
await deliver([row], apply);
assert.equal(saves, beforeRetry + 1, "retry a rejected save even when the adopted answer is already in memory");
chat = undefined;
const pending = { ...row, status: "paused", mergeDecision: "", parentContinuationStatus: "interrupted",
  handoffStatus: "handoff_pending" };
assert.equal(await deliver([pending], apply), "owner", "an unavailable owner must remain retryable");
chat = { id: "parent", items: [] };
failSave = true;
assert.equal(await deliver([pending], apply), "delivery");
assert.deepEqual(acknowledgements, [], "an unavailable owner or failed save must not be acknowledged");
failSave = false;
let delivered;
await deliver([pending], task => { delivered = task; });
assert.deepEqual(acknowledgements, [{ id: row.id, revision: row.revision }]);
assert.equal(delivered.handoffStatus, "materialized");
assert.equal(chat.items.length, 1, "one lifecycle event survives save retry");
delete globalThis.readDetail;
delete globalThis.acknowledge;
