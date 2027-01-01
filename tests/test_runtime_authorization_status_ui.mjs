import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { resolveRuntimeAuthorizationStatus, runtimeAuthorizationMessageKey, runtimeAuthorizationLabelKey } from "../src/lib/runtime-authorization-status.ts";

const external = { status: "unknown", detail: { gatewayEnabled: true, connected: true } };
const waiting = { status: "unknown", detail: { gatewayEnabled: true, connected: false } };

assert.deepEqual(resolveRuntimeAuthorizationStatus({ runtimeConnected: true, externalAgentComponent: external }), {
  source: "external",
  status: "ok",
  externalState: "connected",
  externalConnected: true,
  internalConfigured: false,
  internalTestPassed: false,
  internalKind: "none",
});
assert.deepEqual(resolveRuntimeAuthorizationStatus({
  runtimeConnected: true,
  externalAgentComponent: { status: "unknown", detail: { gatewayEnabled: true, connected: true } },
  apiConfig: { configured: true, provider: "openai" },
  providerTestPassed: true,
}), {
  source: "external",
  status: "ok",
  externalState: "connected",
  externalConnected: true,
  internalConfigured: true,
  internalTestPassed: true,
  internalKind: "api",
});
const configuredOAuth = resolveRuntimeAuthorizationStatus({
  runtimeConnected: true,
  externalAgentComponent: waiting,
  apiConfig: { configured: true, provider: "chatgpt", apiKeyPresent: true },
});
assert.equal(configuredOAuth.source, "none");
assert.equal(configuredOAuth.status, "warning");
const configuredApi = resolveRuntimeAuthorizationStatus({
  runtimeConnected: true,
  apiConfig: { configured: true, provider: "openai" },
});
assert.equal(configuredApi.status, "warning", "saved configuration stays yellow until a test succeeds");
assert.equal(runtimeAuthorizationLabelKey(configuredApi), "workspace.internalAgent", "an untested internal configuration is labeled as the internal Agent");
const externalWithUntestedInternal = resolveRuntimeAuthorizationStatus({
  runtimeConnected: true,
  externalAgentComponent: external,
  apiConfig: { configured: true, provider: "openai" },
  providerTestPassed: false,
});
assert.equal(externalWithUntestedInternal.source, "external");
assert.equal(runtimeAuthorizationLabelKey(externalWithUntestedInternal), "workspace.externalAgent", "a real external session keeps title priority while internal config is untested");
const testedApi = resolveRuntimeAuthorizationStatus({
  runtimeConnected: true,
  apiConfig: { configured: true, provider: "openai" },
  providerTestPassed: true,
});
assert.equal(testedApi.status, "ok", "an HTTP-200 successful provider test is green");
assert.equal(testedApi.source, "internal");
const bothConnected = {
  runtimeConnected: true,
  externalAgentComponent: { status: "ok", detail: { connected: true, gatewayEnabled: true, lastConnectedAt: 2000 } },
  apiConfig: { configured: true, provider: "openai" },
  providerTestPassed: true,
};
assert.equal(resolveRuntimeAuthorizationStatus({ ...bothConnected, providerConnectedAt: 3000 }).source, "internal", "a later successful internal connection replaces the external source");
assert.equal(resolveRuntimeAuthorizationStatus({ ...bothConnected, providerConnectedAt: 1000 }).source, "external", "a later external connection replaces the internal source");
assert.equal(resolveRuntimeAuthorizationStatus({ ...bothConnected, providerConnectedAt: 3000, providerTestPassed: false }).source, "external", "an invalid internal result cannot win using an old connection time");
const runtimeVerified = resolveRuntimeAuthorizationStatus({
  ...bothConnected, providerTestPassed: false, providerRuntimeConnectedAt: 3000,
});
assert.equal(runtimeVerified.source, "internal", "successful Agent traffic is newer internal connection evidence");
assert.equal(runtimeVerified.status, "ok");
assert.equal(runtimeVerified.internalTestPassed, false, "real traffic does not pretend the manual test ran");
assert.equal(resolveRuntimeAuthorizationStatus({
  ...bothConnected, providerTestPassed: false, providerRuntimeConnectedAt: 1000,
}).source, "external", "later authenticated external traffic keeps source priority");
assert.equal(resolveRuntimeAuthorizationStatus({
  runtimeConnected: true,
  apiConfig: { configured: true, provider: "anthropic" },
  providerTestPassed: false,
}).status, "warning", "a changed or failed configuration test cannot remain green");
assert.equal(resolveRuntimeAuthorizationStatus({
  runtimeConnected: true,
  externalAgentComponent: waiting,
  apiConfig: { configured: true, provider: "chatgpt", apiKeyPresent: true },
  providerTestPassed: true,
}).source, "internal");
assert.equal(resolveRuntimeAuthorizationStatus({
  runtimeConnected: true,
  apiConfig: { configured: true, provider: "chatgpt", apiKeyPresent: true },
}).internalKind, "oauth");
assert.equal(resolveRuntimeAuthorizationStatus({
  runtimeConnected: true,
  apiConfig: { configured: true, provider: "chatgpt", apiKeyPresent: false },
}).source, "none");
assert.equal(resolveRuntimeAuthorizationStatus({
  runtimeConnected: true,
  apiConfig: { configured: true, provider: "openai" },
  providerTestPassed: false,
}).status, "warning");
assert.equal(runtimeAuthorizationMessageKey(externalWithUntestedInternal, true), "workspace.externalAgentConnected", "an internal test failure cannot replace a connected MCP status");
assert.equal(runtimeAuthorizationMessageKey(testedApi, true), "workspace.internalApiConfigured", "a completed successful test must not be called failed");
assert.equal(runtimeAuthorizationMessageKey(configuredApi, true), "workspace.internalApiTestFailed");
assert.equal(runtimeAuthorizationMessageKey(configuredApi), "workspace.internalApiNeedsTest");
const internalWithExternalError = resolveRuntimeAuthorizationStatus({
  runtimeConnected: true,
  apiConfig: { configured: true, provider: "openai" },
  externalAgentComponent: { status: "error", detail: { connected: false } },
});
assert.equal(internalWithExternalError.status, "warning", "an unrelated external connection error cannot suppress the internal test action");
assert.equal(runtimeAuthorizationLabelKey(internalWithExternalError), "workspace.internalAgent");
assert.equal(runtimeAuthorizationMessageKey(configuredOAuth), "workspace.internalOAuthNeedsTest");
assert.equal(runtimeAuthorizationLabelKey(configuredOAuth), "workspace.internalAgent");
assert.equal(resolveRuntimeAuthorizationStatus({ runtimeConnected: true, externalAgentComponent: waiting }).source, "none");
assert.equal(resolveRuntimeAuthorizationStatus({ runtimeConnected: true }).status, "warning");
assert.equal(resolveRuntimeAuthorizationStatus({
  runtimeConnected: false,
  externalAgentComponent: external,
  apiConfig: { configured: true, provider: "openai" },
}).source, "none");
assert.equal(resolveRuntimeAuthorizationStatus({
  runtimeConnected: true,
  externalAgentComponent: { status: "error", detail: { gatewayEnabled: true, connected: false } },
}).status, "unknown");
assert.equal(runtimeAuthorizationMessageKey(resolveRuntimeAuthorizationStatus({
  runtimeConnected: true,
  externalAgentComponent: waiting,
})), "workspace.externalAgentWaiting");
assert.equal(runtimeAuthorizationMessageKey(resolveRuntimeAuthorizationStatus({
  runtimeConnected: true,
  apiConfig: { configured: true, provider: "openai" },
  providerTestPassed: true,
})), "workspace.internalApiConfigured");

for (const locale of ["en-US", "zh-CN", "zh-TW", "ja-JP"]) {
  const messages = JSON.parse(readFileSync(new URL(`../src/locales/${locale}.json`, import.meta.url), "utf8"));
  for (const key of ["internalApiConfigured", "internalOAuthConnected", "internalApiNeedsTest", "internalOAuthNeedsTest", "authorizationBoth", "authorizationNotConfigured", "authorizationDisconnected", "internalAgent", "authorization", "agentConnection"]) {
    assert.equal(typeof messages.workspace[key], "string", `${locale}: missing workspace.${key}`);
  }
  assert.equal(typeof messages.chatgptOAuth.testConnection, "string", `${locale}: missing chatgptOAuth.testConnection`);
}

console.log("runtime authorization status matrix passed");
