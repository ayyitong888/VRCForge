import assert from "node:assert/strict";
import Module from "node:module";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";

const bundle = await build({
  stdin: {
    resolveDir: process.cwd(),
    loader: "tsx",
    contents: `
      import React from "react";
      import { renderToStaticMarkup } from "react-dom/server";
      export { completeChatItemOrder } from "./src/lib/chat-storage-delta";
      export { automaticTurnWaitStage } from "./src/lib/runtime-run-status";
      export { projectProcessRounds, projectConversationLayoutBlocks } from "./src/lib/chat-process-rounds";
      export { isHiddenHistoryItem } from "./src/hooks/use-chat-history-pages";
      import { ConversationCard } from "./src/components/chat/conversation-card";
      import { buildDurableTimelineRows } from "./src/components/chat/conversation-timeline";

      export function renderCard(props) {
        return renderToStaticMarkup(<ConversationCard {...props} />);
      }
      export function renderTimeline(events) {
        return renderToStaticMarkup(<div>{buildDurableTimelineRows(events, 5, [], { processOpen: true, live: false })}</div>);
      }
    `,
  },
  bundle: true,
  write: false,
  platform: "node",
  format: "cjs",
  jsx: "automatic",
  external: ["react", "react-dom/server", "react/jsx-runtime", "i18next", "react-i18next"],
});

const filename = fileURLToPath(new URL("./batch1-stream-integrity.cjs", import.meta.url));
const compiled = new Module(filename);
compiled.paths = Module._nodeModulePaths(process.cwd());
compiled._compile(bundle.outputFiles[0].text, filename);

const {
  completeChatItemOrder,
  automaticTurnWaitStage,
  projectProcessRounds,
  projectConversationLayoutBlocks,
  isHiddenHistoryItem,
  renderCard,
  renderTimeline,
} = compiled.exports;

// 1. Sparse tail owner must NEVER teleport new or reordered tail items ahead of unowned leading history.
{
  const ack = ["old-0", "old-1", "old-2", "tail-0", "tail-1", "tail-2"];
  const before = [{ id: "tail-0" }, { id: "tail-1" }, { id: "tail-2" }];
  const withPrependedNew = [{ id: "late-subagent" }, { id: "tail-0" }, { id: "tail-1" }, { id: "tail-2" }];
  assert.deepEqual(
    completeChatItemOrder(ack, before, withPrependedNew),
    ["old-0", "old-1", "old-2", "late-subagent", "tail-0", "tail-1", "tail-2"],
    "new item before first retained item stays after leading unowned history",
  );
  const withReorderedTail = [{ id: "tail-2" }, { id: "tail-0" }, { id: "tail-1" }];
  assert.deepEqual(
    completeChatItemOrder(ack, before, withReorderedTail).slice(0, 3),
    ["old-0", "old-1", "old-2"],
    "reordered tail items never jump ahead of leading unowned history",
  );
  // Full owner (owns old-0) can still legitimately prepend before old-0.
  const fullBefore = ack.map(id => ({ id }));
  assert.deepEqual(
    completeChatItemOrder(ack, fullBefore, [{ id: "prepended" }, ...fullBefore])[0],
    "prepended",
  );
}

// 2. automaticTurnWaitStage returns null once children are delivered or a continuation run already exists.
{
  const response = {
    sessionId: "s1",
    clientTurnId: "cid-1",
    turnId: "tid-1",
    plan: { nextStep: "waiting_for_tool", reason: "sub_agent_pending" },
  };
  const deliveredChild = {
    id: "sub-1",
    parentSessionId: "s1",
    parentClientTurnId: "cid-1",
    parentTurnId: "tid-1",
    status: "completed",
    parentContinuationStatus: "delivered",
  };
  assert.equal(automaticTurnWaitStage(response, [deliveredChild], []), null, "delivered child ends historical wait");
  assert.equal(
    automaticTurnWaitStage(response, [{ ...deliveredChild, parentContinuationStatus: "pending" }], []),
    "handoff",
    "pending delivery still shows handoff",
  );
  assert.equal(
    automaticTurnWaitStage(response, [], [{
      sessionId: "s1",
      clientTurnId: "cid-1:subagent:sub-1",
      turnId: "tid-2",
      parentClientTurnId: "cid-1",
      parentTurnId: "tid-1",
      status: "completed",
    }]),
    null,
    "existing continuation run ends wait even before subagent tasks load",
  );
}

