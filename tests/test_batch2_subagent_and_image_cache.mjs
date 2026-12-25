import assert from "node:assert/strict";
import { createServer } from "node:http";
import Module from "node:module";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";

globalThis.window ??= globalThis;

const bundle = await build({
  stdin: {
    resolveDir: process.cwd(),
    loader: "tsx",
    contents: `
      import React from "react";
      import { renderToStaticMarkup } from "react-dom/server";
      export { belongsToChildTurn, readChildTimeline } from "./src/features/subagents/child-timeline";
      export { loadChatResourceImage, clearChatResourceImageCache, peekChatResourceImageCache } from "./src/features/chat/media/load-chat-resource-image";
      import { SubAgentConversation, subAgentConversationModel } from "./src/components/subagents/sub-agent-conversation";
      export { subAgentConversationModel };
      export function renderSubAgentConversation(props) {
        return renderToStaticMarkup(<SubAgentConversation {...props} />);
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

const filename = fileURLToPath(new URL("./batch2-subagent-cache.cjs", import.meta.url));
const compiled = new Module(filename);
compiled.paths = Module._nodeModulePaths(process.cwd());
compiled._compile(bundle.outputFiles[0].text, filename);

const {
  belongsToChildTurn,
  readChildTimeline,
  loadChatResourceImage,
  clearChatResourceImageCache,
  peekChatResourceImageCache,
  subAgentConversationModel,
  renderSubAgentConversation,
} = compiled.exports;

// 1. Multi-continuation rawResult matches its originating child turn and renders full final report + clickable grandchild.
{
  const workerId = "sub_worker_4a3d81";
  const workerSession = "sub-session-worker";
  const grandchildId = "sub_grandchild_836ae4";
  assert.equal(belongsToChildTurn(`${workerId}:subagent:${grandchildId}`, workerId), true);
  assert.equal(belongsToChildTurn(`${workerId}~c1234:subagent:${grandchildId}`, workerId), true);
  assert.equal(belongsToChildTurn("sub_other", workerId), false);

  const workerTurn = {
    id: workerId,
    role: "execution_worker",
    displayName: "Execution worker",
    task: "Fit outfits",
    status: "completed",
    childSessionId: workerSession,
    startedAt: "2026-12-23T16:39:51Z",
    stoppedAt: "2026-12-23T17:17:51Z",
    result: {
      finalReport: "Full 1416-char final report preserved.",
      rawResult: {
        sessionId: workerSession,
        clientTurnId: `${workerId}:subagent:${grandchildId}`,
        turnId: "turn-final-continuation",
        model: "gpt-6.3-astra",
        startedAt: "2026-12-23T17:15:00Z",
        completedAt: "2026-12-23T17:17:51Z",
        plan: {
          nextStep: "done",
          reply: "Full 1416-char final report preserved.",
          publicMessages: [{ id: "m-final", phase: "final_answer", text: "Full 1416-char final report preserved." }],
        },
        timeline: [{
          id: "ev-final", sequence: 10, timestamp: "2026-12-23T17:17:50Z", kind: "assistant",
          payload: { phase: "final_answer", summary: "Full 1416-char final report preserved.", messageId: "m-final" },
        }],
      },
    },
  };
  const grandchild = {
    id: grandchildId,
    role: "project_index_review",
    displayName: "Read-only LLM sub-agent",
    task: "Check blendshapes",
    status: "failed",
    error: "Provider error",
    parentChatId: "chat-root",
    parentSessionId: workerSession,
    parentClientTurnId: `${workerId}:subagent:prev`,
    childSessionId: "sub-session-grandchild",
    revision: 3,
    createdAt: "2026-12-23T17:01:27Z",
    updatedAt: "2026-12-23T17:02:00Z",
    events: [
      { revision: 1, event: "created", timestamp: "2026-12-23T17:01:27Z" },
      { revision: 3, event: "failed", timestamp: "2026-12-23T17:02:00Z", data: { error: "Provider error" } },
    ],
  };

  assert.equal(subAgentConversationModel(workerTurn), "gpt-6.3-astra");
  const html = renderSubAgentConversation({
    endpoint: "",
    turns: [workerTurn],
    childTasks: [grandchild],
    onOpenSubAgent: () => {},
  });
  assert.match(html, /Full 1416-char final report preserved\./, "multi-continuation worker report must render");
  assert.match(html, /data-subagent-activity/, "grandchild renders as interactive SubAgentStartRow");
}

// 2. readChildTimeline merges all continuation runs in childSessionId + loadChatResourceImage deduplicates and caches.
{
  const uri = `vrcforge://scene-capture-preview/8d886299-9be1-4baf-8e1f-e205f3a8e5fc?context=runtime%3Asess-img&revision=1&store=${"1".repeat(32)}`;
  const pngBase64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jQWQAAAAASUVORK5CYII=";
  let imageHits = 0;
  const server = createServer(async (req, res) => {
    const url = new URL(req.url, "http://127.0.0.1");
    res.setHeader("Content-Type", "application/json");
    if (url.pathname === "/api/app/agent/runs") {
      res.end(JSON.stringify({
        ok: true,
        runs: [
          { sessionId: "child-sess", clientTurnId: "task-1", turnId: "r1", startedAt: "2026-12-23T16:39:51Z", status: "parked" },
          { sessionId: "child-sess", clientTurnId: "task-1:subagent:g1", turnId: "r2", startedAt: "2026-12-23T16:45:00Z", status: "completed", model: "gpt-6.3-astra" },
        ],
      }));
      return;
    }
    if (url.pathname === "/api/app/agent/runs/timeline") {
      const cid = url.searchParams.get("clientTurnId");
      if (cid === "task-1") {
        res.end(JSON.stringify({
          ok: true,
          run: { sessionId: "child-sess", clientTurnId: "task-1", turnId: "r1", startedAt: "2026-12-23T16:39:51Z", status: "parked" },
          events: [{ id: "ev-1", sequence: 0, timestamp: "2026-12-23T16:39:52Z", kind: "assistant", payload: { phase: "commentary", summary: "Run 1 start" } }],
          nextSequence: 1, hasMore: false,
        }));
      } else {
        res.end(JSON.stringify({
          ok: true,
          run: { sessionId: "child-sess", clientTurnId: cid, turnId: "r2", startedAt: "2026-12-23T16:45:00Z", completedAt: "2026-12-23T17:17:51Z", status: "completed", model: "gpt-6.3-astra" },
          events: [{ id: "ev-2", sequence: 0, timestamp: "2026-12-23T17:17:50Z", kind: "assistant", payload: { phase: "final_answer", summary: "Run 2 done" } }],
          nextSequence: 1, hasMore: false,
        }));
      }
      return;
    }
    if (url.pathname === "/api/app/agent/resource-image") {
      imageHits += 1;
      await new Promise((r) => setTimeout(r, 30));
      res.end(JSON.stringify({ ok: true, uri, mimeType: "image/png", sha256: "a".repeat(64), pngBase64 }));
      return;
    }
    res.statusCode = 404;
    res.end("{}");
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  try {
    const endpoint = `http://127.0.0.1:${server.address().port}`;
    const merged = await readChildTimeline(endpoint, "child-sess", "task-1", new AbortController().signal);
    assert.deepEqual(merged.events.map((e) => e.id), ["ev-1", "ev-2"], "all continuation runs merged chronologically");
    assert.equal(merged.run.startedAt, "2026-12-23T16:39:51Z", "preserves earliest run start time");
    assert.equal(merged.run.completedAt, "2026-12-23T17:17:51Z", "preserves latest continuation completion time");

    clearChatResourceImageCache();
    const scope = { endpoint, chatId: "c1", projectPath: "p1", sessionId: "sess-img", clientTurnId: "t1" };
    const results = await Promise.all(Array.from({ length: 10 }, () => loadChatResourceImage(scope, uri, new AbortController().signal)));
    assert.equal(imageHits, 1, "10 concurrent image mounts must coalesce into 1 HTTP POST");
    assert.ok(results.every((src) => src === `data:image/png;base64,${pngBase64}`));
    assert.equal(peekChatResourceImageCache(scope, uri), `data:image/png;base64,${pngBase64}`);
    // Subsequent remount hits cache with 0 network calls.
    await loadChatResourceImage(scope, uri, new AbortController().signal);
    assert.equal(imageHits, 1, "cached image requires 0 extra HTTP POSTs");
    // A row replaced while its image is loading must not join the read it just cancelled.
    clearChatResourceImageCache();
    const replacedRow = new AbortController();
    const cancelled = loadChatResourceImage(scope, uri, replacedRow.signal).catch((error) => error.name);
    await new Promise((r) => setTimeout(r, 5));
    replacedRow.abort();
    const newRow = loadChatResourceImage(scope, uri, new AbortController().signal);
    assert.equal(await cancelled, "AbortError");
    assert.equal(await newRow, `data:image/png;base64,${pngBase64}`);
  } finally {
    clearChatResourceImageCache();
    await new Promise((r) => server.close(r));
  }
}

console.log("PASS Batch 2 nested sub-agents, multi-continuation timeline, and image cache");
