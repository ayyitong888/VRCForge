import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import ts from "typescript";
import test from "node:test";
import { build } from "esbuild";
import { chromium } from "playwright";

const root = resolve(import.meta.dirname, "..");
const configurationFiles = [
  "components/project/outfit-import-panel.tsx",
  "components/project/project-picker-modal.tsx",
  "components/project/unity-project-creation-modal.tsx",
  "components/settings/checkpoint-storage-panel.tsx",
  "components/settings/data-root-settings-panel.tsx",
  "components/settings/external-agent-connectors-panel.tsx",
  "components/settings/provider-settings.tsx",
  "components/settings/settings-search-navigation.tsx",
  "components/settings/settings-workspace.tsx",
  "components/settings/instructions-settings-section.tsx",
  "components/settings/telegram-settings-panel.tsx",
  "components/settings/theme-color-editor.tsx",
  "components/sidebar/delete-project-dialog.tsx",
  "components/sidebar/sidebar.tsx",
  "components/skills/path-to-skill-capture-panel.tsx",
  "components/skills/skill-package-audit-list.tsx",
  "components/skills/skill-package-manager-panel.tsx",
  "components/skills/skills-workspace.tsx",
  "components/ui/action-dialog.tsx",
];
const nonText = new Set(["checkbox", "file", "hidden", "radio", "range"]);
const sharedProseFields = new Map([
  ["components/skills/skills-workspace.tsx", ["draft.whenToUse", "draft.description", "draft.sideEffects", "draft.backupRestore", "draft.instructions"]],
  ["components/settings/instructions-settings-section.tsx", ["agentNotes"]],
  ["components/settings/support-feedback-panel.tsx", ["value"]],
  ["components/settings/memory-settings.tsx", ["draftText"]],
  ["components/settings/memory-review-inbox.tsx", ["editedText"]],
  ["components/chat/session-handoff-card.tsx", ["reply"]],
  ["components/chat/session-handoff-send.tsx", ["goal"]],
  ["components/approvals/approval-revision-editor.tsx", ["reason"]],
]);

// The field inventory is a structural check. Inspect TS nodes so quotes,
// formatting and harmless parenthesization don't change the contract.
function binding(expr) {
  if (!expr) return;
  if (ts.isIdentifier(expr)) return expr.text;
  if (ts.isPropertyAccessExpression(expr)) return `${binding(expr.expression)}.${expr.name.text}`;
  if (ts.isParenthesizedExpression(expr)) return binding(expr.expression);
  if (ts.isBinaryExpression(expr) && (expr.operatorToken.kind === ts.SyntaxKind.BarBarToken
    || expr.operatorToken.kind === ts.SyntaxKind.QuestionQuestionToken)) return binding(expr.left);
}

test("configuration controls and prose retain their field-specific attributes", () => {
  for (const file of new Set([...configurationFiles, ...sharedProseFields.keys()])) {
    const path = resolve(root, "src", file);
    const source = ts.createSourceFile(path, readFileSync(path, "utf8"), ts.ScriptTarget.Latest, true);
    const fields = sharedProseFields.get(file) || [];
    const found = new Set();
    function visit(node) {
      if ((ts.isJsxOpeningElement(node) || ts.isJsxSelfClosingElement(node)) && ts.isIdentifier(node.tagName)) {
        const tag = node.tagName.text;
        const attrs = new Map(node.attributes.properties.filter(ts.isJsxAttribute).map(attr => [attr.name.text, attr]));
        const prop = name => {
          const initial = attrs.get(name)?.initializer;
          return initial && ts.isJsxExpression(initial) ? initial.expression : initial;
        };
        const type = prop("type")?.text || "text";
        const value = binding(prop("value"));
        const where = `${file}:${source.getLineAndCharacterOfPosition(node.getStart(source)).line + 1}`;
        if (fields.includes(value) && ["Input", "Textarea", "input", "textarea"].includes(tag)) {
          assert.ok(["Input", "Textarea"].includes(tag), `${where} ${value} uses a shared control`);
          assert.ok(attrs.has("spellCheck") && (!attrs.get("spellCheck").initializer ||
            prop("spellCheck")?.kind === ts.SyntaxKind.TrueKeyword), `${where} ${value} keeps suggestions`);
          found.add(value);
        } else if (configurationFiles.includes(file) && ["input", "textarea"].includes(tag)
          && !nonText.has(type) && !attrs.has("readOnly") && value !== "governanceReason") {
          assert.equal(prop("spellCheck")?.kind, ts.SyntaxKind.FalseKeyword, `${where} spellCheck`);
          if (type !== "number") {
            for (const key of ["autoCorrect", "autoCapitalize"]) {
              const attr = prop(key);
              assert.ok(attr && ts.isStringLiteral(attr) && attr.text === "off", `${where} ${key}`);
            }
          }
        }
      }
      ts.forEachChild(node, visit);
    }
    visit(source);
    assert.deepEqual([...found].sort(), [...fields].sort(), file);
  }
});

test("native refs work and the rendered chat composer keeps normal prose spelling", async () => {
  const { outputFiles } = await build({
    stdin: { resolveDir: root, loader: "tsx", contents: `
      import { createRef } from "react";
      import { createRoot } from "react-dom/client";
      import { Input } from "./src/components/ui/input";
      import { Textarea } from "./src/components/ui/textarea";
      import { Switch } from "./src/components/ui/switch";
      import { Slider } from "./src/components/ui/slider";
      import { ComposerLinkInput } from "./src/components/chat/composer-link-input";
      window.refs = {};
      const ref = name => window.refs[name] = createRef();
      createRoot(document.querySelector("#root")).render(<>
        <Input id="short" ref={ref("short")} /><Textarea id="long" ref={ref("long")} />
        <Input id="title" spellCheck /><Textarea id="notes" spellCheck />
        <Switch id="enabled" ref={ref("enabled")} /><Slider id="level" ref={ref("level")} />
        <ComposerLinkInput id="chat" inputRef={ref("chat")} value="" onChange={() => {}} />
      </>);
    ` }, bundle: true, jsx: "automatic", write: false,
  });
  const browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  try {
    const page = await browser.newPage();
    await page.setContent('<div id="root"></div>');
    await page.addScriptTag({ content: outputFiles[0].text });
    await page.locator("#chat").waitFor();
    assert.deepEqual(await page.evaluate(() => Object.entries(window.refs).map(([name, { current }]) => {
      current.focus();
      return [name, current.type, current === document.getElementById(name) && current === document.activeElement];
    })), [["short", "text", true], ["long", "textarea", true], ["enabled", "checkbox", true],
      ["level", "range", true], ["chat", "textarea", true]]);
    for (const control of ["#short", "#long"]) {
      assert.deepEqual(await page.locator(control).evaluate(el => [el.spellcheck,
        el.getAttribute("autocorrect"), el.getAttribute("autocapitalize")]), [false, "off", "off"]);
    }
    for (const field of ["#title", "#notes", "#chat"]) {
      assert.equal(await page.locator(field).evaluate(el => el.spellcheck), true, field);
    }
  } finally {
    await browser.close();
  }
});
