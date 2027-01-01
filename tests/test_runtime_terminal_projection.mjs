import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { resolve } from "node:path";
import { deliveryPage, loadChatModules } from "./fixtures/chat-delivery.mjs";

const { ApiError, normalizeTauriInvokeError, buildTimelinePresentation, projectRuntimeResponseForDisplay, runtimeTerminalStatusKey } =
  await loadChatModules(`
    export { ApiError, normalizeTauriInvokeError } from "./src/lib/api/http";
    export * from "./src/lib/chat-timeline-presentation";
  `);

const rawAssistantText = "opaque legacy plan reply without known provenance";
const legacyModelText = "The earlier model response survives an exceptional terminal.";
const response = {
  turnId: "turn-no-progress",
  observe: {},
  plan: {
    summary: rawAssistantText,
    reply: rawAssistantText,
    planner: "llm",
    shellNeeded: false,
    nextStep: "planner_failed",
    plannerFailure: {
      code: "planner_no_progress",
      phase: "post_tool",
      retryable: true,
    },
  },
  timeline: [
    {
      id: "timeline-command-first",
      sequence: 0,
      timestamp: "2026-08-14T00:00:00.000Z",
      kind: "command",
      payload: { status: "ok", summary: "an earlier semantically repeated inspection completed" },
    },
    {
      id: "timeline-assistant-final",
      sequence: 1,
      timestamp: "2026-08-14T00:00:01.000Z",
      kind: "assistant",
      payload: { status: "planner_failed", phase: "final_answer", summary: legacyModelText },
    },
  ],
};

const translations = {
  "chat.runtimeTerminal.providerUnexpectedHtml": "RETURNED_HTML",
  "chat.runtimeTerminal.noProgressMessage": "LOCALIZED_NO_PROGRESS_FAILED_NOT_COMPLETE",
  "chat.runtimeTerminal.previousResultsKept": "RESULTS_KEPT",
  "chat.runtimeTerminal.noOperationsStarted": "NO_OPERATIONS_STARTED",
  "chat.runtimeTerminal.checkPreviousOperations": "CHECK_PREVIOUS_OPERATIONS",
  "chat.runtimeTerminal.providerTimeoutStatus": "LOCALIZED_PROVIDER_TIMEOUT_STATUS",
  "chat.providerResponseTimedOut": "LOCALIZED_PROVIDER_TIMEOUT",
  "chat.runtimeTerminal.providerRateLimitedStatus": "LOCALIZED_PROVIDER_RATE_LIMITED_STATUS",
  "chat.runtimeTerminal.providerRateLimitedMessage": "LOCALIZED_PROVIDER_RATE_LIMITED",
  "chat.runtimeTerminal.providerCapacityStatus": "LOCALIZED_PROVIDER_CAPACITY_STATUS",
  "chat.runtimeTerminal.providerCapacityMessage": "LOCALIZED_PROVIDER_CAPACITY",
  "chat.runtimeTerminal.providerRequestFailedStatus": "LOCALIZED_PROVIDER_REQUEST_FAILED_STATUS",
  "chat.runtimeTerminal.providerRequestFailedMessage": "LOCALIZED_PROVIDER_REQUEST_FAILED",
};
const localized = projectRuntimeResponseForDisplay(response, (key) => translations[key] || key);
for (const [channel, code, detail, expected] of [
  ["businessStatus", "context_compaction_failed", { statusCode: 503, providerCode: "pool_paused",
    providerMessage: "Service unavailable.", body: "omit-private" }, "HTTP 503 · pool_paused\nService unavailable."],
  ["businessStatus", "provider_request_failed", { statusCode: 200, responseFormat: "html" }, "HTTP 200\nRETURNED_HTML"],
  ["hardError", "provider_rate_limited", { statusCode: 429 }, "HTTP 429\nLOCALIZED_PROVIDER_RATE_LIMITED"],
  ["hardError", "provider_server_error", { statusCode: 503, providerCode: "service_stopped",
    providerMessage: 'Service unavailable: click "Start service".' }, 'HTTP 503 · service_stopped\nService unavailable: click "Start service".'],
  ["businessStatus", "provider_request_failed", { providerCode: "index_offline",
    streamStatusCode: 502, providerMessage: "Index is offline." }, "SSE 502 · index_offline\nIndex is offline."],
]) {
  const failed = { ...response, plan: { ...response.plan, plannerFailure: { code, phase: "post_tool" },
    [channel]: { code, message: "Local fallback", detail } } };
  const display = projectRuntimeResponseForDisplay(failed, key => translations[key] || key);
  assert.equal(display.terminalNotice.text, "RESULTS_KEPT\n" + expected);
  assert.equal(display.plan.reply, rawAssistantText);
  assert.deepEqual(display.timeline, response.timeline);
}
assert.equal(localized.plan.reply, rawAssistantText);
assert.equal(localized.terminalNotice.text, `RESULTS_KEPT ${translations["chat.runtimeTerminal.noProgressMessage"]}`);
assert.equal(localized.timeline[0].payload.summary, response.timeline[0].payload.summary,
  "earlier execution evidence must remain intact");
