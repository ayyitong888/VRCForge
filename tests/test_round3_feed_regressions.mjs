import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { createServer } from "node:http";
import { readFile } from "node:fs/promises";
import { build } from "esbuild";
import postcss from "postcss";
import tailwindcss from "tailwindcss";

const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const css = (await postcss([tailwindcss("./tailwind.config.ts")]).process((await readFile("src/theme.css", "utf8")) + "\n@tailwind base; @tailwind components; @tailwind utilities;", { from: undefined })).css;
const bundle = await build({
  stdin: {
    resolveDir: process.cwd(),
    loader: "tsx",
    contents: `
      import React, { useEffect, useState } from "react";
      import { createRoot } from "react-dom/client";
      import i18n, { initializeI18n, setLocale } from "./src/i18n";
      import { ConversationCard, StreamingPhaseStatus } from "./src/components/chat/conversation-card";
      import { useRuntimeTurnContinuationDelivery } from "./src/hooks/use-runtime-turn-continuation";
      import { cloneChatAttachments } from "./src/lib/conversation-utils";
      import { isSelectedTextAttachment } from "./src/lib/chat-types";
      import { projectProcessRounds } from "./src/lib/chat-process-rounds";

      window.__cloneTest = () => {
        const cloned = cloneChatAttachments([
          { id: "selection-123-abc", name: "Selected text", type: "text/plain", size: 45, text: "The selected object is absent from the scene.", payloadKind: "text" },
          { id: "att-filename-collision", name: "Selected text", type: "text/plain", size: 12, text: "file body", payloadKind: "text" },
        ]);
        return {
          quotePreserved: isSelectedTextAttachment(cloned[0]),
          quotePrefixOk: cloned[0].id.startsWith("selection-"),
          collisionKeptAsFile: !isSelectedTextAttachment(cloned[1]),
          clonedQuote: cloned[0],
        };
      };

      function Harness() {
        const clonedQuote = window.__cloneTest().clonedQuote;
        const t0 = Date.UTC(2026, 11, 20, 12, 31, 21);
        const iso = (sec) => new Date(t0 + sec * 1000).toISOString();
        const [chats, setChats] = useState([{
          id: "chat-1",
          sessionId: "s-1",
          projectPath: "/fixtures/sample-project",
          title: "Test",
          items: [
            {
              id: "u-1",
              type: "user",
              clientTurnId: "turn-1",
              text: "Inspect the selected object.",
              createdAt: iso(0),
              attachments: [clonedQuote],
            },
            {
              id: "runtime-activity:turn-1",
              type: "streaming",
              clientTurnId: "turn-1",
              turnId: "srv-1",
              createdAt: iso(0),
              phase: "running_tool",
              text: "",
              timeline: [
                { id: "e-0", sequence: 0, timestamp: iso(0), kind: "tool_call", payload: { tool: "vrcforge_read_local_image", label: "vrcforge_read_local_image", actionId: "a0", status: "started" } },
                { id: "e-1", sequence: 1, timestamp: iso(5), kind: "tool_result", payload: { tool: "vrcforge_read_local_image", label: "vrcforge_read_local_image", actionId: "a0", status: "ok" } },
              ],
            },
          ],
        }]);

        const updateChat = (chatId, updater) => {
          setChats((prev) => prev.map((c) => (c.id === chatId ? updater(c) : c)));
          return true;
        };

        const deliverRuntimeTurnEvent = useRuntimeTurnContinuationDelivery({
          chats,
          chatStorageReady: true,
          updateChat,
          appendToChat: () => {},
        });

        useEffect(() => {
          window.__deliverLongTurn = () => deliverRuntimeTurnEvent({
            schema: "vrcforge.runtime_turn_event.v1",
            continuationSource: "foreground_completed",
            sessionId: "s-1",
            turnId: "srv-1",
            clientTurnId: "turn-1",
            completedAt: iso(703),
            status: "completed",
            plan: { reply: "Completed 11m43s turn.", nextStep: "done" },
            timeline: Array.from({ length: 24 }, (_, idx) => ({
              id: "tail-" + idx,
              sequence: 100 + idx,
              timestamp: iso(677 + idx),
              kind: "tool_result",
              payload: { tool: "custom_plugin_tool_" + idx, label: "custom_plugin_tool_" + idx, actionId: "ta-" + idx, status: "ok" },
            })),
          });
          window.__chats = () => chats;
        }, [chats, deliverRuntimeTurnEvent]);

        const staleItem = {
          id: "stale-duration-item",
          type: "agent",
          elapsedSeconds: 28,
          completedAt: iso(703),
          timeline: [
            { id: "s0", sequence: 0, timestamp: iso(0), kind: "tool_call", payload: { tool: "vrcforge_load_internal_tool_block", label: "vrcforge_load_internal_tool_block", actionId: "sa0", status: "ok" } },
            { id: "s1", sequence: 1, timestamp: iso(1), kind: "tool_result", payload: { tool: "vrcforge_load_internal_tool_block", label: "vrcforge_load_internal_tool_block", actionId: "sa0", status: "ok" } },
            { id: "s2", sequence: 2, timestamp: iso(2), kind: "tool_call", payload: { tool: "vrcforge_load_internal_tool_block", label: "vrcforge_load_internal_tool_block", actionId: "sa1", status: "ok" } },
            { id: "s3", sequence: 3, timestamp: iso(3), kind: "tool_result", payload: { tool: "vrcforge_load_internal_tool_block", label: "vrcforge_load_internal_tool_block", actionId: "sa1", status: "ok" } },
          ],
          response: {
            sessionId: "s-1",
            clientTurnId: "stale-turn",
            startedAt: iso(0),
            completedAt: iso(703),
            plan: { reply: "Stale duration recovered.", nextStep: "done" },
          },
        };
        const noDurationItem = {
          id: "no-duration-item",
          type: "agent",
          timeline: [{ id: "nd0", sequence: 0, kind: "tool_result", payload: { tool: "vrcforge_read_local_image", label: "vrcforge_read_local_image", actionId: "na0", status: "ok" } }],
          response: { sessionId: "s-1", clientTurnId: "no-dur", plan: { reply: "Single image checked.", nextStep: "done" } },
        };
        const parkedStub = {
          id: "parked-stub",
          type: "agent",
          elapsedSeconds: 0,
          response: {
            sessionId: "s-1",
            turnId: "stale-turn-parent",
            clientTurnId: "stale-turn",
            plan: { nextStep: "waiting_for_tool" },
          },
        };
        const staleContinuation = {
          ...staleItem,
          response: { ...staleItem.response, parentTurnId: "stale-turn-parent", continuationSource: "shell_process_finished" },
        };
        const roundCheck = projectProcessRounds([parkedStub, staleContinuation]).rounds.get(staleContinuation)?.elapsedSeconds;
        const activeStream = {
          id: "live-phase",
          type: "streaming",
          clientTurnId: "live-phase",
          createdAt: iso(0),
          phase: "running_tool",
          text: "",
          timeline: [{ id: "lp0", sequence: 0, timestamp: iso(5), kind: "tool_call", payload: { tool: "vrcforge_read_local_image", label: "vrcforge_read_local_image", actionId: "la0", status: "started" } }],
        };

        return (
          <div id="harness" data-round-elapsed={String(roundCheck)}>
            <section id="live-chat">
              {chats[0].items.map((item) => <ConversationCard key={item.id} item={item} />)}
            </section>
            <section id="stale-section"><ConversationCard item={staleItem} /></section>
            <section id="no-dur-section"><ConversationCard item={noDurationItem} /></section>
            <section id="live-phase-section"><StreamingPhaseStatus item={activeStream} nowMs={t0 + 65 * 1000} /></section>
          </div>
        );
      }

      void initializeI18n().then(() => setLocale("zh-CN")).then(() => {
        createRoot(document.getElementById("root")).render(<Harness />);
      });
    `,
  },
  bundle: true,
  write: false,
  format: "iife",
  jsx: "automatic",
  platform: "browser",
});

