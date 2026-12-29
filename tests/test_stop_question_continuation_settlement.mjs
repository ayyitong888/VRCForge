import assert from "node:assert/strict";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { build } from "esbuild";

const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");

const bundle = await build({
  stdin: {
    resolveDir: process.cwd(),
    loader: "tsx",
    contents: `
      import React, { useCallback, useEffect, useRef, useState } from "react";
      import { createRoot } from "react-dom/client";
      import { initReactI18next } from "react-i18next";
      import i18n from "./src/i18n";
      import messages from "./src/locales/en-US.json";
      import {
        projectAgentQuestionContinuation,
        projectQuestionContinuationActivity,
        questionContinuationDisplay,
        useQuestionContinuationActivity,
        useRuntimeTurnContinuationDelivery,
      } from "./src/hooks/use-runtime-turn-continuation";
      import { useQuestionContinuationSettlement } from "./src/features/chat/turns/question-continuation-settlement";
      import { useRuntimeWorkspace } from "./src/hooks/use-runtime-workspace";
      import { runtimeActivityCancelTarget } from "./src/hooks/use-runtime-turn-activity";
      import { automaticTurnWaitStage } from "./src/lib/runtime-run-status";
      import { createObservedTurnStop, createQuestionContinuationStop } from "./src/features/chat/turns/observed-turn-stop";

      i18n.use(initReactI18next).init({ lng: "en-US", resources: { "en-US": { translation: messages } }, interpolation: { escapeValue: false } });

      const sessionId = "session-live-replay";
      const clientTurnId = "turn-root:question:q-live:feedback:1";
      const turnId = "turn_20261206_120732_449415_64ca99";

      // 1. Pure projection checks matching the 2026-12-06 21:08:54–21:09:14 live trace.
      const claimedQuestion = {
        questionId: "q-live",
        sessionId,
        status: "answered",
        question: "Confirm arm",
        options: [],
        questionFeedbackRevision: 1,
        kind: "visual_checkpoint",
        runtimeContinuationStatus: "claimed",
        runtimeContinuationClientTurnId: clientTurnId,
      };
      const stoppedProjected = projectAgentQuestionContinuation(
        claimedQuestion,
        [{ sessionId, turnId, clientTurnId, status: "cancel_requested", dispatchStopped: true }],
      );
      if (stoppedProjected.runtimeContinuation?.status !== "cancelled" || questionContinuationDisplay(stoppedProjected) !== "settled") {
        throw new Error("dispatchStopped run must settle question continuation button immediately");
      }
      const noActivityWhenStopped = projectQuestionContinuationActivity(
        { id: "chat-1", sessionId, projectPath: "", title: "Test", items: [] },
        [claimedQuestion],
        [{ sessionId, turnId, clientTurnId, status: "cancel_requested", dispatchStopped: true }],
      );
      if (noActivityWhenStopped.items.some((item) => item.type === "streaming")) {
        throw new Error("dispatchStopped run must not project an active streaming row");
      }

      const cancelPendingProjected = projectAgentQuestionContinuation(
        claimedQuestion,
        [{ sessionId, turnId, clientTurnId, status: "cancel_requested" }],
      );
      if (cancelPendingProjected.runtimeContinuation?.status !== "cancelling") {
        throw new Error("cancel_requested without dispatchStopped must preserve cancelling state");
      }

      const locallySettled = {
        ...claimedQuestion,
        runtimeContinuationStatus: "cancelled",
        runtimeContinuation: { questionId: "q-live", sessionId, turnId, clientTurnId, status: "cancelled" },
      };
      const staleRunProjected = projectAgentQuestionContinuation(
        locallySettled,
        [{ sessionId, turnId, clientTurnId, status: "running" }],
      );
      if (staleRunProjected.runtimeContinuation?.status !== "cancelled" || questionContinuationDisplay(staleRunProjected) !== "settled") {
        throw new Error("stale running snapshot must not reopen locally settled question continuation");
      }

      // 1b. Parked sub-agent wait clears both waiting indicator and Stop button on dispatchStopped.
      const parkedResponse = {
        ok: true,
        status: "parked",
        sessionId: "session-parked",
        clientTurnId: "cid-parked",
        turnId: "turn-parked",
        plan: { summary: "", reply: "", planner: "runtime", shellNeeded: false, nextStep: "waiting_for_tool", reason: "sub_agent_pending" },
      };
      const parkedTasks = [{
        taskId: "sub-1", role: "inspector", status: "running",
        parentSessionId: "session-parked", parentChatId: "chat-parked",
        parentClientTurnId: "cid-parked", parentTurnId: "turn-parked",
      }];
      const parkedChat = { id: "chat-parked", sessionId: "session-parked", projectPath: "", title: "Parked", items: [
        { id: "reply-parked", type: "agent", response: parkedResponse },
      ] };
      const parkedRunActive = [{ sessionId: "session-parked", clientTurnId: "cid-parked", turnId: "turn-parked", status: "parked", nextStep: "waiting_for_tool", reason: "sub_agent_pending" }];
      if (automaticTurnWaitStage(parkedResponse, parkedTasks, parkedRunActive) !== "waiting") {
        throw new Error("active parked sub-agent turn must show waiting before Stop");
      }
      if (!runtimeActivityCancelTarget([parkedChat], parkedChat, parkedRunActive, parkedTasks)) {
        throw new Error("active parked sub-agent turn must expose Stop target before Stop");
      }
      const parkedRunStopped = [{ ...parkedRunActive[0], status: "cancel_requested", dispatchStopped: true }];
      if (automaticTurnWaitStage(parkedResponse, parkedTasks, parkedRunStopped) !== null) {
        throw new Error("patched dispatchStopped run must clear parked sub-agent waiting stage immediately");
      }
      if (runtimeActivityCancelTarget([parkedChat], parkedChat, parkedRunStopped, parkedTasks) !== undefined) {
        throw new Error("patched dispatchStopped run must clear Stop target immediately");
      }

      // 2. React workspace & delivery replay harness.
      window.snapshotFetches = [];
      window.deferredSnapshots = [];
      window.fetchSnapshotImpl = (_target, _params) => new Promise((resolve) => {
        const index = window.snapshotFetches.length;
        window.snapshotFetches.push(index);
        window.deferredSnapshots.push(resolve);
      });

      const initialQuestion = {
        questionId: "q-live",
        sessionId,
        status: "answered",
        question: "Confirm arm",
        options: [],
        questionFeedbackRevision: 1,
        kind: "visual_checkpoint",
        runtimeContinuationStatus: "claimed",
        runtimeContinuationClientTurnId: clientTurnId,
        runtimeContinuation: { questionId: "q-live", sessionId, clientTurnId, turnId, status: "running" },
      };

      const initialChat = {
        id: "chat-1",
        sessionId,
        projectPath: "",
        title: "Replay",
        items: [
          {
            id: "question-continuation:" + clientTurnId,
            type: "streaming",
            clientTurnId,
            sessionId,
            turnId,
            text: "",
            phase: "waiting_for_model",
          },
        ],
      };

      function Harness() {
        const chatsRef = useRef([initialChat]);
        const [chats, setChats] = useState([initialChat]);
        const updateChat = useCallback((chatId, updater) => {
          let changed = false;
          chatsRef.current = chatsRef.current.map((chat) => {
            if (chat.id !== chatId) return chat;
            const next = updater(chat);
            if (next !== chat) changed = true;
            return next;
          });
          if (changed) {
            window.chats = chatsRef.current;
            setChats(chatsRef.current);
          }
          return changed;
        }, []);
        const appendToChat = useCallback((chatId, item) => updateChat(chatId, (chat) => ({ ...chat, items: [...chat.items, item] })), [updateChat]);
        const workspace = useRuntimeWorkspace({
          endpoint: "http://isolated-fixture",
          runtimeConnected: true,
          sessionId,
          activeRuntimeProjectPath: "",
          sending: false,
          pendingApprovals: 0,
          applyConfirmedHealth: () => {},
          setAgentApprovals: () => {},
          setError: () => {},
        });
        const settlement = useQuestionContinuationSettlement(
          (chatId, updater) => updateChat(chatId, updater),
          (questionId, continuation) => workspace.updateAgentQuestionContinuation(questionId, continuation),
          () => {},
        );
        const deliver = useRuntimeTurnContinuationDelivery({
          endpoint: "http://isolated-fixture",
          chats,
          appendToChat,
          updateChat,
          onContinuation: settlement.onContinuation,
        });
        useQuestionContinuationActivity({
          chats,
          questions: workspace.agentQuestions,
          runs: workspace.runtimeRuns,
          updateChat,
          settledContinuationKeys: settlement.settledKeys,
        });
        window.workspace = workspace;
        window.deliver = deliver;
        window.chats = chats;
        window.seedQuestionAndRun = () => {
          workspace.upsertAgentQuestion(initialQuestion, true);
        };
        const stopObserved = createObservedTurnStop({
          cancelQueuedTurns: async (chatId) => { window.stoppedQueueOwner = chatId; },
          endpoint: "http://isolated-fixture", chats, updateChat, patchRuntimeRun: workspace.patchRuntimeRun,
          refreshRuntimeRuns: workspace.refreshRuntimeRuns, loadSubAgents: () => {}, reportFailure: cause => { throw cause; },
        });
        const stopQuestion = createQuestionContinuationStop(stopObserved, workspace.updateAgentQuestionContinuation);
        window.stopQuestion = () => stopQuestion(workspace.agentQuestions[0]);
        const projected = workspace.agentQuestions.map((q) => projectAgentQuestionContinuation(q, workspace.runtimeRuns));
        const activeCount = projected.filter((q) => questionContinuationDisplay(q) === "active").length;
        const firstStatus = projected[0]?.runtimeContinuation?.status || "";
        const topStatus = workspace.agentQuestions[0]?.runtimeContinuationStatus || "";
        return (
          <div
            id="state"
            data-active-count={String(activeCount)}
            data-first-status={firstStatus}
            data-top-status={topStatus}
            data-runs={JSON.stringify(workspace.runtimeRuns)}
          />
        );
      }

      createRoot(document.getElementById("root")).render(<Harness />);
    `,
  },
  bundle: true,
  write: false,
  format: "esm",
  platform: "browser",
  jsx: "automatic",
  plugins: [
    {
      name: "stop-settlement-stubs",
      setup(plugin) {
        plugin.onResolve({ filter: /lib\/api$/ }, args => args.importer.endsWith("observed-turn-stop.ts")
          ? { path: "api-stub", namespace: "stub" } : undefined);
        plugin.onResolve({ filter: /^(?:\.\.\/){1,2}lib\/api$/ }, (args) =>
          /use-runtime-(workspace|snapshot|notifications)\.ts$/.test(args.importer) ? { path: "api-stub", namespace: "stub" } : undefined,
        );
        plugin.onResolve({ filter: /^(?:\.\.\/){1,2}lib\/api\/agent-runtime$/ }, (args) =>
          /use-runtime-(workspace|snapshot|notifications)\.ts$/.test(args.importer) ? { path: "agent-runtime-stub", namespace: "stub" } : undefined,
        );
        plugin.onResolve({ filter: /^(?:\.\.\/){1,2}lib\/notification-sound-delivery$/ }, () => ({ path: "sound-stub", namespace: "stub" }));
        plugin.onLoad({ filter: /^api-stub$/, namespace: "stub" }, () => ({
          loader: "js",
          contents: `
            export const requestAgentRunCancel = async (endpoint, target) => {
              (window.cancellations ??= []).push({ endpoint, ...target });
              return { ok: true, ...target, status: "cancel_requested", dispatchStopped: true };
            };
            export const cancelAgentDesktopAction = async () => ({});
            export const fetchActiveAgentDesktopActions = async () => ({ actions: [] });
            export const fetchDesktopRuntimeSnapshot = (target, params) => window.fetchSnapshotImpl(target, params);
            export const fetchWorkspaceDiff = async () => ({ ok: true });
            export const refreshUnityReadiness = async () => ({ ok: true, health: {} });
          `,
        }));
        plugin.onLoad({ filter: /^agent-runtime-stub$/, namespace: "stub" }, () => ({
          loader: "js",
          contents: "export const fetchAgentRuns = async () => ({ ok: true, runs: [] });",
        }));
        plugin.onLoad({ filter: /^sound-stub$/, namespace: "stub" }, () => ({
          loader: "js",
          contents: "export const playNotificationSoundOnce = async () => false;",
        }));
      },
    },
  ],
});

