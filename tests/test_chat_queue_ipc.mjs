import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { build } from "esbuild";

// The Rust transport test compares these same objects to Tauri's InvokeResponse::Err.
const rejections = JSON.parse(readFileSync(new URL("./fixtures/queue-ipc-errors.json", import.meta.url), "utf8"));
const bundle = await build({
  stdin: {
    contents: `export { ApiError } from "./src/lib/api/http";
      export { recordAgentRunQueued, cancelAgentRunFollowup } from "./src/lib/api/agent-runtime";`,
    resolveDir: process.cwd(),
  },
  bundle: true, write: false, format: "esm", platform: "node",
});
const api = await import(`data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].text).toString("base64")}`);
const commands = [
  ["record_agent_run_queued", () => api.recordAgentRunQueued("", {
    sessionId: "s", chatId: "owner-chat", laneId: "queue-lane", clientTurnId: "turn", targetClientTurnId: "active",
  })],
  ["cancel_agent_run_followup", () => api.cancelAgentRunFollowup("", "q", { sessionId: "s" })],
];
for (const [expected, call] of commands) {
  for (const failure of Object.values(rejections)) {
    globalThis.window = { __TAURI_INTERNALS__: {
      async invoke(command, { request }) {
        assert.equal(command, expected);
        assert.equal(request.timeoutMs, 30_000);
        if (command === "record_agent_run_queued") {
          assert.equal(request.chatId, "owner-chat");
          assert.equal(request.laneId, "queue-lane");
          assert.equal(request.targetClientTurnId, "active");
        }
        throw failure;
      },
    } };
    await assert.rejects(call, (error) => {
      assert.ok(error instanceof api.ApiError);
      assert.equal(error.status, 0);
      assert.equal(error.code, failure.code);
      assert.equal(error.failureChannel, "hardError");
      assert.equal(error.message, failure.detail);
      return true;
    });
  }
}
