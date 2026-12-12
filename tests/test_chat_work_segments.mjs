import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { resolve } from "node:path";
import { build } from "esbuild";
const bundle = await build({ entryPoints: ["src/lib/chat-timeline-presentation.ts"],
  bundle: true, write: false, platform: "node", format: "esm" });
const {
  buildRuntimeStepResultQueues,
  buildTimelinePresentation,
  hasDurableExecutionEvents,
  timelineInvocationDisplayLabel,
} = await import("data:text/javascript;base64," + Buffer.from(bundle.outputFiles[0].contents).toString("base64"));

const source = await readFile(resolve(import.meta.dirname, "..", "src", "components", "chat", "conversation-timeline.tsx"), "utf8");
const detail = await readFile(resolve(import.meta.dirname, "../src/components/chat/chat-tool-detail.tsx"), "utf8");
const helper = await readFile(resolve(import.meta.dirname, "..", "src", "lib", "chat-timeline-presentation.ts"), "utf8");
assert.match(source, /buildTimelinePresentation/);
assert.match(helper, /materializeInvocations/);
assert.match(helper, /invocationIdentity/, "call and result must merge into one invocation row");
assert.match(source, /data-agent-turn-process-group/, "one turn-level process fold owns the intermediate work");
assert.match(source, /turnProcessDisplayTitle/, "the process fold exposes a concrete duration title");
assert.match(source, /forceOpen=\{Boolean\(options\.live\)\}/, "live work stays expanded while completed work starts folded");
assert.match(source, /renderFinalAssistantRow/, "the final assistant summary remains outside the process fold");
assert.match(helper, /timestamp/);
assert.match(helper, /tool_call|tool_result|file_edit|command|subagent/);
assert.match(helper, /function interleavedTimelineEntries\(/, "assistant updates and work batches share one ordered presentation");
assert.match(source, /renderDirectTimelineInvocation/, "single invocations must not hide behind a generic semantic batch");
assert.match(source, /compactExecution = icon === "shell" \|\| icon === "skill"/, "all command and tool rows use compact execution presentation");
assert.match(source, /<span className="min-w-0 truncate text-chat-detail" data-app-tooltip=\{title\}>\{title\}<\/span>/, "collapsed invocation rows expose the actual invocation title");
assert.match(source, /<span className="min-w-0 truncate text-chat-detail" data-agent-tool-group-title>\{title\}<\/span>/,
  "collapsed work summaries use the shared proportional text style");
assert.doesNotMatch(source, /<span className=\{cn\("min-w-0 truncate text-xs", icon === "shell" \? "font-mono"/,
  "collapsed command summaries must not use a code font");
assert.match(detail, /max-h-\[208px\] overflow-auto[^"]*font-mono/, "expanded invocation output remains monospaced");
assert.match(source, /group-hover\/run:opacity-100 group-focus-visible\/run:opacity-100/, "invocation chevrons stay hidden until hover or keyboard focus");
assert.match(source, /processHeader/, "the turn process header has a dedicated compact presentation");
assert.match(source, /processHeader \?/, "the process header keeps its chevron adjacent to the elapsed title");
assert.match(detail, /invocation\.label[\s\S]*status/, "expanded invocation details retain the real label and status");
assert.doesNotMatch(source, /statusLabel\}\<\/div\>\{children\}/, "expanded execution details do not repeat the aggregate status");
assert.match(source, /rows\.unshift\(group\)/, "one turn owns one outer process fold ahead of collapsed messages");
assert.match(source, /!compactExecution \|\| showCompactStatus \? <span[\s\S]*statusLabel/, "failed tools expose a short status while other compact execution rows stay compact");
assert.match(source, /showCompactStatus=\{showToolFailure\}/, "only failed tool rows expose the short collapsed-row status");
assert.doesNotMatch(source, /showStatus=\{(?:failed|processFailed)\}/, "aggregate tool/process rows do not promote an intermediate failure to the turn summary");
assert.match(source, /invocation\.kind === "process"/, "safe planner commentary must render directly even when adjacent");
assert.match(source, /data-agent-timeline-invocation="process"/, "non-CoT planner commentary owns a visible timeline row");
assert.match(source, /<ChatMarkdown text=\{commentary\}/, "safe planner commentary must retain its complete projected text");
assert.match(source, /const processRows: ReactNode\[\] = \[\]/, "one Agent turn owns one outer process group");
assert.match(source, /processRows\.push\(renderDirectTimelineInvocation/, "tool rows stay in their original timeline order inside the process fold");
assert.match(source, /processRows\.push\([\s\S]*ChatMarkdown/, "public progress rows stay in the process fold");
assert.match(source, /showStatus/, "the process fold keeps an internal status contract");
assert.match(source, /processInvocations/, "the process title is based on actual invocations rather than event wording");
assert.doesNotMatch(source, /<time|toLocaleTimeString/, "expanded invocation rows must not repeat timestamps");

const timeline = [
  { id: "plan-1", sequence: 9, timestamp: "2026-08-14T00:00:01.000Z", kind: "planner", payload: { label: "Working", summary: "first safe update" } },
  { id: "call-a", sequence: 8, timestamp: "2026-08-14T00:00:02.000Z", kind: "tool_call", payload: { actionId: "action-a", tool: "vrcforge_list_directory", status: "started" } },
  { id: "result-a", sequence: 7, timestamp: "2026-08-14T00:00:03.000Z", kind: "tool_result", payload: { actionId: "action-a", tool: "vrcforge_list_directory", status: "ok", summary: "listed" } },
  { id: "plan-2", sequence: 6, timestamp: "2026-08-14T00:00:04.000Z", kind: "planner", payload: { label: "Working", summary: "second safe update" } },
  { id: "call-b", sequence: 5, timestamp: "2026-08-14T00:00:05.000Z", kind: "tool_call", payload: { actionId: "action-b", tool: "vrcforge_find_files", status: "started" } },
  { id: "result-b", sequence: 4, timestamp: "2026-08-14T00:00:06.000Z", kind: "tool_result", payload: { actionId: "action-b", tool: "vrcforge_find_files", status: "ok", summary: "found" } },
  { id: "command-c", sequence: 3, timestamp: "2026-08-14T00:00:07.000Z", kind: "command", payload: { actionId: "action-c", label: "rg -n pattern", status: "ok" } },
  { id: "call-d", sequence: 3, timestamp: "2026-08-14T00:00:08.000Z", kind: "tool_call", payload: { actionId: "action-d", tool: "vrcforge_read_text_file", status: "started" } },
  { id: "result-d", sequence: 3, timestamp: "2026-08-14T00:00:08.500Z", kind: "tool_result", payload: { actionId: "action-d", tool: "vrcforge_read_text_file", status: "ok" } },
  { id: "assistant", sequence: 2, timestamp: "2026-08-14T00:00:09.000Z", kind: "assistant", payload: { summary: "final answer", status: "done" } },
  // A repeated live event with the same id must never become another row.
  { id: "call-a", sequence: 1, timestamp: "2026-08-14T00:00:02.000Z", kind: "tool_call", payload: { actionId: "action-a", tool: "vrcforge_list_directory", status: "started" } },
];
const presentation = buildTimelinePresentation(timeline, 42);
assert.equal(presentation.elapsedSeconds, 42, "the whole Agent turn owns one elapsed value");
assert.deepEqual(presentation.entries.map((entry) => entry.type === "batch" ? entry.kind : entry.type), ["process", "tool", "process", "tool", "command", "tool", "assistant"], "every intervening status segment splits semantic batches so the visible rows retain chronology");
const toolBatches = presentation.entries.filter((entry) => entry.type === "batch" && entry.kind === "tool");
assert.deepEqual(toolBatches.map((batch) => batch.invocations.map((entry) => entry.actionId)), [["action-a"], ["action-b"], ["action-d"]], "every safe update splits tool batches at its real occurrence");
assert.deepEqual(toolBatches.map((batch) => batch.invocations.map((entry) => entry.status)), [["ok"], ["ok"], ["ok"]], "call/result pairs merge into one terminal invocation each");
assert.equal(presentation.entries.filter((entry) => entry.type === "assistant").length, 1);

const interleavedAssistantTimeline = buildTimelinePresentation([
  { id: "public-1", sequence: 0, timestamp: "2026-08-14T00:02:00.000Z", kind: "assistant", payload: { summary: "public progress 1", status: "progress" } },
  { id: "call-1", sequence: 1, timestamp: "2026-08-14T00:02:01.000Z", kind: "tool_call", payload: { actionId: "interleaved-1", tool: "vrcforge_list_directory", status: "started" } },
  { id: "result-1", sequence: 2, timestamp: "2026-08-14T00:02:02.000Z", kind: "tool_result", payload: { actionId: "interleaved-1", tool: "vrcforge_list_directory", status: "ok", summary: "listed" } },
  { id: "public-2", sequence: 3, timestamp: "2026-08-14T00:02:03.000Z", kind: "assistant", payload: { summary: "public progress 2", status: "progress" } },
  { id: "call-2", sequence: 4, timestamp: "2026-08-14T00:02:04.000Z", kind: "tool_call", payload: { actionId: "interleaved-2", tool: "vrcforge_find_files", status: "started" } },
  { id: "result-2", sequence: 5, timestamp: "2026-08-14T00:02:05.000Z", kind: "tool_result", payload: { actionId: "interleaved-2", tool: "vrcforge_find_files", status: "ok", summary: "found" } },
  { id: "public-final", sequence: 6, timestamp: "2026-08-14T00:02:06.000Z", kind: "assistant", payload: { summary: "final summary", status: "done" } },
]);
assert.deepEqual(
  interleavedAssistantTimeline.entries.map((entry) => entry.type === "batch" ? entry.kind : `${entry.type}:${entry.text}`),
  ["assistant:public progress 1", "tool", "assistant:public progress 2", "tool", "assistant:final summary"],
  "all public assistant updates must remain in their original timeline order",
);
const assistantBranch = source.slice(source.indexOf('if (entry.type === "assistant")'), source.indexOf("for (const invocation", source.indexOf('if (entry.type === "assistant")')));
assert.match(assistantBranch, /processRows\.push/, "a public progress update must remain inside the process fold before the final summary");
assert.equal(hasDurableExecutionEvents(timeline), true);
assert.equal(hasDurableExecutionEvents(timeline.filter((event) => ["planner", "assistant"].includes(event.kind))), false);
assert.equal(timelineInvocationDisplayLabel("vrcforge_list_directory"), "list_directory");
assert.equal(timelineInvocationDisplayLabel("vrcforge_delegate_subagent"), "delegate_subagent");
assert.equal(timelineInvocationDisplayLabel("vrcforge_progress_update"), "progress_update");
assert.equal(timelineInvocationDisplayLabel("vrcforge_ask_user"), "ask_user");
assert.equal(timelineInvocationDisplayLabel("vrcforge_execute_shell"), "execute_shell");
assert.equal(timelineInvocationDisplayLabel("vrcforge_shell_process"), "shell_process");
assert.equal(timelineInvocationDisplayLabel("vrcforge_inspect_chat_attachment"), "inspect_chat_attachment");
assert.equal(timelineInvocationDisplayLabel("vrcforge_vision_audit"), "vision_audit");
assert.equal(timelineInvocationDisplayLabel("vrcforge_unity_status"), "unity_status", "Unity-specific tools use the explicit unity_ capability namespace");
assert.equal(timelineInvocationDisplayLabel("vrcforge_scan_materials"), "unity_scan_materials", "Unity tools without a legacy unity_ segment still receive the capability namespace");

const repeatedAction = buildTimelinePresentation([
  { id: "repeat-call-1", sequence: 0, timestamp: "2026-08-14T00:01:00.000Z", kind: "tool_call", payload: { actionId: "same-action", tool: "vrcforge_read_text_file", status: "started" } },
  { id: "repeat-result-1", sequence: 1, timestamp: "2026-08-14T00:01:01.000Z", kind: "tool_result", payload: { actionId: "same-action", tool: "vrcforge_read_text_file", status: "ok", summary: "first" } },
  { id: "other-call", sequence: 2, timestamp: "2026-08-14T00:01:02.000Z", kind: "tool_call", payload: { actionId: "other-action", tool: "vrcforge_find_files", status: "started" } },
  { id: "other-result", sequence: 3, timestamp: "2026-08-14T00:01:03.000Z", kind: "tool_result", payload: { actionId: "other-action", tool: "vrcforge_find_files", status: "ok", summary: "other" } },
  { id: "repeat-call-2", sequence: 4, timestamp: "2026-08-14T00:01:04.000Z", kind: "tool_call", payload: { actionId: "same-action", tool: "vrcforge_read_text_file", status: "started" } },
  { id: "repeat-result-2", sequence: 5, timestamp: "2026-08-14T00:01:05.000Z", kind: "tool_result", payload: { actionId: "same-action", tool: "vrcforge_read_text_file", status: "ok", summary: "second" } },
]);
const repeatedInvocations = repeatedAction.entries.flatMap((entry) => entry.type === "batch" ? entry.invocations : []);
assert.deepEqual(repeatedInvocations.map((entry) => entry.actionId), ["same-action", "other-action", "same-action"], "A -> B -> A remains three chronological invocations");
assert.deepEqual(repeatedInvocations.map((entry) => entry.summary), ["first", "other", "second"], "repeated action ids must not collapse into the last result");

const tailMarker = "TAIL_MARKER_AFTER_1000";
const resultQueues = buildRuntimeStepResultQueues([
  { actionId: "same-action", result: { text: "x".repeat(1200) + tailMarker } },
  { actionId: "other-action", result: { text: "other" } },
  { actionId: "same-action", result: { text: "second-result" } },
]);
assert.equal(resultQueues.get("same-action")?.length, 2, "reused action ids retain one full result per occurrence");
assert.match(resultQueues.get("same-action")?.shift()?.text || "", new RegExp(`${tailMarker}$`), "the expanded result keeps content beyond the safe 1000-character timeline summary");
assert.equal(resultQueues.get("same-action")?.shift()?.text, "second-result", "reused action results are consumed in chronological order");
const directAnswer = buildTimelinePresentation([
  { id: "answer-only", sequence: 0, timestamp: "2026-08-14T00:00:09.000Z", kind: "assistant", payload: { summary: "short answer" } },
], 0.2);
assert.equal(directAnswer.elapsedSeconds, undefined, "a direct answer must not add a noisy Handled in 0s marker");

const completedTransportTimeline = buildTimelinePresentation([
  { id: "phase-preparing", sequence: 0, timestamp: "2026-08-14T00:00:00.000Z", kind: "phase", payload: { phase: "preparing", label: "preparing" } },
  { id: "phase-waiting", sequence: 1, timestamp: "2026-08-14T00:00:01.000Z", kind: "phase", payload: { phase: "waiting_for_model", label: "waiting for model" } },
  { id: "phase-receiving", sequence: 2, timestamp: "2026-08-14T00:00:02.000Z", kind: "phase", payload: { phase: "receiving_response", label: "receiving response" } },
  { id: "phase-verifying", sequence: 3, timestamp: "2026-08-14T00:00:03.000Z", kind: "phase", payload: { phase: "verifying", label: "verifying" } },
  { id: "phase-answer", sequence: 4, timestamp: "2026-08-14T00:00:04.000Z", kind: "assistant", payload: { summary: "clean final answer", status: "done" } },
], 12);
assert.deepEqual(
  completedTransportTimeline.entries.map((entry) => entry.type),
  ["assistant"],
  "completed transport phases stay out of the durable Agent dialogue",
);
assert.equal(completedTransportTimeline.entries[0].text, "clean final answer");
assert.equal(completedTransportTimeline.elapsedSeconds, undefined, "transport phases alone are not a work segment");
console.log("chat work segments contract: ok");