assert.deepEqual(localized.timeline[1], response.timeline[1], "legacy model text retains its saved timeline without an ID");
assert.doesNotMatch(localized.terminalNotice.text, /no repeated command/i,
  "terminal presentation must not make a global claim contradicted by earlier timeline evidence");
assert.equal(runtimeTerminalStatusKey("planner_no_progress"),
  "chat.runtimeTerminal.noProgressStatus");
const missingAssistantStatus = response.timeline.map((event) => event.kind === "assistant"
  ? { ...event, payload: { summary: event.payload.summary } }
  : event);
const missingStatusAssistantEntry = buildTimelinePresentation(missingAssistantStatus).entries
  .find((entry) => entry.type === "assistant");
assert.equal(missingStatusAssistantEntry.status, "done",
  "a fresh merged assistant event may arrive without its terminal status");
assert.equal(
  runtimeTerminalStatusKey(localized.plan.plannerFailure.code),
  "chat.runtimeTerminal.noProgressStatus",
  "structured plannerFailure.code alone must preserve the Runtime terminal card",
);
assert.equal(runtimeTerminalStatusKey("future_failure"), undefined,
  "an unknown structured failure must not be misclassified as no progress");

const providerTimeout = projectRuntimeResponseForDisplay({
  ...response,
  plan: {
    ...response.plan,
    plannerFailure: { code: "provider_timeout", phase: "post_tool", retryable: true },
  },
}, (key) => translations[key] || key);
assert.equal(providerTimeout.plan.reply, rawAssistantText);
assert.equal(providerTimeout.terminalNotice.text, "RESULTS_KEPT LOCALIZED_PROVIDER_TIMEOUT");
assert.equal(runtimeTerminalStatusKey("provider_timeout"), "chat.runtimeTerminal.providerTimeoutStatus");

const providerTerminals = [
  {
    code: "provider_rate_limited",
    statusKey: "chat.runtimeTerminal.providerRateLimitedStatus",
    messageKey: "chat.runtimeTerminal.providerRateLimitedMessage",
    providerError: { statusCode: 429, streamErrorCode: "rate_limit_exceeded" },
  },
  {
    code: "provider_capacity",
    statusKey: "chat.runtimeTerminal.providerCapacityStatus",
    messageKey: "chat.runtimeTerminal.providerCapacityMessage",
    providerError: { streamErrorCode: "capacity" },
  },
];
for (const terminal of providerTerminals) {
  const projected = projectRuntimeResponseForDisplay({
    ...response,
    plan: {
      ...response.plan,
      plannerFailure: { code: terminal.code, phase: "pre_tool", providerError: terminal.providerError },
    },
    timeline: response.timeline.slice(1),
  }, (key) => translations[key] || key);
  assert.equal(projected.plan.reply, rawAssistantText);
  assert.equal(projected.terminalNotice.text, `NO_OPERATIONS_STARTED ${translations[terminal.messageKey]}`);
  assert.equal(projected.timeline.length, 1);
  assert.equal(runtimeTerminalStatusKey(terminal.code), terminal.statusKey);
}

