import assert from "node:assert/strict";
import Module from "node:module";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";

const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import React from "react";
    import { renderToStaticMarkup } from "react-dom/server";
    import { ConversationCard } from "./src/components/chat/conversation-card";
    import { SubAgentConversation, subAgentConversationCopyItem } from "./src/components/subagents/sub-agent-conversation";
    import { conversationItemText } from "./src/lib/conversation-utils";
    import { mergeConversationTimelineItems, projectRuntimeResponseForDisplay } from "./src/lib/chat-timeline-presentation";
    const plan = { planner: "llm", reply: "", summary: "", nextStep: "waiting_for_tool", reason: "sub_agent_pending" };
    const card = (nextPlan) => renderToStaticMarkup(<ConversationCard item={{
      id: "parent", type: "agent", response: { plan: nextPlan },
    }} />);
    export const childWait = card(plan);
    const event = (id, phase, status, summary, messageId) => ({ id: String(id), sequence: id, timestamp: "2026-01-01T00:00:00Z",
      kind: "assistant", payload: { phase, status, summary, messageId } });
    const commentary = event(1, "commentary", "running", "Waiting for Unity to reload.");
    const wait = event(2, "final_answer", "waiting_for_tool", "internal process polling instruction");
    export const shellWait = ["item", "response"].map(source => {
      const item = { id: "parent", type: "agent",
        timeline: source === "item" ? [commentary] : [],
        response: { plan: { nextStep: "waiting_for_tool", reply: wait.payload.summary, summary: "internal shell summary",
          completionGate: { status: "running", reason: "action_not_terminal" } },
          timeline: source === "response" ? [commentary] : [] } };
      const merged = mergeConversationTimelineItems([item])[0];
      return { card: renderToStaticMarkup(<ConversationCard item={merged} />),
        events: projectRuntimeResponseForDisplay(merged.response, key => key).timeline };
    });
    export const humanWait = card({ ...plan, reply: "Which avatar should I inspect?", nextStep: "needs_user_action", reason: "question_pending", businessStatus: { code: "question_pending", message: "Which avatar should I inspect?" } });
    export const restoredQuestion = renderToStaticMarkup(<ConversationCard item={{
      id: "restored", type: "agent", response: { status: "blocked", continuationSource: "foreground_interrupted",
        plan: { ...plan, nextStep: "needs_user_action", reply: "unproven legacy reply", businessStatus: { code: "question_pending", message: "Choose an avatar" }, taskCompletion: {status:"waiting_user"} } },
    }} />);
    export const paused = renderToStaticMarkup(<SubAgentConversation endpoint="" turns={[{
      id: "child", childSessionId: "session", status: "paused", reason: "model_turn_budget_exhausted",
      task: "Inspect project", summary: "Short preview", canResume: true, result: {
        summaryText: "Verified two bindings. Check remaining outfit.",
        remainingTask: "Inspect the second renderer.",
        finalReport: "Verified two bindings. Check remaining outfit." + String.fromCharCode(10)
          + "Tool evidence excerpts (quoted tool data): " + JSON.stringify({ jsonPointer: "/internal" }),
        rawResult: { sessionId: "session", clientTurnId: "child", turnId: "run-child",
          plan: { planner: "llm", reply: "Old planner reply", summary: "" },
          timeline: [event(1, "commentary", "running", "Checking the bindings"),
            event(2, "final_answer", "completed", "Old planner reply")],
        },
      },
    }]} />);
    const legacyReply = "The folder contains five textures." + String.fromCharCode(10, 10)
      + "（已暂停：达到本轮显式配置的 4 次模型轮次上限，任务尚未完成。已有进展和会话记录已保留；可在当前聊天发送“继续”接着处理。）";
    export const legacyBudget = renderToStaticMarkup(<SubAgentConversation endpoint="" turns={[{
      id: "old-child", childSessionId: "old-session", status: "failed", task: "Inspect the textures",
      error: legacyReply, result: { finalReport: legacyReply, rawResult: {
        sessionId: "old-session", clientTurnId: "old-child", turnId: "old-run",
        plan: { planner: "llm", reply: legacyReply, reason: "model_turn_budget_exhausted", nextStep: "paused" },
        timeline: [event(1, "final_answer", "completed", legacyReply)],
      } },
    }]} />);
    const pauseStatus = { reason: "model_turn_budget_exhausted", limit: 4, canResume: true };
    const typedPlan = { ...plan, nextStep: "paused", reason: pauseStatus.reason, pauseStatus, summary: "Runtime-only summary" };
    export const typedPauseWithReply = card({ ...typedPlan, publicMessages: [{
      id: "pause-model-answer", phase: "final_answer", text: "Unchanged model answer.",
    }] });
    export const typedPauseWithoutReply = card(typedPlan);
    const typedChild = (reply) => renderToStaticMarkup(<SubAgentConversation endpoint="" turns={[{
      id: "typed-child", childSessionId: "typed-session", status: "paused", task: "Inspect project",
      result: { summaryText: "Child status carrier", finalReport: "Child report fallback", remainingTask: "Pending check", rawResult: {
        sessionId: "typed-session", clientTurnId: "typed-child", turnId: "typed-run", plan: { ...typedPlan, reply },
        timeline: reply ? [event(1, "final_answer", "done", reply, "public-child-final")] : [],
      } },
    }]} />);
    export const typedChildWithReply = typedChild("Child model answer.");
    export const typedChildWithoutReply = typedChild("");
    const verificationChild = developerOptionsEnabled => renderToStaticMarkup(<SubAgentConversation endpoint="" developerOptionsEnabled={developerOptionsEnabled} turns={[{
      id: "verifying-child", childSessionId: "verifying-session", status: "completed", task: "Inspect the child result",
      result: { rawResult: { sessionId: "verifying-session", clientTurnId: "verifying-child", turnId: "verifying-run",
        plan: { ...plan, reply: "host words", publicMessages: [{ id: "verified-model", phase: "final_answer", text: "The child model completed the inspection." }],
          businessStatus: { code: "tool_observation_unavailable", message: "Verification still pending.",
            pollTarget: { tool: "read_status", arguments: { jobId: "child-sample" } } },
        },
      } },
    }]} />);
    export const pendingVerificationChild = verificationChild(false);
    export const developerVerificationChild = verificationChild(true);
    const legacyProtocolJson = JSON.stringify({ finalReport: "Protocol JSON field", partialEvidence: [{ jsonPointer: "/hidden" }] });
    export const legacyEmptyPaused = renderToStaticMarkup(<SubAgentConversation endpoint="" turns={[{
      id: "legacy-empty", childSessionId: "empty-session", status: "paused", task: "Inspect assets", canResume: true,
      result: { finalReport: legacyProtocolJson, rawResult: {
        sessionId: "empty-session", clientTurnId: "legacy-empty", turnId: "empty-run",
        plan: { ...plan, nextStep: "paused", reply: legacyProtocolJson, summary: legacyProtocolJson },
        timeline: [{ ...event(1, "final_answer", "paused", legacyProtocolJson), id: "legacy-empty:paused-report" }],
      } },
    }]} />);
    const literalJson = '{"finalReport":"user requested JSON"}';
    const oldChild = { id: "legacy-model", childSessionId: "legacy-session", status: "completed",
      task: "Task from omitted legacy source", result: { finalReport: "Owned runtime metadata", rawResult: {
        sessionId: "legacy-session", clientTurnId: "legacy-model", turnId: "legacy-run",
        plan: { ...plan, reply: "Owned runtime metadata", nextStep: "done" },
        timeline: [event(1, "final_answer", "done", literalJson)],
      } },
    };
    export const childWithLegacyModelWords = renderToStaticMarkup(<SubAgentConversation endpoint="" turns={[oldChild]} />);
    export const copiedChildModel = conversationItemText(subAgentConversationCopyItem(oldChild, key => key), key => key);
    export const noChildModelToCopy = subAgentConversationCopyItem({ ...oldChild,
      result: { finalReport: "Not model words" } }, key => key);
    export const actualHumanChild = renderToStaticMarkup(<SubAgentConversation endpoint="" turns={[{ ...oldChild, taskSource: "user" }]} />);
    export const activityMissingTaskId = renderToStaticMarkup(<ConversationCard sharedProcess={{ open: true }} item={{
      id: "parent", type: "agent", response: { plan, timeline: [{
        id: "child-activity", sequence: 1, timestamp: "2026-01-01T00:00:00Z", kind: "subagent",
        payload: { label: "Child activity label", status: "completed", summary: "**Private child diagnostic**" },
      }] },
    }} />);
  ` },
  bundle: true, write: false, platform: "node", format: "cjs", jsx: "automatic",
  external: ["react", "react-dom/server", "react/jsx-runtime", "i18next", "react-i18next"],
});
const filename = fileURLToPath(new URL("./sub-agent-waiting-fixture.cjs", import.meta.url));
const compiled = new Module(filename);
compiled.paths = Module._nodeModulePaths(process.cwd());
compiled._compile(bundle.outputFiles[0].text, filename);
const { childWait, shellWait, humanWait, paused, legacyBudget, restoredQuestion,
  typedPauseWithReply, typedPauseWithoutReply, typedChildWithReply, typedChildWithoutReply, legacyEmptyPaused, pendingVerificationChild, developerVerificationChild,
  childWithLegacyModelWords, copiedChildModel, noChildModelToCopy, actualHumanChild, activityMissingTaskId } = compiled.exports;
for (const {card, events} of shellWait) {
  assert.doesNotMatch(card, /internal process polling instruction|internal shell summary/);
  assert.deepEqual(events.map(e => e.payload.summary), ["Waiting for Unity to reload."]);
  assert.match(card, /toolInBackground/);
}
assert.match(childWait, /data-agent-waiting-for-subagent/);
assert.doesNotMatch(humanWait, /data-agent-waiting-for-subagent/);
assert.match(humanWait, /Which avatar should I inspect/);
assert.match(restoredQuestion, /Choose an avatar/);
assert.doesNotMatch(restoredQuestion, /data-agent-transport-interrupted/);
assert.match(paused, /data-subagent-paused-report/);
assert.match(paused, /Verified two bindings\. Check remaining outfit\./);
assert.equal(paused.match(/Verified two bindings\. Check remaining outfit\./g)?.length, 1);
assert.match(paused, /data-chat-quote-content="true"[^>]*><div[^>]*data-testid="chat-markdown-agent"[^>]*><p[^>]*>Old planner reply/);
assert.match(paused, /role="status"[^>]*>[\s\S]*?data-subagent-paused-report[\s\S]*?Verified two bindings/);
assert.match(paused, /Inspect the second renderer/);
assert.match(paused, /subagent\.resumeQuestionHint|continue this child conversation/);
assert.doesNotMatch(paused, /Short preview/);
assert.doesNotMatch(paused, /Tool evidence excerpts|jsonPointer|\/internal/);
assert.match(legacyBudget, /The folder contains five textures\./);
assert.match(legacyBudget, /data-subagent-paused-report/);
assert.doesNotMatch(legacyBudget, /在当前聊天发送/);
for (const card of [typedPauseWithReply, typedPauseWithoutReply, typedChildWithReply, typedChildWithoutReply]) {
  assert.equal(card.match(/data-agent-model-turn-budget-paused/g)?.length, 1);
  assert.match(card, /role="status"[^>]*class="flex items-start/);
  assert.doesNotMatch(card, /Runtime-only summary|Child report fallback/);
}
assert.match(typedPauseWithReply, /Unchanged model answer\./);
assert.match(typedChildWithReply, /Child model answer\./);
for (const card of [typedChildWithReply, typedChildWithoutReply]) {
  assert.match(card, /role="status"[^>]*>[\s\S]*?data-subagent-paused-report[\s\S]*?Child status carrier/);
  assert.match(card, /Pending check/);
}
assert.doesNotMatch(typedPauseWithoutReply, /data-chat-quote-content/);
assert.equal(typedChildWithoutReply.match(/data-chat-quote-content="true"/g)?.length, 1, "only the child prompt has a message body");
assert.match(typedChildWithoutReply, /data-subagent-task-source="subagent"/);
assert.doesNotMatch(typedChildWithoutReply, /data-user-message-bubble/);
assert.match(legacyEmptyPaused, /data-subagent-paused-report/);
assert.doesNotMatch(legacyEmptyPaused, /Protocol JSON field|partialEvidence|jsonPointer|\/hidden/);
assert.match(pendingVerificationChild, /data-chat-quote-content="true"[^>]*><div[^>]*data-testid="chat-markdown-agent"[^>]*><p[^>]*>The child model completed the inspection/);
assert.match(pendingVerificationChild, /data-vrcforge-terminal-status="tool_observation_unavailable" role="status"/);
assert.doesNotMatch(pendingVerificationChild, /jobId|child-sample|data-chat-tool-diagnostics/);
assert.match(developerVerificationChild, /data-chat-tool-diagnostics[^>]*>[\s\S]*?&quot;jobId&quot;: &quot;child-sample&quot;/);
assert.doesNotMatch(pendingVerificationChild, /host words/);
assert.match(childWithLegacyModelWords, /data-subagent-task-source="subagent"[\s\S]*?Task from omitted legacy source/);
assert.doesNotMatch(childWithLegacyModelWords, /data-user-message-bubble/);
assert.match(childWithLegacyModelWords, /data-testid="chat-markdown-agent"[\s\S]*?user requested JSON/);
assert.equal(copiedChildModel, '{"finalReport":"user requested JSON"}');
assert.equal(noChildModelToCopy, undefined);
assert.match(actualHumanChild, /data-subagent-task-source="user"[\s\S]*?data-user-message-bubble/);
assert.match(activityMissingTaskId, /Child activity label/);
assert.doesNotMatch(activityMissingTaskId, /Private child diagnostic/);
console.log("sub-agent waits and paused report: ok");
