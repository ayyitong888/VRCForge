import assert from "node:assert/strict";
import { deliveryPage, loadChatModules } from "./fixtures/chat-delivery.mjs";

const { mergeConversationTimelineItems } = await loadChatModules(
  'export { mergeConversationTimelineItems } from "./src/lib/chat-timeline-presentation";',
);

const response = {
  clientTurnId: "turn-1",
  plan: { planner: "llm", reply: "done" },
  timeline: [
    { id: "turn-plan", sequence: 0, timestamp: "2026-08-14T00:00:01.000Z", kind: "planner", payload: { status: "planned" } },
    { id: "turn-final", sequence: 1, timestamp: "2026-08-14T00:00:05.000Z", kind: "assistant", payload: { summary: "done" } },
  ],
};
const completed = mergeConversationTimelineItems([
  { id: "user-1", type: "user", text: "go", createdAt: "2026-08-14T00:00:00.000Z" },
  { id: "registry-1", type: "timeline_event", createdAt: "2026-08-14T00:00:03.000Z", event: { id: "registry-1", sequence: 3, timestamp: "2026-08-14T00:00:03.000Z", kind: "subagent", payload: { label: "review", subagentStatus: "started" } } },
  { id: "agent-1", type: "agent", response, createdAt: "2026-08-14T00:00:05.000Z" },
]);
assert.deepEqual(completed.map((item) => item.type), ["user", "agent"], "registry lifecycle inside a completed turn must not remain a top-level chat item");
assert.deepEqual(completed[1].response.timeline.map((event) => event.id), ["turn-plan", "registry-1", "turn-final"]);

// When two same-session turns overlap, the durable owner identity wins over
// the legacy timestamp interval heuristic. Legacy events without an owner
// remain compatible with the interval-based behavior above.
const overlappingA = {
  sessionId: "session-overlap",
  turnId: "turn-a",
  clientTurnId: "client-a",
  plan: { planner: "llm", reply: "a" },
  timeline: [
    { id: "a-start", sequence: 0, timestamp: "2026-08-14T00:00:01.000Z", kind: "planner", payload: {} },
    { id: "a-end", sequence: 1, timestamp: "2026-08-14T00:00:10.000Z", kind: "assistant", payload: { summary: "a" } },
  ],
};
const overlappingB = {
  sessionId: "session-overlap",
  turnId: "turn-b",
  clientTurnId: "client-b",
  plan: { planner: "llm", reply: "b" },
  timeline: [
    { id: "b-start", sequence: 0, timestamp: "2026-08-14T00:00:05.000Z", kind: "planner", payload: {} },
    { id: "b-end", sequence: 1, timestamp: "2026-08-14T00:00:15.000Z", kind: "assistant", payload: { summary: "b" } },
  ],
};
const ownedOverlap = mergeConversationTimelineItems([
  { id: "agent-a", type: "agent", response: overlappingA, createdAt: "2026-08-14T00:00:10.000Z" },
  { id: "agent-b", type: "agent", response: overlappingB, createdAt: "2026-08-14T00:00:15.000Z" },
  { id: "owned-b", type: "timeline_event", createdAt: "2026-08-14T00:00:07.000Z", event: {
    id: "owned-b", sequence: 2, timestamp: "2026-08-14T00:00:07.000Z", kind: "subagent",
    sessionId: "session-overlap", turnId: "turn-b", clientTurnId: "client-b",
    payload: { label: "review", subagentStatus: "started" },
  } },
]);
assert.deepEqual(ownedOverlap[0].response.timeline.map((event) => event.id), ["a-start", "a-end"]);
assert.deepEqual(ownedOverlap[1].response.timeline.map((event) => event.id), ["b-start", "owned-b", "b-end"]);