const genericProviderFailure = projectRuntimeResponseForDisplay({
  ...response,
  plan: {
    ...response.plan,
    reply: "",
    plannerFailure: { code: "provider_request_failed", phase: "post_tool", retryable: false },
  },
  timeline: [response.timeline[0]],
}, (key) => translations[key] || key);
assert.equal(genericProviderFailure.terminalNotice.text,
  "RESULTS_KEPT LOCALIZED_PROVIDER_REQUEST_FAILED");
assert.equal(runtimeTerminalStatusKey("provider_request_failed"),
  "chat.runtimeTerminal.providerRequestFailedStatus");
assert.equal(genericProviderFailure.timeline.length, 1,
  "generic provider failure must not invent a tool or assistant event");

const postToolCapacity = projectRuntimeResponseForDisplay({
  ...response,
  plan: {
    ...response.plan,
    reply: "raw overload",
    plannerFailure: {
      code: "provider_capacity",
      phase: "post_tool",
      providerError: {
        type: "APIError",
        message: "Our servers are currently overloaded. Please try again later.",
        body: { type: "service_unavailable_error", code: "server_is_overloaded" },
      },
    },
  },
}, (key) => translations[key] || key);
assert.equal(postToolCapacity.plan.reply, "raw overload");
assert.equal(postToolCapacity.terminalNotice.text,
  "RESULTS_KEPT LOCALIZED_PROVIDER_CAPACITY");

const withoutConfirmedResults = (phase) => projectRuntimeResponseForDisplay({
  ...response,
  plan: { ...response.plan, plannerFailure: { code: "provider_timeout", phase } },
  timeline: [response.timeline[1]],
}, (key) => translations[key] || key);
assert.equal(withoutConfirmedResults("post_tool").terminalNotice.text, "CHECK_PREVIOUS_OPERATIONS LOCALIZED_PROVIDER_TIMEOUT");
assert.equal(withoutConfirmedResults(undefined).terminalNotice.text, "LOCALIZED_PROVIDER_TIMEOUT");
assert.equal(withoutConfirmedResults("initial").terminalNotice.text, "NO_OPERATIONS_STARTED LOCALIZED_PROVIDER_TIMEOUT");

const unknownResponse = {
  ...response,
  plan: { ...response.plan, plannerFailure: { code: "future_failure" } },
};
const unknown = projectRuntimeResponseForDisplay(unknownResponse, (key) => translations[key] || key);
assert.equal(unknown, unknownResponse, "unknown structured failures retain their existing projection");
assert.equal(unknown.plan.reply, rawAssistantText);

for (const locale of ["en-US", "ja-JP", "zh-CN", "zh-TW"]) {
  const messages = JSON.parse(await readFile(resolve(import.meta.dirname, "..", "src", "locales", `${locale}.json`), "utf8"));
  for (const [blockerReason, key] of [
    [undefined, "incompleteReplyLimit"], ["unresolved_write", "incompleteWrite"],
    ["missing_acceptance_receipt", "incompleteAcceptance"], ["visual_review_pending", "incompleteReview"], ["tool_failed", "incompleteTool"],
  ]) {
    const businessStatus = { code: "native_incomplete_reply_limit", blockerReason, message: "private model guidance" };
    const plan = { businessStatus, reply: legacyModelText, nextStep: "paused" };
    const display = projectRuntimeResponseForDisplay({ plan, timeline: response.timeline },
      path => path.split(".").reduce((value, part) => value?.[part], messages));
    assert.ok(display.terminalNotice.text);
    assert.equal(display.terminalNotice.text, messages.chat.runtimeTerminal[key]);
    assert.equal(JSON.stringify(display).includes(businessStatus.message), false);
    assert.equal(display.plan.reply, legacyModelText);
    assert.equal(display.timeline, response.timeline);
  }
  assert.equal(typeof messages.chat.runtimeTerminal.noProgressMessage, "string",
    `${locale} must localize the no-progress terminal message`);
  assert.equal(typeof messages.chat.runtimeTerminal.noProgressStatus, "string",
    `${locale} must localize the explicit failed/not-complete status`);
  assert.equal(typeof messages.chat.runtimeTerminal.providerTimeoutStatus, "string",
    `${locale} must localize the provider-timeout status`);
  assert.equal(typeof messages.chat.runtimeTerminal.providerRateLimitedStatus, "string",
    `${locale} must localize the provider-rate-limited status`);
  assert.equal(typeof messages.chat.runtimeTerminal.providerRateLimitedMessage, "string",
    `${locale} must localize the provider-rate-limited message`);
  assert.equal(typeof messages.chat.runtimeTerminal.providerCapacityStatus, "string",
    `${locale} must localize the provider-capacity status`);
  assert.equal(typeof messages.chat.runtimeTerminal.providerCapacityMessage, "string",
    `${locale} must localize the provider-capacity message`);
  assert.equal(typeof messages.chat.runtimeTerminal.providerRequestFailedStatus, "string",
    `${locale} must localize the generic provider-request-failed status`);
  assert.equal(typeof messages.chat.runtimeTerminal.providerRequestFailedMessage, "string",
    `${locale} must localize the generic provider-request-failed message`);
}

