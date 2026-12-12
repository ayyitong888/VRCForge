import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { resolve } from "node:path";

const root = resolve(import.meta.dirname, "..");
const [app, controller, hook, toast, types, projection, conversation] = await Promise.all([
  readFile(resolve(root, "src", "App.tsx"), "utf8"),
  readFile(resolve(root, "src", "features", "chat", "turns", "use-chat-run-controller.ts"), "utf8"),
  readFile(resolve(root, "src", "hooks", "use-transient-failure-notice.ts"), "utf8"),
  readFile(resolve(root, "src", "components", "ui", "transient-failure-toast.tsx"), "utf8"),
  readFile(resolve(root, "src", "lib", "api", "types.ts"), "utf8"),
  readFile(resolve(root, "src", "lib", "vision-failure-notice.ts"), "utf8"),
  readFile(resolve(root, "src", "components", "chat", "conversation-card.tsx"), "utf8"),
]);

assert.match(hook, /TRANSIENT_FAILURE_NOTICE_MS\s*=\s*3_000/);
assert.match(hook, /window\.setTimeout/);
assert.match(toast, /onDismiss/);
assert.match(toast, /<X\b/);
assert.match(toast, /transient-failure-toast/);
assert.match(app, /<TransientFailureToast/);
const attachments = await readFile(resolve(root, "src/hooks/use-composer-attachments.ts"), "utf8");
assert.match(attachments, /showTransientFailure\("upload"/);
assert.doesNotMatch(attachments, /showTransientFailure\("upload", attachment\.error\)/);
assert.doesNotMatch(controller, /notifyFailure/);
assert.match(conversation, /projectVisionFailureNotice\(response/);
assert.match(conversation, /data-chat-vision-error/);
assert.match(projection, /response\.vision\?\.status\s*===\s*"error"/);
assert.match(projection, /vrcforge_vision_audit_multi/);
assert.match(projection, /providerError/);
assert.doesNotMatch(projection, /\.join\(" 路 "\)/);
assert.match(types, /errorType\?: string/);
assert.match(types, /retryable\?: boolean/);
assert.match(types, /retainImages\?: boolean/);

console.log("transient failure notice UI contract: ok");
