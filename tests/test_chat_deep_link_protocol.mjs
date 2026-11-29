import assert from "node:assert/strict";
import test from "node:test";
import { build } from "esbuild";

const bundle = await build({
  entryPoints: ["src/lib/chat-deep-link.ts"], bundle: true, write: false, platform: "node", format: "esm",
});
const {
  chatDeepLink, chatIdFromDeepLink, parseVrcforgeDeepLink, resolveDeepLinkProject, isCodexChatDeepLink,
  MAX_DEEP_LINK_DRAFT_LENGTH,
} = await import(`data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].contents).toString("base64")}`);

test("chat links preserve legacy IDs and round-trip encoded message anchors", () => {
  assert.equal(chatIdFromDeepLink("vrcforge://chat/chapter%20one"), "chapter one");
  const href = chatDeepLink("会话 1", "消息 + & #1");
  assert.deepEqual(parseVrcforgeDeepLink(href), { kind: "chat", chatId: "会话 1", messageId: "消息 + & #1" });
  assert.deepEqual(parseVrcforgeDeepLink("vrcforge://chat/known?msg=%zz"), {
    kind: "chat", chatId: "known", messageId: "",
  });
});

test("new links decode raw text and limit the draft without splitting Unicode", () => {
  const text = "A & B + 中文\r\n";
  const href = "vrcforge://new?project=%zz&from=chat%20one&prompt=" + encodeURIComponent(text);
  const link = parseVrcforgeDeepLink(href);
  assert.equal(link.kind, "new");
  assert.equal(link.prompt, text);
  assert.equal(link.from, "chat one");
  assert.equal(resolveDeepLinkProject(link.project, []), undefined);
  const long = "字".repeat(MAX_DEEP_LINK_DRAFT_LENGTH - 1) + "🐈尾";
  const parsed = parseVrcforgeDeepLink("vrcforge://new?prompt=" + long);
  assert.equal(parsed.prompt, long.slice(0, -1));
});

test("project matching uses the registered catalogue and resolves IDs uniquely", () => {
  const path = "D:/Workspace/已登记";
  const project = { projectId: "fixture-id", name: "已登记", path, sources: ["custom"], projectType: "general" };
  const discovered = { name: "未登记", path: "D:/Workspace/未登记", sources: ["running-unity"] };
  const catalogue = [project, discovered];
  assert.equal(resolveDeepLinkProject("d:\\workspace\\已登记", catalogue), project);
  assert.equal(resolveDeepLinkProject("fixture-id", catalogue), project);
  assert.equal(resolveDeepLinkProject("已登记", catalogue), project);
  assert.equal(resolveDeepLinkProject(discovered.path, catalogue), undefined);
  assert.equal(resolveDeepLinkProject("D:/Workspace/../已登记", catalogue), undefined);
  assert.equal(resolveDeepLinkProject("已登记", [...catalogue, { ...project, path: "E:/Another" }]), undefined);
});

test("fork only admits the latest or a valid exact cut and Codex is UUID-only", () => {
  assert.deepEqual(parseVrcforgeDeepLink("vrcforge://fork/chat-one"), { kind: "fork", chatId: "chat-one", messageId: undefined });
  assert.deepEqual(parseVrcforgeDeepLink("vrcforge://fork/chat-one?at=turn%3A2"), { kind: "fork", chatId: "chat-one", messageId: "turn:2" });
  for (const href of ["vrcforge://fork/chat-one?at=", "vrcforge://new/path", "vrcforge://chat/../fork",
    "vrcforge://new?send=1", "vrcforge://fork/chat-one?at=one&at=two", "javascript:alert(1)"]) {
    assert.equal(parseVrcforgeDeepLink(href), null, href);
  }
  assert.equal(isCodexChatDeepLink("codex://threads/123e4567-e89b-12d3-a456-426614174000"), true);
  assert.equal(isCodexChatDeepLink("codex://threads/123e4567-e89b-12d3-a456-426614174000?run=yes"), false);
});
