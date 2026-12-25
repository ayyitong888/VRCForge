import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { resolve } from "node:path";

const root = resolve(import.meta.dirname, "..");
const [app, workspace, card, timelineRows, timelinePresentation, projection, noticeHook] = await Promise.all([
  readFile(resolve(root, "src", "App.tsx"), "utf8"),
  readFile(resolve(root, "src", "components", "chat", "chat-history.tsx"), "utf8"),
  readFile(resolve(root, "src", "components", "chat", "conversation-card.tsx"), "utf8"),
  readFile(resolve(root, "src", "components", "chat", "conversation-timeline.tsx"), "utf8"),
  readFile(resolve(root, "src", "lib", "chat-timeline-presentation.ts"), "utf8"),
  readFile(resolve(root, "src", "lib", "conversation-utils.ts"), "utf8"),
  readFile(resolve(root, "src", "hooks", "use-transient-failure-notice.ts"), "utf8"),
]);

const timeline = [timelineRows, ...await Promise.all(["agent-timeline-steps.ts", "chat-tool-detail.tsx"]
  .map(file => readFile(resolve(root, "src/components/chat", file), "utf8")))].join("\n");

assert.match(card, /editingText/);
assert.match(card, /onEditItemSave/);
assert.match(card, /onEditItemCancel/);
assert.match(card, /<textarea[\s\S]*value=\{displayedText\}/);
assert.doesNotMatch(workspace, /editing=\{Boolean\(editingMessage/);

assert.match(timeline, /normalizeAgentSteps/);
assert.match(timeline, /filter\(\(\{ step \}\) => step\.historical !== true\)/);
assert.match(timeline, /buildDurableTimelineRows/);
assert.match(timelinePresentation, /function interleavedTimelineEntries\(/);
assert.match(timeline, /<ChatMarkdown text=\{entry\.text\}/);
assert.match(timeline, /data-agent-invocation-output-card/);
assert.match(timeline, /max-h-\[208px\] overflow-auto overscroll-contain/);
assert.match(timeline, /whitespace-pre-wrap break-words/);
assert.match(timeline, /response\.steps/);
assert.match(timelinePresentation, /buildRuntimeStepResultQueues\(steps\)/);
assert.match(timeline, /detail !== undefined[\s\S]*formatPayload\(detail\)/, "expanded completed invocations must render the full stored step result instead of the bounded timeline summary");
assert.match(timeline, /detailCard/);
assert.match(timeline, /<Check className="h-3\.5 w-3\.5"/);
assert.match(timelinePresentation, /"tool_call"|"tool_result"|"file_edit"|"command"|"subagent"/);
assert.match(timeline, /const \{ step, sourceIndex, normalizedKind \} = entry/);
assert.match(timeline, /return left\.sourceIndex - right\.sourceIndex/);
assert.match(timeline, /step\.tool \|\| skill\?\.tool/);
assert.match(timeline, /step\.status \|\| skill\?\.status/);
assert.match(timeline, /step\.result !== undefined/);
assert.match(timeline, /stepResult/);
assert.doesNotMatch(timeline, /assigned\.has\(/);

assert.doesNotMatch(app, /ThumbsUp|ThumbsDown|messageFeedback|onFeedbackItem/);
assert.doesNotMatch(card, /ThumbsUp|ThumbsDown|onFeedback/);
assert.doesNotMatch(card, /localIdle|keywordPlannerHint|deterministic-local/);
assert.doesNotMatch(timeline, /deterministic-local/);
assert.doesNotMatch(timeline, /planner\.local/);

// test_chat_interleaved_timeline_browser clicks the actual user and agent
// actions and checks the complete dialogue while two tool outputs are open.
assert.doesNotMatch(card.slice(card.indexOf('if \(item.type === "result"\)'), card.indexOf('if \(item.type === "approval_revision"\)')), /onCopy=/);
assert.doesNotMatch(card.slice(card.indexOf('if \(item.type === "approval_revision"\)'), card.indexOf('if \(item.type === "compact"\)')), /onCopy=/);
assert.doesNotMatch(card.slice(card.indexOf('if \(item.type === "subagent"\)'), card.indexOf("const isStreaming =")), /onCopy=/);
assert.match(card, /if \(item\.type === "timeline_event"\)/);
assert.match(card, /buildDurableTimelineRows\(\[item\.event\], undefined, \[\], \{ live: true \}\)/);
const timelineEventBranch = card.slice(card.indexOf('if (item.type === "timeline_event")'), card.indexOf("const isStreaming ="));
assert.doesNotMatch(timelineEventBranch, /MessageActions|createdAt/, "an event row must not receive its own chat-message timestamp");
const agentBranch = card.slice(card.indexOf("const isStreaming ="));
assert.match(agentBranch, /const showTurnFooter = showReplyActions && !approvalWaitWithoutReply && !subAgentWaitWithoutReply;/);
assert.match(agentBranch, /createdAt=\{showTurnFooter \? assistantReplyTimestamp\(item\)/,
  "only the reply owner shows the terminal or recorded final message time");
assert.doesNotMatch(projection, /`Tool:|`Command:|`Write:/);
assert.match(projection, /export function copyableAgentDialogueText/);
assert.match(projection, /if \(item\.type === "user"[\s\S]*return item\.text/);
assert.doesNotMatch(
  projection.slice(projection.indexOf("export function conversationItemText"), projection.indexOf("export function latestConversationItemId")),
  /item\.type === "result"|item\.type === "approval_revision"|item\.type === "subagent"/,
);
assert.match(noticeHook, /"copy"/);
assert.match(noticeHook, /TRANSIENT_FAILURE_NOTICE_MS = 3_000/);
assert.match(app, /showTransientNotice\("success", "copy"/);
assert.match(app, /showTransientNotice\("error", "copy"/);

const viewport = await readFile(resolve(root, "src/components/chat/chat-history-viewport.tsx"), "utf8");
assert.match(viewport, /data-chat-history-scroll/);
assert.match(viewport, /className="app-scrollbar h-full overflow-auto[^"]*"[\s\S]*data-chat-history-scroll/);
const dock = await readFile(resolve(root, "src", "components", "chat", "chat-input-dock.tsx"), "utf8");
assert.match(dock, /data-chat-composer-dock/);
const layout = await readFile(resolve(root, "src/components/chat/chat-workspace.tsx"), "utf8");
assert.match(app, /history=\{\s*<ChatHistory\b/);
assert.match(app, /dock=\{\s*<ChatInputDock\b/);
assert.ok(
  layout.includes("{history}") && layout.indexOf("{history}") < layout.lastIndexOf("{dock}"),
  "the independently scrollable history must remain above the fixed decision/composer dock",
);
// test_conversation_scroll_browser.mjs exercises manual reading, same-item
// streaming growth and late images with the actual scroll owner wired in App.

console.log("chat timeline UX contract: ok");
