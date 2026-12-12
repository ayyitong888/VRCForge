import assert from "node:assert/strict";
import { build } from "esbuild";

const bundle = await build({ entryPoints: ["src/components/chat/agent-timeline-steps.ts"],
  bundle: true, write: false, platform: "node", format: "esm" });
const stepsModule = await import("data:text/javascript;base64," + Buffer.from(bundle.outputFiles[0].contents).toString("base64"));

const steps = [
  { index: 0, kind: "tool", tool: "current", historical: false },
  { index: 1, kind: "tool", tool: "replayed", historical: true },
  { index: 2, kind: "assistant", text: "current reply" },
];
const normalized = stepsModule.normalizeAgentSteps(steps);
assert.deepEqual(normalized.map(({ step }) => step.tool || step.kind), ["current", "assistant"]);
assert.equal(normalized.some(({ step }) => step.historical === true), false);
const indexed = stepsModule.normalizeAgentSteps([
  { index: 3, kind: "tool", tool: "later" },
  { index: 1, kind: "tool", tool: "first" },
  { index: 1, kind: "tool", tool: "stable tie" },
  { kind: "tool", tool: "unindexed" },
]);
assert.deepEqual(indexed.map(({ step }) => step.tool), ["first", "stable tie", "later", "unindexed"]);
assert.equal(stepsModule.normalizeAgentStepKind("assistant"), "assistant");
assert.equal(stepsModule.normalizeAgentStepKind("unknown", "shell_exec"), "shell");
assert.equal(stepsModule.isStepKindError("tool_error"), true);
console.log("historical step projection behavior passed");