const server = createServer((_req, res) => {
  res.setHeader("Content-Type", "text/html");
  res.end(`<style>${css}</style><div id="root"></div><script>${bundle.outputFiles[0].text.replaceAll("</script", "<\\/script")}</script>`);
});

let browser;
try {
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  const page = await browser.newPage();
  await page.goto(`http://127.0.0.1:${server.address().port}`);
  await page.locator("#harness").waitFor();

  // Step 4: cloneChatAttachments preserves selection- quotes above the bubble (no "Selected text 45 B" box).
  const cloneResult = await page.evaluate(() => window.__cloneTest());
  assert.equal(cloneResult.quotePreserved, true);
  assert.equal(cloneResult.quotePrefixOk, true);
  assert.equal(cloneResult.collisionKeptAsFile, true);
  assert.equal(await page.locator("#live-chat [data-user-message-selected-text]").count(), 1);
  assert.doesNotMatch(await page.locator("#live-chat").innerText(), /45\s*B/);

  // Step 3: Stale 28s overridden by 703s span in both projectProcessRounds and ConversationCard.
  assert.equal(await page.locator("#harness").getAttribute("data-round-elapsed"), "703");
  assert.match(await page.locator("#stale-section [data-agent-turn-process-title]").innerText(), /11分43秒/);

  // Step 3 + 5: Continuation merges full stream timeline for 703s elapsedSeconds, and generic tool group avoids double wording.
  await page.evaluate(() => window.__deliverLongTurn());
  await page.locator("#live-chat [data-vrcforge-turn-state='settled']").waitFor();
  const persistedElapsed = await page.evaluate(() => window.__chats()[0].items.find((i) => i.type === "agent")?.elapsedSeconds);
  assert.equal(persistedElapsed, 703);
  assert.match(await page.locator("#live-chat [data-agent-turn-process-title]").innerText(), /11分43秒/);
  for (const section of ["#live-chat", "#stale-section", "#no-dur-section"]) {
    await page.locator(section + " button[data-activity-toggle]:has([data-chat-turn-elapsed])").click();
  }
  const genericTitle = await page.locator("#live-chat [data-agent-tool-group-title]").last().innerText();
  assert.doesNotMatch(genericTitle, /调用工具.*调用了/);

  // Step 5: Tool block discovery omits internal block names; single image check shows "查看图片" with no "—"; live working phase ticks cleanly.
  assert.equal(await page.locator("#stale-section [data-agent-tool-group-title]").innerText(), "查找可用工具");
  assert.equal(await page.locator("#no-dur-section [data-agent-turn-process-title]").innerText(), "已处理");
  assert.equal(await page.locator("#no-dur-section [data-agent-tool-group-title]").innerText(), "查看图片");
  assert.equal(await page.locator("#no-dur-section [data-agent-tool-call-group] button").first().innerText().then((s) => s.includes("调用了 1 个工具")), false);
  const livePhaseText = await page.locator("#live-phase-section").innerText();
  assert.match(livePhaseText, /查看图片/);
  assert.match(livePhaseText, /1分5秒/);
  console.log("ROUND 3 REGRESSION TESTS PASSED");
} finally {
  await browser?.close();
  server.close();
}