const server = createServer((_req, res) => {
  res.setHeader("Content-Type", "text/html");
  res.end(`<div id="root"></div><script type="module">${bundle.outputFiles[0].text.replaceAll("</script", "<\\/script")}</script>`);
});

let browser;
try {
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  browser = await chromium.launch({ headless: true, channel: "msedge" });
  const page = await browser.newPage();
  const pageErrors = [];
  page.on("pageerror", (err) => { pageErrors.push(err.message); console.error("PAGEERROR:", err.message); });

  await page.goto(`http://127.0.0.1:${server.address().port}`);
  await page.locator("#state").waitFor({ state: "attached" });
  // Initial snapshot #0 is in flight from useLayoutEffect. Resolve it with pre-stop active question + running run.
  await page.waitForFunction(() => window.snapshotFetches.length === 1);
  await page.evaluate(() => {
    window.deferredSnapshots[0]({
      ok: true,
      runs: {
        runs: [{
          sessionId: "session-live-replay",
          turnId: "turn_20261206_120732_449415_64ca99",
          clientTurnId: "turn-root:question:q-live:feedback:1",
          status: "running",
        }],
      },
      questions: {
        questions: [{
          questionId: "q-live",
          sessionId: "session-live-replay",
          status: "answered",
          question: "Confirm arm",
          options: [],
          questionFeedbackRevision: 1,
          kind: "visual_checkpoint",
          runtimeContinuationStatus: "claimed",
          runtimeContinuationClientTurnId: "turn-root:question:q-live:feedback:1",
          runtimeContinuation: {
            questionId: "q-live",
            sessionId: "session-live-replay",
            clientTurnId: "turn-root:question:q-live:feedback:1",
            turnId: "turn_20261206_120732_449415_64ca99",
            status: "running",
          },
        }],
      },
    });
  });

  await page.waitForFunction(() => document.querySelector("#state")?.dataset.activeCount === "1");

  // Start a stale snapshot #1 BEFORE clicking Stop, then trigger post-stop settlement + refresh #2 while #1 is in flight.
  await page.evaluate(() => {
    void window.workspace.refreshRuntimeRuns(false);
  });
  await page.waitForFunction(() => window.snapshotFetches.length === 2);

  await page.evaluate(() => window.stopQuestion());
  assert.equal(await page.evaluate(() => window.stoppedQueueOwner), "chat-1");
  assert.deepEqual(await page.evaluate(() => window.cancellations), [{
    endpoint: "http://isolated-fixture", sessionId: "session-live-replay",
    clientTurnId: "turn-root:question:q-live:feedback:1", turnId: "turn_20261206_120732_449415_64ca99",
    reason: "user_stop_question_continuation",
  }]);
  assert.equal(await page.evaluate(() => window.chats[0].items.filter(item =>
    item.type === "agent" && item.response.dispatchStopped && item.response.status === "interrupted").length), 1);

  await page.waitForFunction(() =>
    document.querySelector("#state")?.dataset.activeCount === "0"
    && document.querySelector("#state")?.dataset.topStatus === "cancelled"
    && document.querySelector("#state")?.dataset.firstStatus === "cancelled"
  );

  // Resolve stale snapshot #1 (still says running/claimed). Dirty flag must skip applying it and trigger snapshot #2!
  await page.evaluate(() => {
    window.deferredSnapshots[1]({
      ok: true,
      runs: {
        runs: [{
          sessionId: "session-live-replay",
          turnId: "turn_20261206_120732_449415_64ca99",
          clientTurnId: "turn-root:question:q-live:feedback:1",
          status: "running",
        }],
      },
      questions: {
        questions: [{
          questionId: "q-live",
          sessionId: "session-live-replay",
          status: "answered",
          question: "Confirm arm",
          options: [],
          questionFeedbackRevision: 1,
          kind: "visual_checkpoint",
          runtimeContinuationStatus: "claimed",
          runtimeContinuationClientTurnId: "turn-root:question:q-live:feedback:1",
        }],
      },
    });
  });

  // Snapshot #2 must fire automatically! Meanwhile activeCount MUST stay 0 (no stale flash!).
  await page.waitForFunction(() => window.snapshotFetches.length === 3);
  assert.equal(await page.locator("#state").getAttribute("data-active-count"), "0", "stale in-flight snapshot must not overwrite Stop settlement");

  // Resolve snapshot #2 with authoritative terminal state.
  await page.evaluate(() => {
    window.deferredSnapshots[2]({
      ok: true,
      runs: {
        runs: [{
          sessionId: "session-live-replay",
          turnId: "turn_20261206_120732_449415_64ca99",
          clientTurnId: "turn-root:question:q-live:feedback:1",
          status: "cancelled",
          nextStep: "cancelled",
          dispatchStopped: true,
        }],
      },
      questions: {
        questions: [{
          questionId: "q-live",
          sessionId: "session-live-replay",
          status: "answered",
          question: "Confirm arm",
          options: [],
          questionFeedbackRevision: 1,
          kind: "visual_checkpoint",
          runtimeContinuationStatus: "delivered",
          runtimeContinuationClientTurnId: "turn-root:question:q-live:feedback:1",
        }],
      },
    });
  });

  // Deliver delayed agentRuntimeTurn receipt; interrupted placeholder must be replaced cleanly.
  await page.evaluate(() => {
    window.deliver({
      schema: "vrcforge.runtime_turn_event.v1",
      continuationSource: "question_answered",
      sessionId: "session-live-replay",
      turnId: "turn_20261206_120732_449415_64ca99",
      clientTurnId: "turn-root:question:q-live:feedback:1",
      status: "cancelled",
      dispatchStopped: true,
      plan: {
        reply: "Stopped work cleanly.",
        nextStep: "cancelled",
        planner: "runtime",
      },
    });
  });

  await page.waitForFunction(() =>
    window.chats[0]?.items.some((item) => item.type === "agent" && item.response?.plan?.nextStep === "cancelled" && item.response?.status === "cancelled")
  );
  assert.equal(await page.locator("#state").getAttribute("data-active-count"), "0");
  assert.equal(await page.locator("#state").getAttribute("data-top-status"), "cancelled");
  assert.equal(pageErrors.length, 0, `Unexpected page errors: ${pageErrors.join("; ")}`);
  console.log("PASS stop question continuation settlement, stale snapshot suppression, and receipt replacement");
} finally {
  if (browser) await browser.close();
  server.close();
}