const active = mergeConversationTimelineItems([
  { id: "user-2", type: "user", text: "go", createdAt: "2026-08-14T00:00:00.000Z" },
  { id: "stream-1", type: "streaming", clientTurnId: "turn-2", text: "", createdAt: "2026-08-14T00:00:01.000Z", timeline: [
    { id: "live-plan", sequence: 0, timestamp: "2026-08-14T00:00:01.000Z", kind: "planner", payload: { status: "planned" } },
  ] },
  { id: "registry-2", type: "timeline_event", createdAt: "2026-08-14T00:00:02.000Z", event: { id: "registry-2", sequence: 2, timestamp: "2026-08-14T00:00:02.000Z", kind: "subagent", payload: { label: "review", subagentStatus: "started" } } },
]);
assert.deepEqual(active.map((item) => item.type), ["user", "streaming"], "an active turn also owns its registry lifecycle rather than rendering one event card per update");
assert.deepEqual(active[1].timeline.map((event) => event.id), ["live-plan", "registry-2"]);

const activeWithQueuedInput = mergeConversationTimelineItems([
  { id: "user-3", type: "user", text: "go", createdAt: "2026-08-14T00:00:00.000Z" },
  { id: "stream-2", type: "streaming", clientTurnId: "turn-3", text: "", createdAt: "2026-08-14T00:00:01.000Z", timeline: [
    { id: "live-plan-2", sequence: 0, timestamp: "2026-08-14T00:00:01.000Z", kind: "planner", payload: { status: "planned" } },
  ] },
  { id: "queued-user", type: "user", text: "follow up", queueStatus: "queued", createdAt: "2026-08-14T00:00:01.500Z" },
  { id: "registry-3", type: "timeline_event", createdAt: "2026-08-14T00:00:02.000Z", event: { id: "registry-3", sequence: 2, timestamp: "2026-08-14T00:00:02.000Z", kind: "subagent", payload: { label: "review", subagentStatus: "started" } } },
]);
assert.deepEqual(activeWithQueuedInput.map((item) => item.type), ["user", "streaming", "user"], "queued/steered user prose must not split registry facts out of the still-active turn");
assert.deepEqual(activeWithQueuedInput[1].timeline.map((event) => event.id), ["live-plan-2", "registry-3"]);

await deliveryPage(`
  import { initializeI18n } from "./src/i18n";
  import { ChatPresentation } from "./src/components/chat/chat-presentation";
  import { ConversationCard } from "./src/components/chat/conversation-card";
  await initializeI18n();
  window.show = conversation => {
    render(<ChatPresentation conversation={conversation} runtimeRuns={[]} agentQuestions={[]}
      sessionHandoffSourceChatId="chat" editingItemId="" onAnswerQuestion={()=>{}} onDismissQuestion={()=>{}}>
      {({history}) => {
        window.rows = history.conversationItems;
        return window.rows.map(item => <ConversationCard key={item.id} item={item}/>);
      }}
    </ChatPresentation>);
    return window.rows.map(item => [item.id, item.timeline?.map(event => event.id)]);
  };
`, async page => {
  const event = { id:"registry", sequence:1, timestamp:"2026-08-14T00:00:07.000Z", kind:"subagent",
    sessionId:"session-overlap", clientTurnId:"client-b", turnId:"turn-b",
    payload:{label:"review",subagentStatus:"started"} };
  const conversation = [
    {id:"agent-a",type:"agent",response:overlappingA},
    {id:"registry",type:"timeline_event",createdAt:event.timestamp,event},
    {id:"agent-b",type:"agent",response:overlappingB},
  ];
  assert.deepEqual(await page.evaluate(items => window.show(items), conversation),
    [["agent-a",["a-start","a-end"]],["agent-b",["b-start","registry","b-end"]]]);
  assert.equal(await page.locator("[data-vrcforge-turn-card]").count(), 2);
  assert.equal(await page.locator("[data-vrcforge-timeline-event]").count(), 0);
  assert.deepEqual(await page.locator("[data-vrcforge-final-reply]").allInnerTexts(), ["a","b"]);
});
console.log("cross-source timeline contract: passed");