const hardDetail = { hardError: { schema: "vrcforge.runtime_error.v1", code: "provider_not_found", message: "Provider returned 404." } };
assert.equal(new ApiError("HTTP 404", 404, hardDetail).failureChannel, "hardError");
const conflict = { businessStatus: { code: "session_context_read_only", message: "This conversation is read-only." } };
assert.equal(new ApiError("HTTP 409", 409, conflict).failureChannel, "businessStatus");
assert.equal(normalizeTauriInvokeError({ errorType: "backendJsonError", status: 404, detail: hardDetail.hardError.message,
  code: hardDetail.hardError.code, failureChannel: "hardError" }).failureChannel, "hardError");
assert.equal(new ApiError("HTTP 500", 500, { code: "invalid_project_path" }).failureChannel, undefined,
  "HTTP status alone does not turn a local rejection into a provider failure");


await deliveryPage(`
  import { initializeI18n } from "./src/i18n";
  import { ConversationCard } from "./src/components/chat/conversation-card";
  import { conversationItemText } from "./src/lib/conversation-utils";
  import { normalizeStoredChatSnapshot } from "./src/features/chat/history/stored-chat";
  await initializeI18n();
  window.show = response => {
    const item = normalizeStoredChatSnapshot([{id:"chat", items:[{id:"agent",type:"agent",response}]}]).chats[0].items[0];
    render(<ConversationCard item={item} onCopyItem={async value => {
      window.copied = conversationItemText(value);
      return true;
    }} />);
  };
`, async page => {
  const show = data => page.evaluate(value => window.show(value), data);
  const terminal = page.locator("[data-vrcforge-terminal-status]");
  const final = page.locator("[data-vrcforge-final-reply]");
  await show(response);
  assert.equal(await terminal.getAttribute("data-vrcforge-terminal-status"), "planner_no_progress");
  assert.equal(await terminal.getAttribute("role"), "status");
  assert.equal(await terminal.locator(".chat-markdown, [data-vrcforge-final-reply]").count(), 0);
  assert.equal(await final.innerText(), legacyModelText);
  await page.locator("[data-chat-message-actions] button").first().click();
  assert.equal(await page.evaluate(() => window.copied), legacyModelText);
  const published = { id:"accepted", phase:"final_answer", text:"Published progress" };
  const plan = { nextStep:"paused", reply:"Unpublished draft", publicMessages:[published],
    businessStatus:{code:"native_incomplete_reply_limit", message:"private model guidance"} };
  await show({ ...response, status:"blocked", plan, timeline:[response.timeline[0],
    { ...response.timeline[1], payload:{phase:"final_answer",summary:""} }] });
  assert.equal(await terminal.getAttribute("role"), "status");
  assert.equal(await terminal.getAttribute("data-vrcforge-terminal-status"), "native_incomplete_reply_limit");
  assert.equal(await final.innerText(), published.text);
  assert.doesNotMatch(await page.locator("body").innerText(), /Unpublished draft|private model guidance/);
  await show({ ...response, status:"failed", plan:{ nextStep:"planner_failed", hardError:hardDetail.hardError },
    timeline:[response.timeline[0]] });
  assert.equal(await terminal.getAttribute("role"), "alert");
  assert.equal(await final.count(), 0);
});
console.log("runtime terminal projection contract: ok");