// 3. Mid-round async question answer joins parked sub_agent_pending round; finished visual checkpoint starts a new round.
{
  const seg1 = {
    id: "seg-1", type: "agent",
    response: {
      sessionId: "s1", clientTurnId: "t1", turnId: "r1", startedAt: "2026-12-23T16:12:00Z",
      plan: { nextStep: "waiting_for_tool", reason: "sub_agent_pending", reply: "" },
    },
  };
  const seg2 = {
    id: "seg-2", type: "agent",
    response: {
      sessionId: "s1", clientTurnId: "t1:subagent:a", turnId: "r2",
      parentClientTurnId: "t1", parentTurnId: "r1", continuationSource: "sub_agent_finished",
      startedAt: "2026-12-23T16:17:00Z",
      plan: { nextStep: "waiting_for_tool", reason: "sub_agent_pending", reply: "" },
    },
  };
  const midAnswer = {
    id: "qa-1", type: "question_answer", questionId: "q1", text: "Keep default",
    originClientTurnId: "t1", originTurnId: "r1", updatedAt: "2026-12-23T16:25:00Z",
  };
  const seg3 = {
    id: "seg-3", type: "agent",
    response: {
      sessionId: "s1", clientTurnId: "t1:question:q1", turnId: "r3",
      continuationSource: "question_answered", startedAt: "2026-12-23T16:44:00Z",
      plan: { nextStep: "waiting_for_tool", reason: "sub_agent_pending", reply: "" },
    },
  };
  const seg4 = {
    id: "seg-4", type: "agent",
    response: {
      sessionId: "s1", clientTurnId: "t1:question:q1:subagent:b", turnId: "r4",
      parentClientTurnId: "t1:question:q1", parentTurnId: "r3", continuationSource: "sub_agent_finished",
      startedAt: "2026-12-23T17:11:00Z",
      plan: { nextStep: "needs_user_action", reply: "Ready to review?", completionGate: { reason: "question_pending" } },
    },
  };
  const finalAnswer = {
    id: "qa-2", type: "question_answer", questionId: "q2", text: "Approved",
    originClientTurnId: seg4.response.clientTurnId, originTurnId: "r4", updatedAt: "2026-12-23T17:37:00Z",
  };
  const postAcceptance = {
    id: "seg-5", type: "agent",
    response: {
      sessionId: "s1", clientTurnId: `${seg4.response.clientTurnId}:question:q2:feedback:1`, turnId: "r5",
      continuationSource: "question_answered", startedAt: "2026-12-23T17:37:12Z",
      plan: { nextStep: "done", reply: "Saved." },
    },
  };
  const { items, rounds } = projectProcessRounds([seg1, seg2, midAnswer, seg3, seg4, finalAnswer, postAcceptance], "s1");
  const round = rounds.get(seg1);
  assert.ok(round);
  assert.equal(rounds.get(seg3), round, "mid-round async question answer joins parked subagent round");
  assert.equal(rounds.get(seg4), round);
  assert.equal(round.last, seg4, "branching round preserves chronological last segment");
  assert.notEqual(rounds.get(postAcceptance), round, "visual checkpoint answer after finished turn starts a new round");
  const blocks = projectConversationLayoutBlocks(items, rounds);
  assert.equal(blocks[0].type, "process_round");
  assert.equal(blocks[0].round, round);
}

// 4. Intermediate sub_agent_pending card hides model/timestamp/copy footer; ask_user/call_user suppressed unless unrecovered failure.
{
  const waitHtml = renderCard({
    item: {
      id: "wait-seg",
      type: "agent",
      createdAt: "2026-12-23T16:51:44Z",
      response: {
        model: "gpt-6.3-astra",
        plan: { nextStep: "waiting_for_tool", reason: "sub_agent_pending", reply: "" },
        timeline: [],
      },
    },
    onCopyItem: async () => true,
  });
  assert.doesNotMatch(waitHtml, /data-agent-turn-provider/, "intermediate sub_agent_pending hides model footer");
  assert.doesNotMatch(waitHtml, /gpt-6\.3-astra/, "intermediate sub_agent_pending hides model text");

  const askOkHtml = renderTimeline([
    { id: "c1", sequence: 1, timestamp: "2026-12-23T17:00:00Z", kind: "tool_call", payload: { actionId: "a1", tool: "vrcforge_ask_user", status: "started" } },
    { id: "r1", sequence: 2, timestamp: "2026-12-23T17:00:01Z", kind: "tool_result", payload: { actionId: "a1", tool: "vrcforge_ask_user", status: "needs_user_action" } },
    { id: "c2", sequence: 3, timestamp: "2026-12-23T17:00:02Z", kind: "tool_call", payload: { actionId: "a2", tool: "vrcforge_call_user", status: "started" } },
    { id: "r2", sequence: 4, timestamp: "2026-12-23T17:00:03Z", kind: "tool_result", payload: { actionId: "a2", tool: "vrcforge_call_user", status: "ok" } },
  ]);
  assert.doesNotMatch(askOkHtml, /data-agent-tool-call-group/, "successful ask_user/call_user renders no tool-group row");

  const askFailHtml = renderTimeline([
    { id: "c3", sequence: 1, timestamp: "2026-12-23T17:00:00Z", kind: "tool_call", payload: { actionId: "a3", tool: "vrcforge_ask_user", status: "started" } },
    { id: "r3", sequence: 2, timestamp: "2026-12-23T17:00:01Z", kind: "tool_result", payload: { actionId: "a3", tool: "vrcforge_ask_user", status: "failed" } },
  ]);
  assert.match(askFailHtml, /data-agent-tool-call-group/, "unrecovered failed ask_user still surfaces failure");
}

// 5. Hidden history items helper identifies non-rendering subagent & merged compact items.
{
  assert.equal(isHiddenHistoryItem({ id: "e1", type: "timeline_event", event: { id: "e1", sequence: 1, timestamp: "", kind: "subagent", payload: {} } }), true);
  assert.equal(isHiddenHistoryItem({ id: "s1", type: "subagent", task: { id: "t1" } }), true);
  assert.equal(isHiddenHistoryItem({ id: "c1", type: "compact", timelineEventId: "ev1", text: "" }), true);
  assert.equal(isHiddenHistoryItem({ id: "u1", type: "user", text: "hi" }), false);
}

console.log("PASS Batch 1 stream integrity, turn lineage, and ask_user suppression");
