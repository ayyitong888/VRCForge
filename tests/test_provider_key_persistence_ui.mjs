import assert from "node:assert/strict";
import * as keyState from "../src/lib/provider-key-state.ts";

const legacyCurrent = { provider: "openai", apiKeyPresent: true };
const providerHistory = {
  provider: "openai",
  apiKeyPresent: true,
  savedKeyProviders: ["anthropic", "gemini", "openai"],
};

assert.equal(keyState.hasSavedProviderKey("openai", legacyCurrent), true);
assert.equal(keyState.hasSavedProviderKey("anthropic", legacyCurrent), false);
assert.equal(keyState.hasSavedProviderKey("anthropic", providerHistory), true);
assert.equal(keyState.hasSavedProviderKey(" GEMINI ", providerHistory), true);
assert.equal(keyState.hasSavedProviderKey("deepseek", providerHistory), false);
assert.equal(keyState.hasSavedProviderKey("", providerHistory), false);

const visionOnly = { provider: "gemini", savedKeyProviders: ["gemini"] };
assert.equal(keyState.hasSavedProviderKey("gemini", legacyCurrent, visionOnly), true);
assert.equal(keyState.hasSavedProviderKey("openai", visionOnly, legacyCurrent), true);
assert.equal(keyState.hasSavedProviderKey("anthropic", visionOnly, legacyCurrent), false);
