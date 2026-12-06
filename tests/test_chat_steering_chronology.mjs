import assert from "node:assert/strict";
import Module from "node:module";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";

const compiled = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import React from "react";
    import { renderToStaticMarkup } from "react-dom/server";
    import { ConversationCard } from "./src/components/chat/conversation-card";
    import { projectConversationSteeringMessages } from "./src/lib/chat-steering-projection";
    import { mergeConversationTimelineItems } from "./src/lib/chat-timeline-presentation";
    import { projectProcessRounds } from "./src/lib/chat-process-rounds";
    export function render(items, open = true) {
      const steering = projectConversationSteeringMessages(mergeConversationTimelineItems(items), []);
      const view = projectProcessRounds(steering.items);
      return view.items.map(item => renderToStaticMarkup(<ConversationCard item={item}
        interleavedUserMessages={steering.messagesByTurn.get(item)}
        sharedProcess={{open,first:false,last:true,onOpenChange:()=>{},failures:0,live:false}} />)).join("");
    }
  ` }, bundle: true, write: false, platform: "node", format: "cjs", jsx: "automatic",
  external: ["react", "react-dom/server", "react/jsx-runtime", "i18next", "react-i18next"],
});
const filename = fileURLToPath(new URL("./steering-chronology.cjs", import.meta.url));
const fixture = new Module(filename);
fixture.paths = Module._nodeModulePaths(process.cwd());
fixture._compile(compiled.outputFiles[0].text, filename);
const render = fixture.exports.render;

const stamp = (s) => "2026-12-05T08:00:" + String(s).padStart(2, "0") + "Z";
const event = (s, id, kind, payload) => ({ id, sequence: s, timestamp: stamp(s), kind, payload });
const timeline = [
  event(10, "a1", "assistant", { phase: "commentary", summary: "EARLY UPDATE", status: "progress" }),
  event(12, "c1", "tool_call", { actionId: "act-1", tool: "vrcforge_inspect_avatar", status: "started" }),
  event(14, "r1", "tool_result", { actionId: "act-1", tool: "vrcforge_inspect_avatar", status: "ok", summary: "TOOL DONE" }),
  event(20, "a2", "assistant", { phase: "final_answer", summary: "FINAL RECEIPT", status: "done" }),
];
const response = { sessionId: "session", clientTurnId: "turn-A", turnId: "turn-A-id", startedAt: stamp(0),
  completedAt: stamp(30), plan: { reply: "FINAL RECEIPT", nextStep: "done" }, timeline,
  consumedSteerInputIds: ["steer-mid", "steer-late"] };
const owner = { type: "agent", id: "owner", response, timeline };
const trigger = { type: "user", id: "user-turn-A", clientTurnId: "turn-A", text: "TRIGGER REQUEST", createdAt: stamp(0), queuedFrom: false };
const steer = (id, s, text) => ({ type: "user", id: `user-${id}`, clientTurnId: id, text, createdAt: stamp(s), queuedFrom: true });

function inOrder(html, words) {
  const offsets = words.map((word) => html.indexOf(word));
  assert.ok(offsets.every((position, i) => position >= 0 && (!i || position > offsets[i - 1])),
    "expected chronological order " + JSON.stringify(words) + ", got positions " + offsets);
}

const mid = steer("steer-mid", 13, "MIDTURN STEER");
const late = steer("steer-late", 25, "AFTER FINAL STEER");
const html = render([trigger, mid, late, owner]);
inOrder(html, ["EARLY UPDATE", "MIDTURN STEER", "FINAL RECEIPT", "AFTER FINAL STEER"]);
assert.equal(html.split("AFTER FINAL STEER").length - 1, 1, "the late steering message renders exactly once");

const reversed = render([trigger, owner, mid, late]);
inOrder(reversed, ["EARLY UPDATE", "MIDTURN STEER", "FINAL RECEIPT", "AFTER FINAL STEER"]);

console.log("steering chronology regression: passed");